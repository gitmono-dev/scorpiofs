//! Small, platform-specific helpers for reading local integrity metadata.
//!
//! Paths in the durable CAS and the scope cache are derived from already
//! validated identifiers, but path validation alone does not prevent a
//! final path component from being replaced by a symlink between the check
//! and the read.  Open the file with the platform's no-follow flag and then
//! validate the descriptor.  The descriptor also makes a replacement after
//! open harmless: callers read and hash the object that they opened.

#[cfg(not(unix))]
use std::fs::OpenOptions;
#[cfg(unix)]
use std::{
    ffi::{CStr, CString, OsStr},
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::ffi::OsStrExt,
    },
    path::Component,
};
use std::{
    fs::File,
    io,
    path::{Path, PathBuf},
};

#[derive(Clone, Copy)]
enum RegularOpen {
    Read,
    ReadNonblocking,
    ReadWriteCreate,
    WriteTruncate,
    AppendCreate,
    Write,
    CreateNew,
}

/// Open a local object for reading without following a final symlink.
///
/// The returned descriptor is guaranteed to refer to a regular file.  The
/// helper deliberately leaves size and digest checks to the caller because
/// different users have different fixed-view invariants.
pub(crate) fn open_regular(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::Read)
}

/// Open a read-only regular object without blocking on a substituted FIFO.
///
/// On Unix, nonblocking open reaches the descriptor type check even when no
/// FIFO writer is present. It does not change regular-file read semantics.
/// Other platforms retain the existing no-follow read-only open behavior.
pub(crate) fn open_regular_nonblocking(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::ReadNonblocking)
}

/// Open a fixed lock/record for read-write coordination without following a
/// final symlink.  The caller decides whether to lock or write the handle.
pub(crate) fn open_rw_create(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::ReadWriteCreate)
}

/// Open a fixed record for replacement without following an existing final
/// symlink.  This is used only for files whose name is controlled by the
/// caller and whose contents are replaced atomically afterwards.
pub(crate) fn open_write_truncate(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::WriteTruncate)
}

/// Open an existing local record for append without following a final
/// symlink.  The journal is append-only during normal hydration, but it is
/// still integrity metadata and must not be redirected outside the cache.
pub(crate) fn open_append_create(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::AppendCreate)
}

/// Open an existing local record for in-place updates without following a
/// final symlink.
pub(crate) fn open_write(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::Write)
}

/// Create a unique local temporary file without following a final symlink.
pub(crate) fn open_create_new(path: &Path) -> io::Result<File> {
    open_checked(path, RegularOpen::CreateNew)
}

#[cfg(unix)]
fn open_checked(path: &Path, mode: RegularOpen) -> io::Result<File> {
    let flags = match mode {
        RegularOpen::Read => libc::O_RDONLY,
        RegularOpen::ReadNonblocking => libc::O_RDONLY | libc::O_NONBLOCK,
        RegularOpen::ReadWriteCreate => libc::O_RDWR | libc::O_CREAT,
        RegularOpen::WriteTruncate => libc::O_WRONLY | libc::O_CREAT | libc::O_TRUNC,
        RegularOpen::AppendCreate => libc::O_WRONLY | libc::O_APPEND | libc::O_CREAT,
        RegularOpen::Write => libc::O_WRONLY,
        RegularOpen::CreateNew => libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
    };
    ensure_regular(open_anchored(path, flags)?)
}

#[cfg(not(unix))]
fn open_checked(path: &Path, mode: RegularOpen) -> io::Result<File> {
    let mut options = OpenOptions::new();
    match mode {
        RegularOpen::Read | RegularOpen::ReadNonblocking => {
            options.read(true);
        }
        RegularOpen::ReadWriteCreate => {
            options.read(true).write(true).create(true);
        }
        RegularOpen::WriteTruncate => {
            options.write(true).create(true).truncate(true);
        }
        RegularOpen::AppendCreate => {
            options.append(true).create(true);
        }
        RegularOpen::Write => {
            options.write(true);
        }
        RegularOpen::CreateNew => {
            options.write(true).create_new(true);
        }
    }
    add_no_follow(&mut options);
    ensure_regular(options.open(path)?)
}

fn ensure_regular(file: File) -> io::Result<File> {
    if !file.metadata()?.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "local integrity object is not a regular file",
        ));
    }
    Ok(file)
}

