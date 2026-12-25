//! A v3 mount owns one fixed snapshot and one private writable layer.

use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};

use asyncfuse::raw::{logfs::LoggingFileSystem, MountHandle};
use libfuse_fs::{
    passthrough::{config::Config as UpperConfig, PassthroughFs},
    unionfs::{config::Config as OverlayConfig, layer::Layer, OverlayFs},
    util::whiteout::WhiteoutFormat,
};

use crate::{
    snapshot::fuse::Mst2Fuse,
    util::{fenced_fs::FencedFilesystem, fuse_platform, mutation_fence::MutationFence},
};

/// The control owner retains the actual overlay after unmount, until its final
/// upper scan finishes. It exposes neither a native filesystem nor Weak owner.
pub(crate) struct WorkspaceMount {
    mountpoint: PathBuf,
    overlay: FencedFilesystem<OverlayFs>,
    handle: Option<MountHandle>,
    mounted_identity: Option<(u64, u64)>,
    plain_identity: (u64, u64),
    retry_unmount: bool,
    retired: bool,
}

impl WorkspaceMount {
    pub(crate) async fn new(
        lower: Arc<Mst2Fuse>,
        upper: &Path,
        mountpoint: PathBuf,
    ) -> std::io::Result<Self> {
        crate::server::prepare_mountpoint(&mountpoint)?;
        use std::os::unix::fs::MetadataExt;
        let plain = std::fs::symlink_metadata(&mountpoint)?;
        if !plain.is_dir() || plain.file_type().is_symlink() {
            return Err(std::io::Error::other(
                "workspace mountpoint is not a real directory",
            ));
        }
        let plain_identity = (plain.dev(), plain.ino());
        let fs = PassthroughFs::<()>::new(UpperConfig {
            root_dir: upper.to_path_buf(),
            xattr: true,
            do_import: true,
            writeback: false,
            whiteout_format: WhiteoutFormat::OciWhiteout,
            ..Default::default()
        })?;
        #[cfg(target_os = "linux")]
        fs.import().await?;
        let read_profile = lower.read_profile().cloned();
        let overlay = OverlayFs::new(
            Some(Arc::new(fs)),
            vec![lower as Arc<dyn Layer>],
            OverlayConfig {
                mountpoint: mountpoint.clone(),
                do_import: true,
                ..Default::default()
            },
            1,
        )?;
        Ok(Self {
            mountpoint,
            overlay: FencedFilesystem::with_read_profile(overlay, read_profile),
            handle: None,
            mounted_identity: None,
            plain_identity,
            retry_unmount: false,
            retired: false,
        })
    }

    pub(crate) fn fence(&self) -> &MutationFence {
        self.overlay.fence()
    }

    pub(crate) async fn is_ready(&self) -> std::io::Result<bool> {
        if self.handle.is_none() || self.retry_unmount || self.retired {
            return Ok(false);
        }
        let path = self.mountpoint.clone();
        let Some(expected) = self.mounted_identity else {
            return Ok(false);
        };
        tokio::time::timeout(
            Duration::from_secs(1),
            tokio::task::spawn_blocking(move || -> std::io::Result<bool> {
                if !kernel_mount_present(&path)? {
                    return Ok(false);
                }
                use std::os::unix::fs::MetadataExt;
                let meta = std::fs::metadata(path)?;
                Ok(meta.is_dir() && (meta.dev(), meta.ino()) == expected)
            }),
        )
        .await
        .map_err(|_| {
            std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "workspace readiness check timed out",
            )
        })?
        .map_err(|error| std::io::Error::other(error.to_string()))?
    }

    pub(crate) async fn mount(&mut self) -> std::io::Result<()> {
        if self.retired || self.retry_unmount {
            return Err(std::io::Error::other(
                "workspace generation cannot be remounted",
            ));
        }
        if self.handle.is_some() {
            return Ok(());
        }
        self.handle = Some(
            crate::server::mount_filesystem_with_writeback_cache(
                LoggingFileSystem::new(self.overlay.clone()),
                self.mountpoint.as_os_str(),
                false,
            )
            .await?,
        );
        // A timeout is an observable failure with the real handle retained for
        // teardown. It must not become a successful metadata-ready response.
        let identity = tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                if let Some(identity) =
                    probe_mount_root(self.mountpoint.clone(), kernel_mount_present).await?
                {
                    // The mount may have appeared between metadata and statfs.
                    if identity != self.plain_identity {
                        return Ok::<_, std::io::Error>(identity);
                    }
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .map_err(|_| {
            std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "workspace mount was not ready",
            )
        })??;
        self.mounted_identity = Some(identity);
        Ok(())
    }

    async fn recover(&self) -> std::io::Result<()> {
        self.fence().seal().await?;
        self.overlay.inner().recover_all_copyups().await?;
        self.fence().seal().await
    }

    async fn detach_remaining_mount(&self) -> std::io::Result<()> {
        // An external detach makes fusermount3 -u fail. Do not ask it to
        // detach an already exposed plain directory again. Require a known
        // mounted generation, its exact original inode and a fresh kernel
        // check. The fence, worker drain and final private-path checks still
        // run before the owner can retire.
        #[cfg(target_os = "linux")]
        if self.mounted_identity.is_some()
            && plain_mountpoint_visible(self.mountpoint.clone(), self.plain_identity).await?
        {
            return Ok(());
        }
        fuse_platform::unmount_path(&self.mountpoint, true).await
    }

    /// End all native capabilities before a final dirty check or any removal.
    /// Every error and cancellation keeps this owner and its retry obligation.
    pub(crate) async fn unmount(&mut self) -> std::io::Result<()> {
        if self.retired {
            return self.recover().await;
        }
        use std::os::unix::fs::MetadataExt;
        let meta = tokio::fs::symlink_metadata(&self.mountpoint).await?;
        let actual = (meta.dev(), meta.ino());
        if !meta.is_dir()
            || meta.file_type().is_symlink()
            || (actual != self.plain_identity && Some(actual) != self.mounted_identity)
        {
            return Err(std::io::Error::other(
                "workspace kernel mount or mountpoint was replaced",
            ));
        }
        self.recover().await?;
        let result = if let Some(handle) = self.handle.take() {
            self.retry_unmount = true;
            match tokio::time::timeout(Duration::from_millis(1200), handle.unmount()).await {
                Ok(Ok(())) => Ok(()),
                Ok(Err(_)) | Err(_) => self.detach_remaining_mount().await,
            }
        } else if self.retry_unmount {
            self.detach_remaining_mount().await
        } else {
            Ok(())
        };
        result?;
        // Session teardown alone does not join asyncfuse's late worker requests.
        // Keep the original private Arc until Acquire-synchronized uniqueness.
        self.retry_unmount = true;
        self.overlay
            .wait_for_retired_owners(Duration::from_secs(5))
            .await?;
        self.recover().await?;
        self.retired = true;
        self.retry_unmount = false;
        Ok(())
    }
}

