//! Explicit online export of a private, immutable source image. This is a
//! checkout, not a revocable mount. Serving it is a separate privileged step.
//! Never pass credentials or a server-provided path to the image builder.
use ring::digest::{self, Context, SHA256};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, DirBuilder, File, OpenOptions, Permissions},
    io::{self, Read, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    time::Instant,
};
use tokio::{io::BufWriter, process::Command};

use crate::{
    snapshot::{Mst2Client, ResolveRequest, ResolveTarget, SnapshotReader},
    util::{config, mount_owner::mount_owner},
};

pub mod delta;
#[cfg(test)]
mod tests;
mod transport;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
const FORMAT: &str = "scorpio-nydus-erofs-lz4-v1";

fn check(ok: bool, msg: &'static str) -> Result<()> {
    if !ok {
        return Err(msg.into());
    }
    Ok(())
}

fn hex_id(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn private(path: &Path, uid: u32) -> Result<()> {
    let meta = path.symlink_metadata()?;
    check(
        meta.is_dir()
            && meta.uid() == uid
            && meta.mode() & 0o077 == 0
            && path.canonicalize()? == path,
        "expected an absolute, private, user-owned image directory",
    )
}

fn open(path: &Path) -> Result<File> {
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    check(f.metadata()?.is_file(), "expected regular file")?;
    Ok(f)
}

fn hash_file(mut file: &File) -> Result<String> {
    let mut h = Context::new(&SHA256);
    let mut buf = vec![0u8; 128 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(hex::encode(h.finish().as_ref()))
}

fn image_key(
    domain: &str,
    scope: &str,
    snapshot: &str,
    owner: (u32, u32),
    encoder: &str,
) -> Result<String> {
    // Include the authorized cache domain, not merely a tree or view ID.
    let bytes = serde_json::to_vec(&(FORMAT, domain, scope, snapshot, owner, encoder))?;
    Ok(hex::encode(digest::digest(&SHA256, &bytes).as_ref()))
}

struct Staging {
    path: PathBuf,
    pending: bool,
}

impl Staging {
    fn new(dir: &Path) -> Result<Self> {
        let path = dir.join(format!(".building-{}", uuid::Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&path)?;
        Ok(Self {
            path,
            pending: true,
        })
    }

    fn publish(mut self, path: &Path) -> Result<()> {
        use std::{ffi::CString, os::unix::ffi::OsStrExt};
        let src = CString::new(self.path.as_os_str().as_bytes())?;
        let dst = CString::new(path.as_os_str().as_bytes())?;
        // Both paths live under the same private cache. Never replace a
        // competitor or a pre-existing empty directory, even after a race.
        // SAFETY: the two NUL-terminated strings live through the syscall.
        if unsafe {
            libc::renameat2(
                libc::AT_FDCWD,
                src.as_ptr(),
                libc::AT_FDCWD,
                dst.as_ptr(),
                libc::RENAME_NOREPLACE,
            )
        } != 0
        {
            return Err(io::Error::last_os_error().into());
        }
        self.pending = false;
        Ok(())
    }
}

impl Drop for Staging {
    fn drop(&mut self) {
        if self.pending {
            let _ = fs::remove_dir_all(&self.path);
        }
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Image {
    key: String,
    snapshot_id: String,
    bootstrap_sha256: String,
    blob_sha256: String,
    files: usize,
    directories: usize,
    logical_bytes: u64,
    image_bytes: u64,
}

#[derive(Serialize)]
struct Receipt {
    image: Image,
    reused: bool,
    resolve_ms: u128,
    wait_ms: u128,
    materialize_ms: u128,
}

fn image_file(path: &Path, uid: u32, seal: bool) -> Result<File> {
    let f = open(path)?;
    let m = f.metadata()?;
    check(
        m.uid() == uid && m.nlink() == 1 && m.len() > 0,
        "foreign, empty or aliased image file",
    )?;
    if seal {
        f.set_permissions(Permissions::from_mode(0o400))?;
        f.sync_all()?;
    } else {
        check(m.mode() & 0o7777 == 0o400, "mutable image file")?;
    }
    Ok(f)
}

fn only_blob(dir: &Path, uid: u32) -> Result<String> {
    private(dir, uid)?;
    let mut iter = dir.read_dir()?;
    let first = iter.next().ok_or("missing layer blob")??;
    let name = first
        .file_name()
        .into_string()
        .map_err(|_| "invalid layer name")?;
    check(
        hex_id(&name) && iter.next().is_none(),
        "expected a single content-addressed blob",
    )?;
    Ok(name)
}

fn fingerprints(base: &Path, uid: u32, seal: bool) -> Result<(String, String, u64)> {
    private(base, uid)?;
    let boot = image_file(&base.join("bootstrap"), uid, seal)?;
    let dir = base.join("blobs");
    let name = only_blob(&dir, uid)?;
    let blob = image_file(&dir.join(&name), uid, seal)?;
    check(hash_file(&blob)? == name, "corrupt layer blob")?;
    let bytes = boot
        .metadata()?
        .len()
        .checked_add(blob.metadata()?.len())
        .ok_or("image size overflow")?;
    Ok((hash_file(&boot)?, name, bytes))
}

fn reopen(path: &Path, uid: u32, key: &str, snapshot: &str) -> Result<Image> {
    private(path, uid)?;
    let file = image_file(&path.join("image.json"), uid, false)?;
    check(file.metadata()?.len() <= 4096, "oversized image manifest")?;
    let im: Image = serde_json::from_reader(file.take(4097))?;
    check(
        im.key == key && im.snapshot_id == snapshot,
        "wrong snapshot or cache domain",
    )?;
    let (boot, blob, bytes) = fingerprints(path, uid, false)?;
    check(
        boot == im.bootstrap_sha256 && blob == im.blob_sha256 && bytes == im.image_bytes,
        "image does not match its sealed manifest",
    )?;
    Ok(im)
}

fn seal(base: &Path, im: &Image) -> Result<()> {
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o400)
        .open(base.join("image.json"))?;
    f.write_all(&serde_json::to_vec(im)?)?;
    f.sync_all()?;
    File::open(base.join("blobs"))?.sync_all()?;
    File::open(base)?.sync_all()?;
    Ok(())
}

async fn admission(path: PathBuf, uid: u32) -> Result<File> {
    // A stalled reader of one image never serializes unrelated scopes.
    tokio::task::spawn_blocking(move || -> Result<File> {
        let f = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let m = f.metadata()?;
        check(
            m.is_file() && m.nlink() == 1 && m.uid() == uid && m.mode() & 0o077 == 0,
            "not a private image lock",
        )?;
        f.lock()?;
        Ok(f)
    })
    .await?
}

async fn build(
    reader: &SnapshotReader,
    encoder: &File,
    base: &Path,
    key: String,
    owner: (u32, u32),
) -> Result<Image> {
    let closure = reader.snapshot_closure().await?;
    let dir = base.join("blobs");
    DirBuilder::new().mode(0o700).create(&dir)?;
    // Use the descriptor we hashed before taking the per-image lock. An
    // atomic tool upgrade while waiting must not change the encoder.
    use std::os::fd::AsRawFd;
    let mut child = Command::new(format!("/proc/self/fd/{}", encoder.as_raw_fd()))
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", base)
        .current_dir(base)
        .args([
            "build",
            "--log-level",
            "error",
            "--threads",
            "4",
            "--source-type",
            "tar",
            "--compressor",
            "erofs-lz4",
            "--bootstrap",
            "bootstrap",
            "--blob-dir",
            "blobs",
            "/dev/stdin",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .kill_on_drop(true)
        .spawn()?;
    let input = child.stdin.take().ok_or("missing image pipe")?;
    let mut w = BufWriter::with_capacity(256 * 1024, input);
    let sent = transport::send(&mut w, reader, &closure, owner).await;
    drop(w);
    if let Err(error) = sent {
        let _ = child.kill().await;
        return Err(error);
    }
    check(child.wait().await?.success(), "Nydus build failed")?;
    let (bootstrap_sha256, blob_sha256, image_bytes) = fingerprints(base, owner.0, true)?;
    let logical_bytes = closure
        .files()
        .iter()
        .try_fold(0u64, |n, f| n.checked_add(f.size))
        .ok_or("source size overflow")?;
    let im = Image {
        key,
        snapshot_id: reader.snapshot_id().to_owned(),
        bootstrap_sha256,
        blob_sha256,
        files: closure.files().len(),
        directories: closure.directories().len(),
        logical_bytes,
        image_bytes,
    };
    seal(base, &im)?;
    Ok(im)
}

async fn export(
    reader: &SnapshotReader,
    dir: &Path,
    encoder: &Path,
    resolve_ms: u128,
) -> Result<Receipt> {
    let wait = Instant::now();
    let user = mount_owner();
    let owner = (user.uid, user.gid);
    // SAFETY: geteuid takes no arguments and has no preconditions.
    check(
        unsafe { libc::geteuid() } == user.uid && user.uid != 0,
        "run as the private cache owner, without sudo",
    )?;
    private(dir, user.uid)?;
    check(
        encoder.canonicalize()? == encoder,
        "use the encoder's absolute canonical path",
    )?;
    let executable = open(encoder)?;
    let info = executable.metadata()?;
    check(
        (info.uid() == user.uid || info.uid() == 0)
            && info.mode() & 0o6022 == 0
            && info.mode() & 0o111 != 0,
        "untrusted image encoder permissions",
    )?;
    let key = image_key(
        reader.authorized_context().cache_domain().id(),
        &reader.descriptor().scope,
        reader.snapshot_id(),
        owner,
        &hash_file(&executable)?,
    )?;
    let _lock = admission(dir.join(format!("{key}.lock")), user.uid).await?;
    reader.ensure_lease().await?;
    let wait_ms = wait.elapsed().as_millis();
    let begin = Instant::now();
    let path = dir.join(&key);
    let (image, reused) = match path.symlink_metadata() {
        Ok(_) => {
            let image = reopen(&path, user.uid, &key, reader.snapshot_id())?;
            reader.ensure_lease().await?;
            (image, true)
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            let stage = Staging::new(dir)?;
            let built = build(reader, &executable, &stage.path, key, owner).await?;
            reader.ensure_lease().await?;
            stage.publish(&path)?;
            File::open(dir)?.sync_all()?;
            (built, false)
        }
        Err(e) => return Err(e.into()),
    };
    Ok(Receipt {
        image,
        reused,
        resolve_ms,
        wait_ms,
        materialize_ms: begin.elapsed().as_millis(),
    })
}

async fn execute(
    scope: String,
    view: Option<String>,
    dir: &Path,
    encoder: &Path,
) -> Result<Receipt> {
    let token = config::mst2_auth_token();
    let client = Mst2Client::with_token(
        config::mst2_base_url(),
        (!token.is_empty()).then(|| token.to_owned()),
    );
    let mut req = ResolveRequest::latest(scope, 300);
    if let Some(view_id) = view {
        req.target = ResolveTarget::View { view_id };
    }
    let start = Instant::now();
    let reader = SnapshotReader::resolve_request(client.clone(), &req).await?;
    let result = export(&reader, dir, encoder, start.elapsed().as_millis()).await;
    let lease = reader.lease_id().to_owned();
    drop(reader);
    // Closing this one-shot reader is best effort; a lease also expires.
    let _ = client.release_lease(&lease).await;
    result
}

pub async fn run(scope: String, view: Option<String>, dir: PathBuf, encoder: PathBuf) -> i32 {
    match execute(scope, view, &dir, &encoder).await {
        Ok(receipt) => {
            let mut stdout = io::stdout().lock();
            if serde_json::to_writer(&mut stdout, &receipt).is_ok() && writeln!(&mut stdout).is_ok()
            {
                super::exit::SUCCESS
            } else {
                super::exit::INTERNAL
            }
        }
        Err(e) => {
            eprintln!("Image export failed: {e}");
            super::exit::INTERNAL
        }
    }
}