#[cfg(unix)]
fn open_anchored(path: &Path, flags: libc::c_int) -> io::Result<File> {
    let name = path.file_name().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "local integrity object path has no final file name",
        )
    })?;
    let parent_path = path.parent().unwrap_or_else(|| Path::new(""));
    let anchor = if parent_path.is_absolute() {
        OsStr::new("/")
    } else {
        OsStr::new(".")
    };
    let mut parent = open_directory(None, anchor)?;
    let mut first_component = parent_path.is_absolute();
    for component in parent_path.components() {
        let part = match component {
            Component::RootDir | Component::CurDir => continue,
            Component::Normal(part) => part,
            Component::ParentDir => OsStr::new(".."),
            Component::Prefix(_) => return Err(io::ErrorKind::InvalidInput.into()),
        };
        let follow_system_symlink = first_component
            && cfg!(target_os = "macos")
            && matches!(part.to_str(), Some("var" | "tmp" | "etc"));
        parent = open_directory_component(&parent, part, follow_system_symlink)?;
        first_component = false;
    }

    let name = CString::new(name.as_bytes()).map_err(|_| io::ErrorKind::InvalidInput)?;
    let file = open_file_at(&parent, &name, flags);
    // On macOS, racing openat(O_CREAT) calls can return ENOENT to the
    // loser even though the winner created the lock. Open only the existing
    // file, once, under the same directory descriptor and no-follow policy.
    if cfg!(target_os = "macos")
        && flags == (libc::O_RDWR | libc::O_CREAT)
        && matches!(&file, Err(error) if error.kind() == io::ErrorKind::NotFound)
    {
        return open_file_at(&parent, &name, libc::O_RDWR);
    }
    file
}

#[cfg(unix)]
fn open_file_at(parent: &File, name: &CStr, flags: libc::c_int) -> io::Result<File> {
    let fd = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o666 as libc::c_uint,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_fd(fd) })
}

#[cfg(unix)]
fn open_directory(parent: Option<&File>, name: &OsStr) -> io::Result<File> {
    let name = CString::new(name.as_bytes()).map_err(|_| io::ErrorKind::InvalidInput)?;
    let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
    let fd = unsafe {
        match parent {
            Some(parent) => libc::openat(parent.as_raw_fd(), name.as_ptr(), flags),
            None => libc::open(name.as_ptr(), flags),
        }
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_fd(fd) })
}

#[cfg(unix)]
fn open_directory_component(parent: &File, name: &OsStr, follow_symlink: bool) -> io::Result<File> {
    let name = CString::new(name.as_bytes()).map_err(|_| io::ErrorKind::InvalidInput)?;
    let mut flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC;
    if !follow_symlink {
        flags |= libc::O_NOFOLLOW;
    }
    let fd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_fd(fd) })
}

#[cfg(not(unix))]
fn add_no_follow(options: &mut OpenOptions) {
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        // Keep the reparse point itself open so metadata checks below reject
        // a symlink/junction instead of silently traversing it.
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
}

/// Read a local integrity object through [`open_regular`].
pub(crate) fn read(path: &Path) -> io::Result<Vec<u8>> {
    let mut file = open_regular(path)?;
    let mut bytes = Vec::new();
    io::Read::read_to_end(&mut file, &mut bytes)?;
    Ok(bytes)
}

/// Delete the currently opened regular entry through directory descriptors.
/// The caller owns the scope lifecycle fence; no saved digest list authorizes
/// this operation. Intermediate components and the final entry are no-follow.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct RegularIdentity {
    pub size: u64,
    #[cfg(unix)]
    device: u64,
    #[cfg(unix)]
    inode: u64,
    #[cfg(unix)]
    modified: (i64, i64),
    #[cfg(unix)]
    changed: (i64, i64),
}

impl RegularIdentity {
    pub(crate) fn from_metadata(metadata: &std::fs::Metadata) -> io::Result<Self> {
        #[cfg(unix)]
        use std::os::unix::fs::MetadataExt;
        if !metadata.is_file() || metadata.file_type().is_symlink() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "cache entry is not regular",
            ));
        }
        Ok(Self {
            size: metadata.len(),
            #[cfg(unix)]
            device: metadata.dev(),
            #[cfg(unix)]
            inode: metadata.ino(),
            #[cfg(unix)]
            modified: (metadata.mtime(), metadata.mtime_nsec()),
            #[cfg(unix)]
            changed: (metadata.ctime(), metadata.ctime_nsec()),
        })
    }
}

