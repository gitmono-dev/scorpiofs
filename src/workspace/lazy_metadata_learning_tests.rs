//! Real HTTP lazy reads learn shared hints without hydrating any body.

use std::{ffi::OsStr, fs, path::PathBuf, time::Duration};

use asyncfuse::raw::prelude::{Filesystem, Request};
use mst2_codec::metapage::BranchChild;

use super::*;
use crate::{
    snapshot::{
        fuse::Mst2Fuse, incremental::page_write_hooks, CacheLimits, ContentBudget, ScopeCache,
        PROCESS_CONSTRUCTION_BYTES,
    },
    workspace::cache,
};

// Learning is best effort. Unrelated tests must not occupy all four
// process-wide IO slots while a fixture asserts that a page was persisted.
// Limit only independent fixtures. Concurrent readers/writers within each
// scenario still race normally, and the pressure worker has its own process.
static LEARNING_FIXTURES: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(3);

fn fixture(version: u8) -> Fixture {
    let mut fixture = Fixture::new(true, false, false);
    fixture.descriptor.namespace_view_id = [0x70 + version; 32];
    let stable = b"unchanged nested file".to_vec();
    let changed = format!("version-{version}").into_bytes();
    let child = Page::build(&[Entry::file(
        EntryKind::Regular,
        b"needed",
        stable.len() as u64,
        hash(&stable),
    )])
    .unwrap();
    let root = Page::build(&[
        Entry::file(
            EntryKind::Regular,
            b"changed",
            changed.len() as u64,
            hash(&changed),
        ),
        Entry::dir(b"stable", page_id(&child)),
    ])
    .unwrap();
    fixture.descriptor.metadata_root = page_id(&root);
    fixture.pages = BTreeMap::from([("/".into(), root), ("/stable".into(), child)]);
    fixture.bodies = BTreeMap::from([
        ("/changed".into(), changed),
        ("/stable/needed".into(), stable),
    ]);
    fixture
}

type ContentControls = BTreeMap<String, Vec<u8>>;

fn content_controls(store: &DurableStore) -> ContentControls {
    let mut controls = ContentControls::new();
    for entry in fs::read_dir(store.content_dir()).unwrap() {
        let entry = entry.unwrap();
        assert!(
            entry.file_type().unwrap().is_file(),
            "metadata-only content directory contains a non-regular entry"
        );
        let name = entry.file_name().into_string().unwrap();
        assert!(
            matches!(name.as_str(), "authority.json" | "authority.lock"),
            "unexpected metadata-only content entry: {name}"
        );
        assert!(controls
            .insert(name, fs::read(entry.path()).unwrap())
            .is_none());
    }
    assert_eq!(
        controls.len(),
        2,
        "required content authority controls differ"
    );
    controls
}

fn managed(
    temp: &tempfile::TempDir,
    owner: u128,
    reader: &SnapshotReader,
) -> (Arc<DurableStore>, ContentControls) {
    let store = Arc::new(
        DurableStore::open_for_workspace_with_cache_limits(
            temp.path(),
            &uuid::Uuid::from_u128(owner).to_string(),
            reader,
            CacheLimits {
                max_bytes: 64 * 1024 * 1024,
                proof_headroom_bytes: 8 * 1024 * 1024,
                max_entries: 8192,
                max_owners: 32,
                max_inventory_bytes: 4 * 1024 * 1024,
                max_metadata_bytes: 4 * 1024 * 1024,
                max_root_nodes: 8192,
                max_record_bytes: 1024 * 1024,
                max_scan_millis: 5000,
                max_delete_entries: 128,
                max_delete_bytes: 8 * 1024 * 1024,
            },
        )
        .unwrap(),
    );
    let controls = content_controls(&store);
    (store, controls)
}

fn scope(store: &DurableStore) -> PathBuf {
    store.content_dir().parent().unwrap().to_path_buf()
}

fn page_path(store: &DurableStore, bytes: &[u8]) -> PathBuf {
    scope(store).join("pages").join(hex::encode(page_id(bytes)))
}