// Both metadata and statfs can call back into this very FUSE session. An
// inline statfs parks the last Tokio worker on a single-CPU cgroup, so neither
// the FUSE request nor the mount timeout can make progress. Keep both syscalls
// on the blocking pool, with the timeout and retries on the async worker.
async fn probe_mount_root(
    path: PathBuf,
    present: impl FnOnce(&Path) -> std::io::Result<bool> + Send + 'static,
) -> std::io::Result<Option<(u64, u64)>> {
    tokio::task::spawn_blocking(move || {
        use std::os::unix::fs::MetadataExt;

        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            return Ok(None);
        };
        if !meta.is_dir() {
            return Err(std::io::Error::other("mounted root is not a directory"));
        }
        Ok(present(&path)?.then_some((meta.dev(), meta.ino())))
    })
    .await
    .map_err(std::io::Error::other)?
}

#[cfg(target_os = "linux")]
async fn plain_mountpoint_visible(path: PathBuf, original: (u64, u64)) -> std::io::Result<bool> {
    let plain = probe_mount_root(path, |p| kernel_mount_present(p).map(|live| !live)).await?;
    Ok(plain == Some(original))
}

fn kernel_mount_present(path: &Path) -> std::io::Result<bool> {
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::ffi::OsStrExt;
        let path = std::ffi::CString::new(path.as_os_str().as_bytes()).map_err(|_| {
            std::io::Error::new(std::io::ErrorKind::InvalidInput, "mount path contains NUL")
        })?;
        let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
        // statfs writes the complete result only on success. Check the actual
        // kernel filesystem, so a dead session cannot fall back to the plain
        // empty mount directory and be declared ready.
        if unsafe { libc::statfs(path.as_ptr(), stat.as_mut_ptr()) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(unsafe { stat.assume_init() }.f_type == 0x6573_5546)
    }
    #[cfg(not(target_os = "linux"))]
    {
        Ok(fuse_platform::is_mounted(path))
    }
}

#[cfg(test)]
mod tests {
    use std::{io, os::unix::fs::MetadataExt};

    use super::probe_mount_root;

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn detached_mount_requires_the_original_plain_directory() {
        let base = tempfile::tempdir().unwrap();
        let path = base.path().join("mount");
        std::fs::create_dir(&path).unwrap();
        let meta = path.metadata().unwrap();
        let inode = (meta.dev(), meta.ino());
        let check = || super::plain_mountpoint_visible(path.clone(), inode);
        assert!(check().await.unwrap());
        let old = base.path().join("old");
        std::fs::rename(&path, &old).unwrap();
        assert!(!check().await.unwrap());
        std::fs::create_dir(&path).unwrap();
        assert!(!check().await.unwrap());
        std::fs::remove_dir(&path).unwrap();
        std::os::unix::fs::symlink(&old, &path).unwrap();
        assert!(check().await.is_err());
    }

    #[tokio::test(flavor = "current_thread")]
    async fn mount_probe_keeps_the_fuse_dispatcher_available() {
        let dir = tempfile::tempdir().unwrap();
        let meta = dir.path().metadata().unwrap();
        let dispatcher = std::thread::current().id();
        let got = probe_mount_root(dir.path().to_owned(), move |_| {
            assert_ne!(dispatcher, std::thread::current().id());
            Ok(true)
        })
        .await
        .unwrap();
        assert_eq!(got, Some((meta.dev(), meta.ino())));
    }

    #[tokio::test]
    async fn mount_probe_distinguishes_retry_from_failure() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().to_owned();
        assert_eq!(
            probe_mount_root(path.clone(), |_| Ok(false)).await.unwrap(),
            None
        );
        let err = probe_mount_root(
            path.clone(),
            |_| Err(io::ErrorKind::PermissionDenied.into()),
        )
        .await
        .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);
        let other = path.join("entry");
        assert_eq!(
            probe_mount_root(other.clone(), |_| unreachable!())
                .await
                .unwrap(),
            None
        );
        std::os::unix::fs::symlink(&path, &other).unwrap();
        assert!(probe_mount_root(other, |_| unreachable!()).await.is_err());
    }
}