#[cfg(unix)]
pub(crate) struct PreparedRemoval {
    parent: File,
    entry: File,
    name: std::ffi::CString,
    expected: RegularIdentity,
}

#[cfg(unix)]
pub(crate) fn prepare_current_regular(
    directory: &Path,
    name: &str,
    expected: RegularIdentity,
) -> io::Result<Option<PreparedRemoval>> {
    use std::{
        ffi::CString,
        os::fd::{AsRawFd, FromRawFd},
        path::Component,
    };
    if !directory.is_absolute()
        || name.is_empty()
        || name.contains(['/', '\\', '\0'])
        || name == "."
        || name == ".."
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid cache retirement path",
        ));
    }
    let root = CString::new("/").unwrap();
    let fd = unsafe {
        libc::open(
            root.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let mut parent = unsafe { File::from_raw_fd(fd) };
    let mut first_component = true;
    for component in directory.components() {
        match component {
            Component::RootDir | Component::CurDir => continue,
            Component::Normal(part) => {
                let follow_system_symlink = first_component
                    && cfg!(target_os = "macos")
                    && matches!(part.to_str(), Some("var" | "tmp" | "etc"));
                parent = open_directory_component(&parent, part, follow_system_symlink)?;
                first_component = false;
            }
            _ => return Err(io::Error::from(io::ErrorKind::InvalidInput)),
        }
    }
    let name = CString::new(name).map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
    let fd = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            name.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let error = io::Error::last_os_error();
        return if error.kind() == io::ErrorKind::NotFound {
            Ok(None)
        } else {
            Err(error)
        };
    }
    let entry = unsafe { File::from_raw_fd(fd) };
    let opened = entry.metadata()?;
    if RegularIdentity::from_metadata(&opened)? != expected {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "cache retirement entry changed",
        ));
    }
    match entry.try_lock() {
        Ok(()) => {}
        Err(std::fs::TryLockError::WouldBlock) => return Err(io::ErrorKind::WouldBlock.into()),
        Err(std::fs::TryLockError::Error(error)) => return Err(error),
    }
    let removal = PreparedRemoval {
        parent,
        entry,
        name,
        expected,
    };
    removal.verify()?;
    Ok(Some(removal))
}

#[cfg(unix)]
impl PreparedRemoval {
    pub(crate) fn verify(&self) -> io::Result<()> {
        use std::os::{fd::AsRawFd, unix::fs::MetadataExt};
        let opened = self.entry.metadata()?;
        let mut current: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe {
            libc::fstatat(
                self.parent.as_raw_fd(),
                self.name.as_ptr(),
                &mut current,
                libc::AT_SYMLINK_NOFOLLOW,
            )
        } < 0
        {
            return Err(io::Error::last_os_error());
        }
        // MetadataExt::dev uses u64 on Unix, while libc::dev_t is signed on
        // macOS. Use the same conversion as the standard metadata accessor.
        #[allow(clippy::unnecessary_cast)]
        let current_device = current.st_dev as u64;
        if current_device != opened.dev()
            || current.st_ino != opened.ino()
            || current.st_size < 0
            || current.st_size as u64 != self.expected.size
            || current.st_mode & libc::S_IFMT != libc::S_IFREG
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "cache retirement lifetime changed",
            ));
        }
        if RegularIdentity::from_metadata(&opened)? != self.expected {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "cache retirement object changed",
            ));
        }
        Ok(())
    }
    pub(crate) fn remove(self) -> io::Result<bool> {
        use std::os::fd::AsRawFd;
        self.verify()?;
        if unsafe { libc::unlinkat(self.parent.as_raw_fd(), self.name.as_ptr(), 0) } < 0 {
            return Err(io::Error::last_os_error());
        }
        self.parent.sync_all()?;
        Ok(true)
    }
}

#[cfg(not(unix))]
pub(crate) struct PreparedRemoval;

#[cfg(not(unix))]
pub(crate) fn prepare_current_regular(
    _directory: &Path,
    _name: &str,
    _expected: RegularIdentity,
) -> io::Result<Option<PreparedRemoval>> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "managed cache retirement requires directory-descriptor support",
    ))
}