fn metadata_only(store: &DurableStore, fixture: &Fixture, controls: &ContentControls) {
    assert!(!store.root().join("DURABLE_COMPLETE").exists());
    assert!(!store.cache_retention_known().unwrap());
    assert_eq!(fixture.object_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.raw_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.map_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.leaf_calls.load(Ordering::SeqCst), 0);
    assert_eq!(fixture.chunk_calls.load(Ordering::SeqCst), 0);
    assert_eq!(content_controls(store), *controls);
}

async fn nested_file(view: &Mst2Fuse) -> u64 {
    let directory = view
        .lookup(Request::default(), 1, OsStr::new("stable"))
        .await
        .unwrap()
        .attr
        .ino;
    view.lookup(Request::default(), directory, OsStr::new("needed"))
        .await
        .unwrap()
        .attr
        .ino
}

async fn lazy_object_mount(
    temp: &tempfile::TempDir,
    owner: u128,
    reader: SnapshotReader,
) -> (Mst2Fuse, u64, Arc<DurableStore>) {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let (store, _) = managed(temp, owner, &reader);
    let view = Mst2Fuse::from_reader_lazy(reader, Some(store.clone()))
        .await
        .unwrap();
    let inode = nested_file(&view).await;
    (view, inode, store)
}

async fn read_needed(mount: &(Mst2Fuse, u64, Arc<DurableStore>)) -> Vec<u8> {
    mount
        .0
        .read(Request::default(), mount.1, mount.1, 0, 4096)
        .await
        .unwrap()
        .data
        .to_vec()
}

