//! Actual MST/2 HTTP snapshot lower and a private writable workspace upper.

use std::path::PathBuf;

use libfuse_fs::{
    passthrough::{config::Config as UpperConfig, PassthroughFs},
    unionfs::{config::Config as OverlayConfig, OverlayFs},
    util::whiteout::WhiteoutFormat,
};

use super::*;

fn request() -> Request {
    let owner = crate::util::mount_owner::mount_owner();
    Request {
        uid: owner.uid,
        gid: owner.gid,
        pid: std::process::id(),
        ..Request::default()
    }
}

async fn close_overlay(overlay: OverlayFs, lower: Arc<Mst2Fuse>) {
    overlay.recover_all_copyups().await.unwrap();
    let gone = Arc::downgrade(&lower);
    drop(overlay);
    drop(lower);
    // libfuse-fs RealInode::Drop schedules actual lower.forget futures which
    // retain a Layer Arc. Wait for those real owners, not an assumed drop time.
    tokio::time::timeout(Duration::from_secs(5), async {
        while gone.strong_count() != 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
}

fn original_large_file(full_chunks: u64) -> Vec<u8> {
    let mut original = Vec::new();
    for index in 0..=full_chunks {
        original.extend(vec![
            index as u8;
            if index == full_chunks {
                7
            } else {
                CHUNK_SIZE as usize
            }
        ]);
    }
    original
}

fn private_payload(root: &std::path::Path) -> PathBuf {
    let stages: Vec<_> = std::fs::read_dir(root)
        .unwrap()
        .map(|entry| entry.unwrap())
        .filter(|entry| {
            entry
                .file_name()
                .to_string_lossy()
                .starts_with(".libfuse-copyup-")
        })
        .collect();
    assert_eq!(stages.len(), 1, "expected one real private copy-up owner");
    stages[0].path().join("payload")
}

fn assert_private_storage_released(root: &std::path::Path) {
    assert_eq!(
        std::fs::read_dir(root)
            .unwrap()
            .map(|entry| entry.unwrap().file_name())
            .collect::<Vec<_>>(),
        [std::ffi::OsString::from("upper")]
    );
    // Observe descriptors for this operation's actual private namespace,
    // including deleted files. Unrelated concurrent test descriptors do not
    // affect this witness.
    for descriptor in std::fs::read_dir("/proc/self/fd").unwrap() {
        let Ok(target) = std::fs::read_link(descriptor.unwrap().path()) else {
            continue;
        };
        assert!(
            !target.starts_with(root) || !target.to_string_lossy().contains(".libfuse-copyup-"),
            "private descriptor still owned: {}",
            target.display()
        );
    }
}

async fn overlay(server: &Server) -> (Arc<Mst2Fuse>, OverlayFs, tempfile::TempDir, PathBuf) {
    stack_overlay(Arc::new(server.view(false).await)).await
}

async fn stack_overlay(
    lower: Arc<Mst2Fuse>,
) -> (Arc<Mst2Fuse>, OverlayFs, tempfile::TempDir, PathBuf) {
    let temp = tempfile::tempdir().unwrap();
    let upper_path = temp.path().join("upper");
    std::fs::create_dir(&upper_path).unwrap();
    let upper = PassthroughFs::<()>::new(UpperConfig {
        root_dir: upper_path.clone(),
        do_import: true,
        writeback: false,
        whiteout_format: WhiteoutFormat::OciWhiteout,
        ..Default::default()
    })
    .unwrap();
    upper.import().await.unwrap();
    let overlay = OverlayFs::new(
        Some(Arc::new(upper)),
        vec![lower.clone()],
        OverlayConfig {
            do_import: true,
            ..Default::default()
        },
        1,
    )
    .unwrap();
    overlay.init(request()).await.unwrap();
    (lower, overlay, temp, upper_path)
}

#[path = "fuse_missing_burst_tests.rs"]
mod missing_burst_tests;

fn burst_fixture() -> Fixture {
    let mut fixture = Fixture::new(false, true);
    let mut entries = Vec::new();
    fixture.bodies.clear();
    for index in 0..96u8 {
        let name = format!("input{index:03}");
        let body = vec![index; 8192];
        entries.push(Entry::file(
            EntryKind::Regular,
            name.as_bytes(),
            body.len() as u64,
            hash(&body),
        ));
        fixture.bodies.insert(name, body);
    }
    fixture.page = Page::build(&entries).unwrap();
    fixture.descriptor.metadata_root = page_id(&fixture.page);
    fixture
}

// Hold the only blocking thread until the whole burst has reached the
// lower. This makes saturation deterministic even on a warm kernel cache.
#[test]
fn overlay_cold_cas_burst_drains_without_eio_or_wire_fallback() {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap()
        .block_on(cold_cas_burst());
}

async fn cold_cas_burst() {
    use crate::util::fenced_fs::FencedFilesystem;

    let _serial = TEST_LOCK.lock().await;
    let fixture = burst_fixture();
    let server = Server::start(fixture, 8 * 1024 * 1024).await;
    let (_store_root, store, lower) = server.stored_view().await;
    let profile = ReadProfile::new();
    let lower = Arc::new(lower.with_read_profile(Some(profile.clone())));
    let (lower, overlay, _root, upper) = stack_overlay(lower).await;
    let fs = FencedFilesystem::with_read_profile(overlay, Some(profile.clone()));
    let req = request();
    let mut handles = Vec::new();
    for (name, body) in &server.fixture.bodies {
        std::fs::write(store.content_dir().join(hex::encode(hash(body))), body).unwrap();
        let inode = fs
            .lookup(req, ROOT_INODE, OsStr::new(name))
            .await
            .unwrap()
            .attr
            .ino;
        let opened = fs.open(req, inode, libc::O_RDONLY as u32).await.unwrap();
        handles.push((inode, opened.fh));
    }
    let (release, blocked) = std::sync::mpsc::channel::<()>();
    let blocker = tokio::task::spawn_blocking(move || {
        // Sender drop also releases this thread on an assertion failure.
        let _ = blocked.recv();
    });
    let mut burst = Box::pin(tokio::task::unconstrained(futures::future::join_all(
        handles
            .iter()
            .map(|&(inode, fh)| fs.read(req, inode, fh, 0, 8192)),
    )));
    assert!(futures::poll!(burst.as_mut()).is_pending());
    let busy = profile.snapshot();
    drop(release);
    blocker.await.unwrap();
    let replies = tokio::time::timeout(Duration::from_secs(5), burst)
        .await
        .unwrap();
    let done = profile.snapshot();
    assert_eq!(busy.metric(Metric::OwnerCacheMiss), handles.len() as u64);
    assert!(busy.workers_active <= 16);
    assert_eq!(done.metric(Metric::WorkerRejected), 0);
    assert_eq!(done.workers_active, 0);
    assert_eq!(done.metric(Metric::WorkerBackingHit), handles.len() as u64);
    assert_eq!(done.metric(Metric::ReplyPayloadCopyBytes), 0);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 0);
    for ((inode, fh), (reply, expected)) in handles
        .into_iter()
        .zip(replies.into_iter().zip(server.fixture.bodies.values()))
    {
        assert_eq!(reply.unwrap().data.as_ref(), expected);
        fs.release(req, inode, fh, 0, 0, false).await.unwrap();
    }
    assert_eq!(std::fs::read_dir(upper).unwrap().count(), 0);
    let gone = Arc::downgrade(&lower);
    drop((fs, lower));
    tokio::time::timeout(Duration::from_secs(5), async {
        while gone.strong_count() != 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(server.reader.content_usage().output_bytes, 0);
    assert_eq!(server.reader.content_usage().construction_bytes, 0);
}

#[tokio::test]
async fn overlay_warm_cas_hits_skip_reinsertion() {
    let _serial = TEST_LOCK.lock().await;
    let server = Server::start(Fixture::new(false, true), 8 * 1024 * 1024).await;
    let (_root, store, lower) = server.stored_view().await;
    let profile = ReadProfile::new();
    let lower = Arc::new(lower.with_read_profile(Some(profile.clone())));
    let (lower, overlay, _temp, _) = stack_overlay(lower).await;
    let req = request();
    let mut handles = Vec::new();
    for index in 0..17u8 {
        let name = format!("file{index:03}");
        let body = &server.fixture.bodies[&name];
        std::fs::write(store.content_dir().join(hex::encode(hash(body))), body).unwrap();
        let inode = overlay
            .lookup(req, ROOT_INODE, OsStr::new(&name))
            .await
            .unwrap()
            .attr
            .ino;
        let file = overlay
            .open(req, inode, libc::O_RDONLY as u32)
            .await
            .unwrap();
        drop(overlay.read(req, inode, file.fh, 0, 1).await.unwrap());
        handles.push((inode, file.fh, index));
    }
    let before = profile.snapshot();
    for _ in 0..64 {
        for &(inode, fh, index) in &handles {
            let reply = overlay.read(req, inode, fh, 17, 31).await.unwrap();
            assert_eq!(reply.data.as_ref(), &[index; 31]);
        }
    }
    let after = profile.snapshot();
    let delta = |metric| after.metric(metric) - before.metric(metric);
    assert_eq!(delta(Metric::OwnerCacheHit), handles.len() as u64 * 64);
    assert_eq!(delta(Metric::WorkerAdmitted), 0);
    assert_eq!(
        after.phases[Phase::CacheInsert as usize].calls,
        before.phases[Phase::CacheInsert as usize].calls
    );
    assert_eq!(delta(Metric::CacheInsertProbes), 0);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 0);
    for (inode, fh, _) in handles {
        overlay.release(req, inode, fh, 0, 0, false).await.unwrap();
    }
    close_overlay(overlay, lower).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn modern_copy_up_append_truncate_and_upper_fsync_preserve_the_open_fixed_lower() {
    let _serial = TEST_LOCK.lock().await;
    let server = Server::start(Fixture::new(false, true), 1024 * 1024).await;
    let (lower, overlay, _temp, upper) = overlay(&server).await;
    let req = request();
    let file = overlay
        .lookup(req, ROOT_INODE, OsStr::new("file001"))
        .await
        .unwrap()
        .attr
        .ino;
    let old = overlay
        .open(req, file, libc::O_RDONLY as u32)
        .await
        .unwrap();
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 0);
    let slots = server.reader.content_usage().output_bytes;
    let retained = overlay.read(req, file, old.fh, 17, 31).await.unwrap();
    let paid = server.reader.content_usage().output_bytes - slots;
    assert_eq!(retained.data.as_ref(), [1; 31]);
    let flags = (libc::O_RDWR | libc::O_APPEND) as u32;
    let writable = overlay.open(req, file, flags).await.unwrap();
    // The actual O_APPEND handle must append even when the supplied offset is0.
    assert_eq!(
        overlay
            .write(req, file, writable.fh, 0, b"tail", 0, flags)
            .await
            .unwrap()
            .written,
        4
    );
    overlay.fsync(req, file, writable.fh, false).await.unwrap();
    let mut expected = vec![1; 8192];
    expected.extend_from_slice(b"tail");
    assert_eq!(std::fs::read(upper.join("file001")).unwrap(), expected);
    assert_eq!(
        overlay
            .read(req, file, old.fh, 8190, 8)
            .await
            .unwrap()
            .data
            .as_ref(),
        [1; 2]
    );
    overlay
        .release(req, file, writable.fh, flags, 0, false)
        .await
        .unwrap();
    let trunc_flags = (libc::O_RDWR | libc::O_TRUNC) as u32;
    let truncated = overlay.open(req, file, trunc_flags).await.unwrap();
    assert_eq!(std::fs::metadata(upper.join("file001")).unwrap().len(), 0);
    assert_eq!(
        overlay
            .write(req, file, truncated.fh, 0, b"new", 0, trunc_flags)
            .await
            .unwrap()
            .written,
        3
    );
    overlay.fsync(req, file, truncated.fh, true).await.unwrap();
    overlay
        .release(req, file, truncated.fh, trunc_flags, 0, false)
        .await
        .unwrap();
    let reopened = overlay
        .open(req, file, libc::O_RDONLY as u32)
        .await
        .unwrap();
    assert_eq!(
        overlay
            .read(req, file, reopened.fh, 0, 64)
            .await
            .unwrap()
            .data
            .as_ref(),
        b"new"
    );
    overlay
        .release(req, file, reopened.fh, 0, 0, false)
        .await
        .unwrap();
    assert_eq!(
        overlay
            .read(req, file, old.fh, 0, 4)
            .await
            .unwrap()
            .data
            .as_ref(),
        [1; 4]
    );
    overlay
        .release(req, file, old.fh, 0, 0, false)
        .await
        .unwrap();
    assert_eq!(read(&lower, "file001", 0, 4).await.data.as_ref(), [1; 4]);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 1);
    assert_eq!(server.fixture.metadata.lock().unwrap().len(), 1);
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, paid);
    assert_eq!(retained.data.as_ref(), [1; 31]);
    drop(retained);
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn copied_up_modern_file_keeps_its_live_upper_handle_after_unlink_and_whiteout() {
    let _serial = TEST_LOCK.lock().await;
    let server = Server::start(Fixture::new(false, true), 1024 * 1024).await;
    let (lower, overlay, _temp, upper) = overlay(&server).await;
    let req = request();
    let name = OsStr::new("file002");
    let file = overlay
        .lookup(req, ROOT_INODE, name)
        .await
        .unwrap()
        .attr
        .ino;
    let flags = libc::O_RDWR as u32;
    let opened = overlay.open(req, file, flags).await.unwrap();
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 1);
    assert_eq!(
        overlay
            .write(req, file, opened.fh, 0, b"upper", 0, flags)
            .await
            .unwrap()
            .written,
        5
    );
    overlay.unlink(req, ROOT_INODE, name).await.unwrap();
    assert_eq!(
        i32::from(overlay.lookup(req, ROOT_INODE, name).await.unwrap_err()),
        -libc::ENOENT
    );
    assert!(!upper.join("file002").exists());
    assert!(upper.join(".wh.file002").exists());
    assert_eq!(
        overlay
            .read(req, file, opened.fh, 0, 5)
            .await
            .unwrap()
            .data
            .as_ref(),
        b"upper"
    );
    assert_eq!(
        overlay
            .write(req, file, opened.fh, 5, b"tail", 0, flags)
            .await
            .unwrap()
            .written,
        4
    );
    overlay.fsync(req, file, opened.fh, false).await.unwrap();
    assert_eq!(
        overlay
            .read(req, file, opened.fh, 0, 9)
            .await
            .unwrap()
            .data
            .as_ref(),
        b"uppertail"
    );
    overlay
        .release(req, file, opened.fh, flags, 0, false)
        .await
        .unwrap();
    assert_eq!(
        i32::from(overlay.lookup(req, ROOT_INODE, name).await.unwrap_err()),
        -libc::ENOENT
    );
    assert_eq!(read(&lower, "file002", 0, 9).await.data.as_ref(), [2; 9]);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 1);
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn editor_temp_fsync_rename_and_directory_fsync_replace_upper_without_mutating_lower() {
    let _serial = TEST_LOCK.lock().await;
    let server = Server::start(Fixture::new(false, true), 1024 * 1024).await;
    let (lower, overlay, _temp, upper) = overlay(&server).await;
    let req = request();
    let original_name = OsStr::new("file003");
    let original = overlay
        .lookup(req, ROOT_INODE, original_name)
        .await
        .unwrap()
        .attr
        .ino;
    let old = overlay
        .open(req, original, libc::O_RDONLY as u32)
        .await
        .unwrap();
    let prior = overlay.read(req, original, old.fh, 0, 4).await.unwrap();
    let temporary_name = OsStr::new(".file003.editor-tmp");
    let flags = libc::O_RDWR as u32;
    let created = overlay
        .create(req, ROOT_INODE, temporary_name, 0o644, flags)
        .await
        .unwrap();
    let inode = created.attr.ino;
    assert_eq!(
        overlay
            .write(req, inode, created.fh, 0, b"replacement\n", 0, flags)
            .await
            .unwrap()
            .written,
        12
    );
    overlay.fsync(req, inode, created.fh, false).await.unwrap();
    overlay
        .release(req, inode, created.fh, flags, 0, false)
        .await
        .unwrap();
    overlay
        .rename(req, ROOT_INODE, temporary_name, ROOT_INODE, original_name)
        .await
        .unwrap();
    let directory = overlay.opendir(req, ROOT_INODE, 0).await.unwrap();
    overlay
        .fsyncdir(req, ROOT_INODE, directory.fh, false)
        .await
        .unwrap();
    overlay
        .releasedir(req, ROOT_INODE, directory.fh, 0)
        .await
        .unwrap();
    assert!(!upper.join(temporary_name).exists());
    assert_eq!(
        std::fs::read(upper.join(original_name)).unwrap(),
        b"replacement\n"
    );
    assert_eq!(
        i32::from(
            overlay
                .lookup(req, ROOT_INODE, temporary_name)
                .await
                .unwrap_err()
        ),
        -libc::ENOENT
    );
    let replaced = overlay
        .lookup(req, ROOT_INODE, original_name)
        .await
        .unwrap()
        .attr;
    assert_eq!(replaced.size, 12);
    let opened = overlay
        .open(req, replaced.ino, libc::O_RDONLY as u32)
        .await
        .unwrap();
    assert_eq!(
        overlay
            .read(req, replaced.ino, opened.fh, 0, 64)
            .await
            .unwrap()
            .data
            .as_ref(),
        b"replacement\n"
    );
    overlay
        .release(req, replaced.ino, opened.fh, 0, 0, false)
        .await
        .unwrap();
    assert_eq!(
        overlay
            .read(req, original, old.fh, 0, 4)
            .await
            .unwrap()
            .data
            .as_ref(),
        [3; 4]
    );
    overlay
        .release(req, original, old.fh, 0, 0, false)
        .await
        .unwrap();
    assert_eq!(read(&lower, "file003", 0, 4).await.data.as_ref(), [3; 4]);
    assert_eq!(prior.data.as_ref(), [3; 4]);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 1);
    drop(prior);
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn actual_large_chunked_copy_up_writes_only_upper_and_leaves_lower_ranges_verified() {
    let _serial = TEST_LOCK.lock().await;
    let server = Server::start(Fixture::new(false, true).with_large(), 8 * 1024 * 1024).await;
    let (lower, overlay, _temp, upper) = overlay(&server).await;
    let req = request();
    let name = OsStr::new("range000");
    let file = overlay
        .lookup(req, ROOT_INODE, name)
        .await
        .unwrap()
        .attr
        .ino;
    let flags = libc::O_RDWR as u32;
    let opened = overlay.open(req, file, flags).await.unwrap();
    assert_eq!(server.fixture.map_requests.load(Ordering::SeqCst), 1);
    assert_eq!(server.fixture.leaf_requests.load(Ordering::SeqCst), 1);
    assert_eq!(server.fixture.chunk_requests.load(Ordering::SeqCst), 3);
    let boundary = CHUNK_SIZE as usize;
    let mut original = vec![0; boundary];
    original.extend(vec![1; boundary]);
    original.extend([2; 7]);
    assert_eq!(std::fs::read(upper.join(name)).unwrap(), original);
    assert_eq!(
        overlay
            .write(
                req,
                file,
                opened.fh,
                CHUNK_SIZE as u64 - 2,
                b"HELLO",
                0,
                flags
            )
            .await
            .unwrap()
            .written,
        5
    );
    overlay.fsync(req, file, opened.fh, false).await.unwrap();
    assert_eq!(
        overlay
            .read(req, file, opened.fh, CHUNK_SIZE as u64 - 2, 5)
            .await
            .unwrap()
            .data
            .as_ref(),
        b"HELLO"
    );
    let mut edited = original;
    edited[boundary - 2..boundary + 3].copy_from_slice(b"HELLO");
    assert_eq!(std::fs::read(upper.join(name)).unwrap(), edited);
    assert_eq!(
        read(&lower, "range000", CHUNK_SIZE as u64 - 2, 5)
            .await
            .data
            .as_ref(),
        [0, 0, 1, 1, 1]
    );
    assert_eq!(
        read(&lower, "range000", 2 * CHUNK_SIZE as u64 + 3, 64)
            .await
            .data
            .as_ref(),
        [2; 4]
    );
    assert_eq!(server.fixture.chunk_requests.load(Ordering::SeqCst), 3);
    assert_eq!(server.fixture.requests.load(Ordering::SeqCst), 0);
    overlay
        .release(req, file, opened.fh, flags, 0, false)
        .await
        .unwrap();
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn late_modern_chunk_failures_leave_no_partial_upper_or_private_resources_and_retry() {
    let _serial = TEST_LOCK.lock().await;
    for mode in [8, 10] {
        let fixture = Fixture::new(false, true).with_large_file(Large::with_full_chunks(5));
        let server = Server::start(fixture, 32 * 1024 * 1024).await;
        let (lower, overlay, temp, upper) = overlay(&server).await;
        let req = request();
        let name = OsStr::new("range000");
        let file = overlay
            .lookup(req, ROOT_INODE, name)
            .await
            .unwrap()
            .attr
            .ino;
        server.fixture.mode.store(mode, Ordering::SeqCst);
        assert_eq!(
            i32::from(
                overlay
                    .open(req, file, libc::O_RDWR as u32)
                    .await
                    .unwrap_err()
            ),
            -libc::EIO
        );
        let failed_attempts = if mode == 10 { 4 } else { 1 };
        assert_eq!(
            server.fixture.chunk_requests.load(Ordering::SeqCst),
            4 + failed_attempts
        );
        assert!(!upper.join(name).exists());
        assert_eq!(std::fs::read_dir(&upper).unwrap().count(), 0);
        assert_private_storage_released(temp.path());
        assert!(overlay.take_copy_up_cleanup_failures().await.is_empty());
        overlay.recover_all_copyups().await.unwrap();
        idle(&server.reader).await;
        assert!(server.reader.content_usage().output_bytes > 0);
        let original = original_large_file(5);
        server.fixture.mode.store(0, Ordering::SeqCst);
        assert_eq!(
            read(&lower, "range000", 0, original.len() as u32)
                .await
                .data
                .as_ref(),
            original
        );
        let opened = overlay.open(req, file, libc::O_RDWR as u32).await.unwrap();
        assert_eq!(std::fs::read(upper.join(name)).unwrap(), original);
        assert_eq!(
            server.fixture.chunk_requests.load(Ordering::SeqCst),
            6 + failed_attempts
        );
        overlay
            .release(req, file, opened.fh, 0, 0, false)
            .await
            .unwrap();
        assert_private_storage_released(temp.path());
        close_overlay(overlay, lower).await;
        idle(&server.reader).await;
        assert_eq!(server.reader.content_usage().output_bytes, 0);
    }
}

#[tokio::test]
async fn cancelled_modern_copy_up_recovers_the_written_private_block_and_keeps_other_inodes_live() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(false, true).with_large_file(Large::with_full_chunks(5));
    let server = Server::start(fixture, 32 * 1024 * 1024).await;
    let (lower, overlay, temp, upper) = overlay(&server).await;
    let overlay = Arc::new(overlay);
    let req = request();
    let name = OsStr::new("range000");
    let file = overlay
        .lookup(req, ROOT_INODE, name)
        .await
        .unwrap()
        .attr
        .ino;
    server.fixture.mode.store(9, Ordering::SeqCst);
    let task = tokio::spawn({
        let overlay = overlay.clone();
        async move { overlay.open(req, file, libc::O_RDWR as u32).await }
    });
    tokio::time::timeout(Duration::from_secs(5), async {
        while server.fixture.emitted.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert!(
        !task.is_finished(),
        "pending CHUNK body published an upper handle"
    );
    assert_eq!(server.fixture.chunk_requests.load(Ordering::SeqCst), 5);
    let original = original_large_file(5);
    assert_eq!(
        std::fs::read(private_payload(temp.path())).unwrap(),
        original[..4 * CHUNK_SIZE as usize]
    );
    assert!(!upper.join(name).exists());
    assert_eq!(std::fs::read_dir(&upper).unwrap().count(), 0);
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    // A retained cancelled job cannot block a real independent writable inode.
    let other = overlay
        .lookup(req, ROOT_INODE, OsStr::new("file001"))
        .await
        .unwrap()
        .attr
        .ino;
    let opened = tokio::time::timeout(
        Duration::from_secs(5),
        overlay.open(req, other, libc::O_RDWR as u32),
    )
    .await
    .unwrap()
    .unwrap();
    overlay
        .release(req, other, opened.fh, 0, 0, false)
        .await
        .unwrap();
    assert_eq!(std::fs::read(upper.join("file001")).unwrap(), [1; 8192]);
    tokio::time::timeout(Duration::from_secs(5), overlay.recover_all_copyups())
        .await
        .unwrap()
        .unwrap();
    assert!(!upper.join(name).exists());
    assert_private_storage_released(temp.path());
    assert!(overlay.take_copy_up_cleanup_failures().await.is_empty());
    idle(&server.reader).await;
    server.fixture.mode.store(0, Ordering::SeqCst);
    assert_eq!(
        read(&lower, "range000", 0, original.len() as u32)
            .await
            .data
            .as_ref(),
        original
    );
    let opened = overlay.open(req, file, libc::O_RDWR as u32).await.unwrap();
    assert_eq!(std::fs::read(upper.join(name)).unwrap(), original);
    overlay
        .release(req, file, opened.fh, 0, 0, false)
        .await
        .unwrap();
    assert_private_storage_released(temp.path());
    let overlay = Arc::try_unwrap(overlay).unwrap_or_else(|_| panic!("unexpected overlay owner"));
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}

#[tokio::test]
async fn retirement_wait_tracks_a_cancelled_caller_until_modern_copy_and_orphan_release_finish() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new(false, true).with_large_file(Large::with_full_chunks(5));
    let server = Server::start(fixture, 32 * 1024 * 1024).await;
    let (lower, overlay, temp, upper) = overlay(&server).await;
    let mut fenced = crate::util::fenced_fs::FencedFilesystem::new(overlay);
    let req = request();
    let name = OsStr::new("range000");
    let file = fenced.lookup(req, ROOT_INODE, name).await.unwrap().attr.ino;
    server.fixture.mode.store(11, Ordering::SeqCst);
    let caller = tokio::spawn({
        let mounted = fenced.clone();
        async move { mounted.open(req, file, libc::O_RDWR as u32).await }
    });
    tokio::time::timeout(Duration::from_secs(5), async {
        while server.fixture.chunk_requests.load(Ordering::SeqCst) < 5 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    let original = original_large_file(5);
    assert_eq!(
        std::fs::read(private_payload(temp.path())).unwrap(),
        original[..4 * CHUNK_SIZE as usize]
    );
    caller.abort();
    assert!(caller.await.unwrap_err().is_cancelled());
    assert_eq!(
        fenced
            .wait_for_retired_owners(Duration::from_millis(30))
            .await
            .unwrap_err()
            .kind(),
        std::io::ErrorKind::TimedOut
    );
    assert!(!fenced.fence().is_uncertain());
    assert!(!upper.join(name).exists());
    // Canceling the reply keeps the actual mutation alive. Complete both late
    // HTTP requests; its successful open becomes an orphan and is released.
    server.fixture.release.add_permits(2);
    fenced
        .wait_for_retired_owners(Duration::from_secs(5))
        .await
        .unwrap();
    fenced.fence().seal().await.unwrap();
    fenced.inner().recover_all_copyups().await.unwrap();
    assert_eq!(std::fs::read(upper.join(name)).unwrap(), original);
    assert_private_storage_released(temp.path());
    assert_eq!(
        read(&lower, "range000", 0, original.len() as u32)
            .await
            .data
            .as_ref(),
        original
    );
    let inner = fenced.inner().clone();
    drop(fenced);
    let overlay = Arc::try_unwrap(inner).unwrap_or_else(|_| panic!("unexpected native owner"));
    close_overlay(overlay, lower).await;
    idle(&server.reader).await;
    assert_eq!(server.reader.content_usage().output_bytes, 0);
}
