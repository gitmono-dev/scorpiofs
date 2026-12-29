use std::os::unix::fs::symlink;

use super::*;

fn seed(base: &Path) -> Image {
    let uid = mount_owner().uid;
    let blobs = base.join("blobs");
    DirBuilder::new().mode(0o700).create(&blobs).unwrap();
    let raw = b"read-only fixture";
    let name = hex::encode(digest::digest(&SHA256, raw).as_ref());
    fs::write(blobs.join(&name), raw).unwrap();
    fs::write(base.join("bootstrap"), b"metadata").unwrap();
    let (bootstrap_sha256, blob_sha256, image_bytes) = fingerprints(base, uid, true).unwrap();
    let image = Image {
        key: "key".into(),
        snapshot_id: "snapshot".into(),
        bootstrap_sha256,
        blob_sha256,
        files: 1,
        directories: 1,
        logical_bytes: raw.len() as u64,
        image_bytes,
    };
    seal(base, &image).unwrap();
    image
}

#[test]
fn image_owner_scope_snapshot_and_tool_all_partition_reuse() {
    let id = |d, s, v, u, g, t| image_key(d, s, v, (u, g), t).unwrap();
    let a = id("d", "/a", "s", 1, 2, "x");
    assert!(hex_id(&a));
    for b in [
        id("other", "/a", "s", 1, 2, "x"),
        id("d", "/b", "s", 1, 2, "x"),
        id("d", "/a", "t", 1, 2, "x"),
        id("d", "/a", "s", 2, 2, "x"),
        id("d", "/a", "s", 1, 3, "x"),
        id("d", "/a", "s", 1, 2, "y"),
    ] {
        assert_ne!(a, b);
    }
}

#[test]
fn failed_or_competing_writer_never_replaces_a_published_image() {
    let tmp = tempfile::tempdir().unwrap();
    let dest = tmp.path().join("winner");
    let abandoned = Staging::new(tmp.path()).unwrap();
    fs::write(abandoned.path.join("partial"), b"not ready").unwrap();
    drop(abandoned);
    assert!(!dest.exists() && tmp.path().read_dir().unwrap().next().is_none());
    let a = Staging::new(tmp.path()).unwrap();
    let b = Staging::new(tmp.path()).unwrap();
    seed(&a.path);
    a.publish(&dest).unwrap();
    assert!(b.publish(&dest).is_err());
    assert_eq!(tmp.path().read_dir().unwrap().count(), 1);
    let uid = mount_owner().uid;
    assert!(reopen(&dest, uid, "bad", "snapshot").is_err());
    assert!(reopen(&dest, uid, "key", "bad").is_err());
    assert!(reopen(&dest, uid, "key", "snapshot").is_ok());
}

#[test]
fn no_follow_and_integrity_checks_cover_both_devices() {
    for corrupt in ["bootstrap", "blob", "link", "writable", "alias"] {
        let tmp = tempfile::tempdir().unwrap();
        let stage = Staging::new(tmp.path()).unwrap();
        let im = seed(&stage.path);
        let file = if corrupt == "blob" {
            stage.path.join("blobs").join(im.blob_sha256)
        } else {
            stage.path.join("bootstrap")
        };
        match corrupt {
            "link" => {
                let original = tmp.path().join("other");
                fs::rename(&file, &original).unwrap();
                symlink(original, &file).unwrap();
            }
            "writable" => fs::set_permissions(&file, Permissions::from_mode(0o600)).unwrap(),
            "alias" => fs::hard_link(&file, tmp.path().join("alias")).unwrap(),
            _ => {
                fs::set_permissions(&file, Permissions::from_mode(0o600)).unwrap();
                fs::write(&file, b"changed!").unwrap();
                fs::set_permissions(&file, Permissions::from_mode(0o400)).unwrap();
            }
        }
        assert!(
            reopen(&stage.path, mount_owner().uid, "key", "snapshot").is_err(),
            "{corrupt}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn one_builder_at_a_time_for_the_same_image() {
    let tmp = tempfile::tempdir().unwrap();
    let lock = tmp.path().join("key.lock");
    let uid = mount_owner().uid;
    let first = admission(lock.clone(), uid).await.unwrap();
    let file = open(&lock).unwrap();
    assert!(matches!(
        file.try_lock(),
        Err(std::fs::TryLockError::WouldBlock)
    ));
    drop(first);
    file.try_lock().unwrap();
    drop(file);
    drop(admission(lock, uid).await.unwrap());
}