#[tokio::test]
async fn shared_objects_collapse_concurrent_and_sequential_reads_but_expire_with_mounts() {
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let mut mounts = vec![];
    let mut readers = vec![];
    for n in 0..5 {
        let reader = server.reader().await;
        mounts.push(lazy_object_mount(&temp, 860 + n, reader.clone()).await);
        readers.push(reader);
    }
    let before: Vec<_> = readers
        .iter()
        .map(|r| r.content_usage().output_bytes)
        .collect();
    let expected = &server.fixture.bodies["/stable/needed"];
    let bytes = futures::future::join_all(mounts[..4].iter().map(read_needed)).await;
    assert!(bytes.iter().all(|x| x == expected));
    assert_eq!(read_needed(&mounts[4]).await, *expected);
    assert_eq!(server.fixture.object_calls.load(Ordering::SeqCst), 1);
    for (i, mount) in mounts.iter().enumerate() {
        assert!(readers[i].content_usage().output_bytes > before[i]);
        content_controls(&mount.2);
    }
    drop(mounts);
    for reader in readers {
        assert_eq!(reader.content_usage().output_bytes, 0);
    }
    let next = lazy_object_mount(&temp, 866, server.reader().await).await;
    let _peer = lazy_object_mount(&temp, 867, server.reader().await).await;
    assert_eq!(read_needed(&next).await, *expected);
    assert_eq!(server.fixture.object_calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn shared_objects_cancelled_owner_leaves_no_partial_result_or_blocked_shard() {
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let a = lazy_object_mount(&temp, 890, server.reader().await).await;
    let b = lazy_object_mount(&temp, 891, server.reader().await).await;
    let c = lazy_object_mount(&temp, 892, server.reader().await).await;
    server.fixture.hold_objects.store(true, Ordering::SeqCst);
    let task = tokio::spawn(async move { read_needed(&a).await });
    tokio::time::timeout(
        Duration::from_secs(5),
        server.fixture.objects_started.notified(),
    )
    .await
    .unwrap();
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    server.fixture.hold_objects.store(false, Ordering::SeqCst);
    server.fixture.objects_release.notify_waiters();
    let expected = &server.fixture.bodies["/stable/needed"];
    assert_eq!(read_needed(&b).await, *expected);
    assert_eq!(read_needed(&c).await, *expected);
    assert_eq!(server.fixture.object_calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn shared_objects_retry_wire_failures_and_do_not_hide_corrupt_local_cas() {
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let a = lazy_object_mount(&temp, 870, server.reader().await).await;
    let b = lazy_object_mount(&temp, 871, server.reader().await).await;
    server.fixture.fail_objects.store(true, Ordering::SeqCst);
    assert!(a
        .0
        .read(Request::default(), a.1, a.1, 0, 4096)
        .await
        .is_err());
    server.fixture.fail_objects.store(false, Ordering::SeqCst);
    let expected = &server.fixture.bodies["/stable/needed"];
    assert_eq!(read_needed(&b).await, *expected);
    let local = a.2.content_dir().join(hex::encode(hash(expected)));
    fs::write(&local, vec![0; expected.len()]).unwrap();
    assert!(a
        .0
        .read(Request::default(), a.1, a.1, 0, 4096)
        .await
        .is_err());
    assert_eq!(server.fixture.object_calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn shared_objects_partition_scope_roots_and_snapshot_ids_even_for_equal_bytes() {
    let server = VersionServer::new(vec![fixture(0), fixture(1)]).await;
    let first = tempfile::tempdir().unwrap();
    let second = tempfile::tempdir().unwrap();
    let mut keep = vec![];
    for (n, (temp, version)) in [(&first, 0), (&second, 0), (&first, 1)]
        .into_iter()
        .enumerate()
    {
        let owner = 880 + 2 * n as u128;
        let a = lazy_object_mount(temp, owner, server.reader(version).await).await;
        let b = lazy_object_mount(temp, owner + 1, server.reader(version).await).await;
        let f = &server.fixture.versions[version];
        assert_eq!(read_needed(&a).await, f.bodies["/stable/needed"]);
        assert_eq!(read_needed(&b).await, f.bodies["/stable/needed"]);
        keep.push((a, b));
    }
    assert_eq!(
        server.fixture.versions[0]
            .object_calls
            .load(Ordering::SeqCst),
        2
    );
    assert_eq!(
        server.fixture.versions[1]
            .object_calls
            .load(Ordering::SeqCst),
        1
    );
}

#[tokio::test]
async fn deferred_siblings_share_subdirectory_bytes_without_persisting_private_proofs() {
    let _guard = LEARNING_FIXTURES.acquire().await.unwrap();
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let mut views = Vec::new();
    for n in 0..3 {
        let reader = server.reader().await;
        let (store, controls) = managed(&temp, 9330 + n, &reader);
        let view = Mst2Fuse::from_reader_lazy(reader, Some(store.clone()))
            .await
            .unwrap()
            .with_async_hints(true);
        views.push((view, store, controls));
    }
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 1);
    let stable = &server.fixture.pages["/stable"];
    let mut facts = Vec::new();
    for (view, store, controls) in &views {
        let inode = nested_file(view).await;
        assert!(inode > 1);
        facts.push(view.test_lazy_file(inode));
        assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 2);
        assert!(!page_path(store, stable).exists());
        assert!(page_path(store, &server.fixture.pages["/"]).exists());
        metadata_only(store, &server.fixture, controls);
    }
    for (file, proof) in &facts[1..] {
        assert!(Arc::ptr_eq(&facts[0].0, file));
        assert!(!Arc::ptr_eq(&facts[0].1, proof));
        assert!(Arc::ptr_eq(file, &proof.shared_file()));
    }
    // A separate scope directory must fetch its own bytes, even with the
    // exact same server and verified digest. Single mounts continue learning.
    let other = tempfile::tempdir().unwrap();
    let reader = server.reader().await;
    let (store, _) = managed(&other, 9334, &reader);
    let next = Mst2Fuse::from_reader_lazy(reader, Some(store.clone()))
        .await
        .unwrap();
    let foreign = next.test_lazy_file(nested_file(&next).await);
    assert_eq!(facts[0].0, foreign.0);
    assert!(!Arc::ptr_eq(&facts[0].0, &foreign.0));
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 4);
    assert_eq!(fs::read(page_path(&store, stable)).unwrap(), *stable);
    drop(facts);
    drop(views);
    let reader = server.reader().await;
    let (store, _) = managed(&temp, 9335, &reader);
    let next = Mst2Fuse::from_reader_lazy(reader, Some(store.clone()))
        .await
        .unwrap();
    assert!(nested_file(&next).await > 1);
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 5);
    assert_eq!(fs::read(page_path(&store, stable)).unwrap(), *stable);
}

#[tokio::test]
async fn concurrent_workspaces_share_only_verified_directory_hints() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let mut inputs = Vec::new();
    for n in 0..8 {
        let reader = server.reader().await;
        let (owner, controls) = managed(&temp, 850 + n, &reader);
        inputs.push((reader, owner, controls));
    }
    let mounts =
        futures::future::join_all(inputs.iter().map(|(reader, store, _)| {
            Mst2Fuse::from_reader_lazy(reader.clone(), Some(store.clone()))
        }))
        .await;
    let mounts: Vec<_> = mounts.into_iter().map(|mount| mount.unwrap()).collect();
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 1);
    let inodes = futures::future::join_all(mounts.iter().map(nested_file)).await;
    assert!(inodes.into_iter().all(|inode| inode > 1));
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 2);
    for (_, store, controls) in &inputs {
        metadata_only(store, &server.fixture, controls);
        assert!(!page_path(store, &server.fixture.pages["/stable"]).exists());
    }
    // The in-flight entry expires even if its original mounts stay live.
    tokio::time::timeout(Duration::from_secs(5), async {
        while inputs
            .iter()
            .any(|(reader, _, _)| reader.content_usage().construction_bytes != 0)
        {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    let reader = server.reader().await;
    let (store, _) = managed(&temp, 858, &reader);
    let next = Mst2Fuse::from_reader_lazy(reader, Some(store.clone()))
        .await
        .unwrap();
    assert!(nested_file(&next).await > 1);
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 3);
    assert_eq!(
        fs::read(page_path(&store, &server.fixture.pages["/stable"])).unwrap(),
        server.fixture.pages["/stable"]
    );
}

#[tokio::test]
async fn background_subdirectory_hints_outlive_lookup_and_reuse_or_retry_after_publication() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    for fail in [false, true] {
        let server = Server::new(fixture(0)).await;
        let temp = tempfile::tempdir().unwrap();
        let reader = server.reader().await;
        let (first, controls) = managed(&temp, 870, &reader);
        let view = Mst2Fuse::from_reader_lazy_deferred(
            reader.clone(),
            Some(first.clone()),
            Default::default(),
        )
        .await
        .unwrap()
        .with_async_hints(true);
        let bytes = &server.fixture.pages["/stable"];
        let path = page_path(&first, bytes);
        let mut hook = page_write_hooks::install(&path, fail);
        // Hold the actual IO job between fsync and rename. The lookup must
        // still complete and dropping its mount must not release IO credits.
        let limit = Duration::from_secs(10);
        assert!(
            tokio::time::timeout(limit, nested_file(&view))
                .await
                .unwrap()
                > 1
        );
        tokio::time::timeout(limit, hook.entered()).await.unwrap();
        drop(view);
        assert!(!path.exists());
        assert!(reader.content_usage().construction_bytes > 0);
        assert!(page_path(&first, &server.fixture.pages["/"]).is_file());
        metadata_only(&first, &server.fixture, &controls);
        let pending_store = Arc::downgrade(&first);
        drop(first);
        assert!(pending_store.upgrade().is_some());
        let right = server.reader().await;
        let (second, _) = managed(&temp, 871, &right);
        let peer = Mst2Fuse::from_reader_lazy(right, Some(second))
            .await
            .unwrap();
        let mut waiter = std::pin::pin!(nested_file(&peer));
        assert!(futures::poll!(&mut waiter).is_pending());
        assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 2);
        hook.release();
        assert!(tokio::time::timeout(limit, waiter).await.unwrap() > 1);
        assert_eq!(
            server.fixture.metadata_calls.load(Ordering::SeqCst),
            if fail { 3 } else { 2 }
        );
        assert_eq!(fs::read(path).unwrap(), *bytes);
        assert_eq!(reader.content_usage().construction_bytes, 0);
    }
}