#[cfg(not(unix))]
impl PreparedRemoval {
    pub(crate) fn verify(&self) -> io::Result<()> {
        Err(io::ErrorKind::Unsupported.into())
    }
    pub(crate) fn remove(self) -> io::Result<bool> {
        Err(io::ErrorKind::Unsupported.into())
    }
}

/// Create a directory chain after checking every existing component is a
/// real directory.  `std::fs::create_dir_all` follows intermediate symlinks;
/// that is unsafe for cache and authority roots because a redirected parent
/// can move integrity state outside the configured domain.  The second check
/// catches a symlink already present at the requested leaf after creation.
///
/// This is a conservative preflight.  Callers still use regular descriptor
/// opens for files, so a concurrent component replacement cannot turn a file
/// read into a symlink traversal.  A future dirfd/openat implementation can
/// replace this helper without changing call sites.
pub(crate) fn create_dir_all_no_symlink(path: &Path) -> io::Result<()> {
    validate_directory_chain(path)?;
    std::fs::create_dir_all(path)?;
    validate_directory_chain(path)
}

fn validate_directory_chain(path: &Path) -> io::Result<()> {
    let mut cursor = PathBuf::from(path);
    loop {
        match std::fs::symlink_metadata(&cursor) {
            Ok(metadata) => {
                if metadata.file_type().is_symlink() {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        format!("directory component is a symlink: {}", cursor.display()),
                    ));
                }
                if !metadata.is_dir() {
                    return Err(io::Error::new(
                        io::ErrorKind::NotADirectory,
                        format!(
                            "directory component is not a directory: {}",
                            cursor.display()
                        ),
                    ));
                }
                return Ok(());
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let parent = cursor.parent().map(Path::to_path_buf);
                match parent {
                    Some(parent) if parent != cursor => cursor = parent,
                    _ => return Ok(()),
                }
            }
            Err(error) => return Err(error),
        }
    }
}

#[cfg(test)]
mod tests {
    #[cfg(unix)]
    #[test]
    fn all_fixed_record_writers_reject_a_final_symlink() {
        use std::{fs, os::unix::fs::symlink};

        let temp = tempfile::tempdir().unwrap();
        let target = temp.path().join("outside");
        let link = temp.path().join("record");
        fs::write(&target, b"sentinel").unwrap();
        for open in [
            super::open_rw_create as fn(&std::path::Path) -> std::io::Result<std::fs::File>,
            super::open_write_truncate,
            super::open_append_create,
            super::open_write,
            super::open_create_new,
        ] {
            symlink(&target, &link).unwrap();
            assert!(open(&link).is_err());
            fs::remove_file(&link).unwrap();
            assert_eq!(fs::read(&target).unwrap(), b"sentinel");
        }
    }

    #[cfg(unix)]
    #[test]
    fn all_fixed_record_opens_reject_an_intermediate_symlink_directory() {
        use std::{fs, os::unix::fs::symlink, path::Path};

        let temp = tempfile::tempdir().unwrap();
        let real = temp.path().join("real");
        let outside = temp.path().join("outside");
        let link = temp.path().join("link");
        fs::create_dir(&real).unwrap();
        fs::create_dir(&outside).unwrap();
        symlink(&outside, &link).unwrap();

        for (name, open, needs_existing) in [
            (
                "read",
                super::open_regular as fn(&Path) -> std::io::Result<std::fs::File>,
                true,
            ),
            ("read-nonblocking", super::open_regular_nonblocking, true),
            ("read-write", super::open_rw_create, true),
            ("truncate", super::open_write_truncate, true),
            ("append", super::open_append_create, true),
            ("write", super::open_write, true),
            ("create-new", super::open_create_new, false),
        ] {
            let normal = real.join(name);
            let redirected = outside.join(name);
            if needs_existing {
                fs::write(&normal, b"sentinel").unwrap();
                fs::write(&redirected, b"sentinel").unwrap();
            }

            open(&normal).unwrap();
            assert!(open(&link.join(name)).is_err(), "{name} followed symlink");
            if needs_existing {
                assert_eq!(fs::read(&redirected).unwrap(), b"sentinel");
            } else {
                assert!(!redirected.exists());
            }
        }
    }
}