#[tokio::test]
async fn waiter_refetches_after_failed_shared_hint_write() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let server = Server::new(fixture(0)).await;
    let temp = tempfile::tempdir().unwrap();
    let left = server.reader().await;
    let right = server.reader().await;
    let (first, _) = managed(&temp, 860, &left);
    let (second, _) = managed(&temp, 861, &right);
    let bytes = &server.fixture.pages["/"];
    let path = page_path(&first, bytes);
    let mut hook = page_write_hooks::install(&path, true);
    let owner = tokio::spawn(async move { Mst2Fuse::from_reader_lazy(left, Some(first)).await });
    tokio::time::timeout(Duration::from_secs(10), hook.entered())
        .await
        .unwrap();
    let mut waiter = std::pin::pin!(Mst2Fuse::from_reader_lazy(right, Some(second)));
    assert!(futures::poll!(&mut waiter).is_pending());
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 1);
    hook.release();
    owner.await.unwrap().unwrap();
    waiter.await.unwrap();
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 2);
    assert_eq!(fs::read(path).unwrap(), *bytes);
}

#[tokio::test]
async fn cold_lazy_learning_reuses_unchanged_subtree_across_real_http_commit_update() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let server = VersionServer::new(vec![fixture(0), fixture(1)]).await;
    let temp = tempfile::tempdir().unwrap();
    let old_reader = server.reader(0).await;
    let (old, old_controls) = managed(&temp, 741, &old_reader);
    let old_view = Mst2Fuse::from_reader_lazy(old_reader.clone(), Some(old.clone()))
        .await
        .unwrap();
    let old_fixture = &server.fixture.versions[0];
    assert_eq!(old_fixture.metadata_calls.load(Ordering::SeqCst), 1);
    assert_eq!(old_fixture.metadata_pages.load(Ordering::SeqCst), 1);
    let old_file = nested_file(&old_view).await;
    assert!(old_file > 1);
    assert_eq!(old_fixture.metadata_calls.load(Ordering::SeqCst), 2);
    assert_eq!(old_fixture.metadata_pages.load(Ordering::SeqCst), 2);
    let cache = ScopeCache::open(scope(&old)).unwrap();
    for bytes in old_fixture.pages.values() {
        assert_eq!(
            cache
                .read_page_verified_bounded(&id(&page_id(bytes)))
                .unwrap(),
            Some(bytes.clone())
        );
    }
    metadata_only(&old, old_fixture, &old_controls);
    drop(old_view);
    drop(old_reader);

    let reader = server.reader(1).await;
    let (live, live_controls) = managed(&temp, 742, &reader);
    assert_ne!(live.root(), old.root());
    assert_eq!(live.content_dir(), old.content_dir());
    assert_ne!(reader.snapshot_id(), old_fixture.sid());
    let view = Mst2Fuse::from_reader_lazy(reader, Some(live.clone()))
        .await
        .unwrap();
    let current = &server.fixture.versions[1];
    assert_eq!(current.metadata_calls.load(Ordering::SeqCst), 1);
    assert_eq!(current.metadata_pages.load(Ordering::SeqCst), 1);
    let wire = current.metadata_wire_bytes.load(Ordering::SeqCst);
    assert!(wire > 0);
    assert!(nested_file(&view).await > 1);
    assert_eq!(current.metadata_calls.load(Ordering::SeqCst), 1);
    assert_eq!(current.metadata_pages.load(Ordering::SeqCst), 1);
    assert_eq!(current.metadata_wire_bytes.load(Ordering::SeqCst), wire);
    assert_eq!(
        fs::read(page_path(&live, &current.pages["/stable"])).unwrap(),
        current.pages["/stable"]
    );
    metadata_only(&live, current, &live_controls);
    metadata_only(&old, old_fixture, &old_controls);
}

#[tokio::test]
async fn noncanonical_directory_proof_learns_no_wire_page_and_preserves_safe_hints() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let mut fixture = fixture(0);
    let children: Vec<_> = (*b"ab")
        .into_iter()
        .map(|name| {
            Page::build(&[Entry::file(EntryKind::Regular, &[name], 1, hash(b"x"))]).unwrap()
        })
        .collect();
    // Hash-valid and structurally decodable, but two entries must use a
    // canonical leaf. Local child hints avoid broadening the HTTP fixture.
    let root = Page::Branch {
        prefix: Vec::new(),
        terminal: None,
        children: children
            .iter()
            .zip(*b"ab")
            .map(|(bytes, label)| BranchChild {
                label,
                subtree_entries: 1,
                child_page_id: page_id(bytes),
            })
            .collect(),
    }
    .encode()
    .unwrap();
    fixture.descriptor.metadata_root = page_id(&root);
    fixture.pages = BTreeMap::from([("/".into(), root.clone())]);
    let server = Server::new(fixture).await;
    let reader = server.reader().await;
    let temp = tempfile::tempdir().unwrap();
    let (store, controls) = managed(&temp, 743, &reader);
    let cache = ScopeCache::open(scope(&store)).unwrap();
    for bytes in &children {
        cache.put_page(&id(&page_id(bytes)), bytes).unwrap();
    }
    let result = Mst2Fuse::from_reader_lazy(reader, Some(store.clone())).await;
    assert_eq!(
        result.err().unwrap().code,
        SnapshotErrorCode::IntegrityError
    );
    assert!(!page_path(&store, &root).exists());
    for bytes in children {
        assert_eq!(fs::read(page_path(&store, &bytes)).unwrap(), bytes);
    }
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 1);
    assert_eq!(server.fixture.metadata_pages.load(Ordering::SeqCst), 1);
    metadata_only(&store, &server.fixture, &controls);
}

#[tokio::test]
async fn cancelled_lazy_waiter_keeps_actual_page_store_fence_and_admission_until_exit() {
    // Fill the real process quota in a separate test process, so this test
    // cannot take headroom from unrelated parallel content regressions.
    let output = tokio::time::timeout(
        Duration::from_secs(90),
        tokio::process::Command::new(std::env::current_exe().unwrap())
            .arg("--exact")
            .arg("workspace::hydrate::tests::lazy_metadata_learning::cancelled_lazy_page_learning_process_credit_worker")
            .arg("--test-threads=1")
            .arg("--nocapture")
            .env("SCORPIOFS_LAZY_PAGE_LEARNING_PRESSURE_WORKER", "1")
            .kill_on_drop(true)
            .output(),
    )
    .await
    .expect("isolated lazy page learning pressure test exceeded its deadline")
    .expect("failed to launch the lazy page learning pressure worker");
    assert!(
        output.status.success(),
        "lazy page learning worker failed: {}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout)
        .contains("LAZY_PAGE_LEARNING_ACTUAL_CREDIT_LIFETIME_OK"));
}

#[tokio::test]
async fn cancelled_lazy_page_learning_process_credit_worker() {
    if std::env::var("SCORPIOFS_LAZY_PAGE_LEARNING_PRESSURE_WORKER").as_deref() != Ok("1") {
        return;
    }
    let first_fill = ContentBudget::new(ContentBudgetLimits::default())
        .reserve_test_capacity(0, 32 * 1024 * 1024)
        .unwrap();
    let second_fill = ContentBudget::new(ContentBudgetLimits::default())
        .reserve_test_capacity(0, 32 * 1024 * 1024 - 1024)
        .unwrap();
    let server = Server::new(fixture(0)).await;
    let reader = server
        .reader()
        .await
        .with_content_limits(ContentBudgetLimits::new(128 * 1024 * 1024, 1024).unwrap());
    let observed = reader.clone();
    let temp = tempfile::tempdir().unwrap();
    let (store, _controls) = managed(&temp, 744, &reader);
    let directory = scope(&store);
    let root_path = page_path(&store, &server.fixture.pages["/"]);
    let owner_path = store.root().to_path_buf();
    let use_before = fs::read(owner_path.join("CACHE_USE.json")).unwrap();
    let weak = Arc::downgrade(&store);
    let mut barrier = page_write_hooks::install(&root_path, false);
    let task = tokio::spawn(async move { Mst2Fuse::from_reader_lazy(reader, Some(store)).await });
    tokio::time::timeout(Duration::from_secs(10), barrier.entered())
        .await
        .unwrap();
    assert!(!root_path.exists());
    assert_eq!(
        fs::read_dir(directory.join("cache-writers"))
            .unwrap()
            .count(),
        1
    );
    assert_eq!(fs::read_dir(directory.join("pages")).unwrap().count(), 1);
    assert_eq!(observed.content_usage().construction_bytes, 1024);
    assert_eq!(
        FetchCoordinator::process_content_usage().construction_bytes,
        PROCESS_CONSTRUCTION_BYTES
    );
    task.abort();
    assert!(task.await.err().unwrap().is_cancelled());
    assert!(
        weak.upgrade().is_some(),
        "actual writer still owns the store"
    );
    assert_eq!(observed.content_usage().construction_bytes, 1024);
    assert_eq!(
        FetchCoordinator::process_content_usage().construction_bytes,
        PROCESS_CONSTRUCTION_BYTES
    );
    assert_eq!(
        cache::collect(directory.clone()).await.unwrap_err().code,
        SnapshotErrorCode::SnapshotNotReady
    );
    assert_eq!(
        fs::read(owner_path.join("CACHE_USE.json")).unwrap(),
        use_before
    );
    assert!(!owner_path.join("DURABLE_COMPLETE").exists());
    assert!(!root_path.exists());
    assert_eq!(
        fs::read_dir(directory.join("cache-writers"))
            .unwrap()
            .count(),
        1
    );

    // A distinct reader has local headroom. The process credit retained by
    // the canceled actual writer prevents a second uncharged job or temp.
    let next_reader = server.reader().await;
    let next_observed = next_reader.clone();
    let (next, next_controls) = managed(&temp, 747, &next_reader);
    let next_view = Mst2Fuse::from_reader_lazy(next_reader, Some(next.clone()))
        .await
        .unwrap();
    assert!(next_view
        .lookup(Request::default(), 1, OsStr::new("changed"))
        .await
        .is_ok());
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 2);
    assert_eq!(server.fixture.metadata_pages.load(Ordering::SeqCst), 2);
    assert_eq!(next_observed.content_usage().construction_bytes, 0);
    assert_eq!(
        fs::read_dir(directory.join("cache-writers"))
            .unwrap()
            .count(),
        1
    );
    assert_eq!(fs::read_dir(directory.join("pages")).unwrap().count(), 1);
    assert!(!root_path.exists());
    metadata_only(&next, &server.fixture, &next_controls);

    barrier.release();
    tokio::time::timeout(Duration::from_secs(10), async {
        while weak.upgrade().is_some() {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(fs::read(&root_path).unwrap(), server.fixture.pages["/"]);
    assert_eq!(observed.content_usage().construction_bytes, 0);
    assert_eq!(
        FetchCoordinator::process_content_usage().construction_bytes,
        PROCESS_CONSTRUCTION_BYTES - 1024
    );
    assert_eq!(
        fs::read_dir(directory.join("cache-writers"))
            .unwrap()
            .count(),
        0
    );
    assert_eq!(fs::read_dir(directory.join("pages")).unwrap().count(), 1);
    assert_eq!(
        fs::read(owner_path.join("CACHE_USE.json")).unwrap(),
        use_before
    );
    assert!(!owner_path.join("DURABLE_COMPLETE").exists());
    // The returned credit admits real learning for the next lazy directory.
    assert!(nested_file(&next_view).await > 1);
    assert_eq!(server.fixture.metadata_calls.load(Ordering::SeqCst), 3);
    assert_eq!(server.fixture.metadata_pages.load(Ordering::SeqCst), 3);
    assert_eq!(
        fs::read(page_path(&next, &server.fixture.pages["/stable"])).unwrap(),
        server.fixture.pages["/stable"]
    );
    assert_eq!(next_observed.content_usage().construction_bytes, 0);
    assert_eq!(
        FetchCoordinator::process_content_usage().construction_bytes,
        PROCESS_CONSTRUCTION_BYTES - 1024
    );
    metadata_only(&next, &server.fixture, &next_controls);
    drop(first_fill);
    drop(second_fill);
    assert_eq!(
        FetchCoordinator::process_content_usage().construction_bytes,
        0
    );
    println!("LAZY_PAGE_LEARNING_ACTUAL_CREDIT_LIFETIME_OK");
}

#[tokio::test]
async fn failed_learning_preserves_old_safe_pages_and_proved_view_then_retry_learns() {
    let _fixture = LEARNING_FIXTURES.acquire().await.unwrap();
    let server = VersionServer::new(vec![fixture(0), fixture(1)]).await;
    let temp = tempfile::tempdir().unwrap();
    let reader = server.reader(0).await;
    let (old, _old_controls) = managed(&temp, 745, &reader);
    let old_view = Mst2Fuse::from_reader_lazy(reader, Some(old.clone()))
        .await
        .unwrap();
    assert!(nested_file(&old_view).await > 1);
    drop(old_view);
    let previous = &server.fixture.versions[0];
    let old_pages: Vec<_> = previous
        .pages
        .values()
        .map(|bytes| (page_path(&old, bytes), bytes.clone()))
        .collect();
    let reader = server.reader(1).await;
    let (live, live_controls) = managed(&temp, 746, &reader);
    let current = &server.fixture.versions[1];
    let new_root = page_path(&live, &current.pages["/"]);
    let use_before = fs::read(live.root().join("CACHE_USE.json")).unwrap();
    let mut barrier = page_write_hooks::install(&new_root, true);
    let target = live.clone();
    let source = reader.clone();
    let task = tokio::spawn(async move { Mst2Fuse::from_reader_lazy(source, Some(target)).await });
    tokio::time::timeout(Duration::from_secs(10), barrier.entered())
        .await
        .unwrap();
    // The actual first job consumed its registration. Dropping that old
    // barrier must leave a newly registered retry hook at the same path.
    let mut retry_barrier = page_write_hooks::install(&new_root, false);
    barrier.release();
    let view = task.await.unwrap().unwrap();
    assert!(nested_file(&view).await > 1);
    assert!(!new_root.exists());
    assert_eq!(current.metadata_calls.load(Ordering::SeqCst), 1);
    assert_eq!(current.metadata_pages.load(Ordering::SeqCst), 1);
    let wire = current.metadata_wire_bytes.load(Ordering::SeqCst);
    for (path, bytes) in &old_pages {
        assert_eq!(fs::read(path).unwrap(), *bytes);
    }
    assert_eq!(
        fs::read_dir(scope(&live).join("cache-writers"))
            .unwrap()
            .count(),
        0
    );
    assert_eq!(
        fs::read_dir(scope(&live).join("pages")).unwrap().count(),
        old_pages.len()
    );
    assert_eq!(
        fs::read(live.root().join("CACHE_USE.json")).unwrap(),
        use_before
    );
    metadata_only(&live, current, &live_controls);
    drop(view);
    let target = live.clone();
    let retry_task =
        tokio::spawn(async move { Mst2Fuse::from_reader_lazy(reader, Some(target)).await });
    tokio::time::timeout(Duration::from_secs(10), retry_barrier.entered())
        .await
        .unwrap();
    assert!(!new_root.exists());
    for (path, bytes) in &old_pages {
        assert_eq!(fs::read(path).unwrap(), *bytes);
    }
    retry_barrier.release();
    let retry = retry_task.await.unwrap().unwrap();
    assert!(nested_file(&retry).await > 1);
    assert_eq!(current.metadata_calls.load(Ordering::SeqCst), 2);
    assert_eq!(current.metadata_pages.load(Ordering::SeqCst), 2);
    assert!(current.metadata_wire_bytes.load(Ordering::SeqCst) > wire);
    assert_eq!(fs::read(new_root).unwrap(), current.pages["/"]);
    for (path, bytes) in old_pages {
        assert_eq!(fs::read(path).unwrap(), bytes);
    }
    metadata_only(&live, current, &live_controls);
}
