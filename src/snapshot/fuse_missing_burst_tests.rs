//! Real overlay reads where the local CAS, not just the owner LRU, is empty.
use super::*;

async fn missing_burst(reads: usize, large: bool, all_held: &tokio::sync::Barrier) -> usize {
    use crate::{snapshot::ContentBudgetLimits, util::fenced_fs::FencedFilesystem};

    const WAVE: usize = 96;
    let mut fixture = burst_fixture();
    if large {
        for body in fixture.bodies.values_mut() {
            body.resize(246 * 1024, body[0]);
        }
        let entries: Vec<_> = fixture
            .bodies
            .iter()
            .map(|(name, bytes)| {
                Entry::file(
                    EntryKind::Regular,
                    name.as_bytes(),
                    bytes.len() as u64,
                    hash(bytes),
                )
            })
            .collect();
        fixture.page = Page::build(&entries).unwrap();
        fixture.descriptor.metadata_root = page_id(&fixture.page);
    }
    let mut server = Server::start(fixture, 128 * 1024 * 1024).await;
    server.reader = server
        .reader
        .clone()
        .with_content_limits(ContentBudgetLimits::default());
    let (_root, _store, lower) = server.stored_view().await;
    let profile = ReadProfile::new();
    let (lower, overlay, _temp, upper) =
        stack_overlay(Arc::new(lower.with_read_profile(Some(profile.clone())))).await;
    let fs = FencedFilesystem::with_read_profile(overlay, Some(profile.clone()));
    let req = request();
    let mut handles = Vec::new();
    for name in server.fixture.bodies.keys() {
        let inode = fs
            .lookup(req, ROOT_INODE, OsStr::new(name))
            .await
            .unwrap()
            .attr
            .ino;
        let file = fs.open(req, inode, libc::O_RDONLY as u32).await.unwrap();
        handles.push((inode, file.fh));
    }
    // Drive successive CAS waves while keeping all earlier HTTP requests
    // pending. Do not exceed the *local* worker queue just to test the wire.
    let launch = tokio::sync::Semaphore::new(0);
    server.fixture.mode.store(4, Ordering::SeqCst);
    let responses = futures::future::join_all((0..reads).map(|i| {
        let (inode, fh) = handles[i % WAVE];
        let fs = &fs;
        let launch = &launch;
        async move {
            launch.acquire().await.unwrap().forget();
            fs.read(req, inode, fh, 17, 8192).await
        }
    }));
    let feed = async {
        let mut sent = 0;
        while sent < reads {
            let add = (reads - sent).min(WAVE);
            launch.add_permits(add);
            sent += add;
            loop {
                let p = profile.snapshot();
                if p.metric(Metric::WorkerBackingMiss)
                    + p.metric(Metric::WorkerError)
                    + p.metric(Metric::WorkerRejected)
                    >= sent as u64
                {
                    break;
                }
                tokio::task::yield_now().await;
            }
        }
        // The outer timeout also bounds waiting for the first network read.
        while server.fixture.requests.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
        let queued = server.fixture.requests.load(Ordering::SeqCst);
        // No scope can finish early and release its process credits before
        // all scopes have an outstanding wire burst.
        all_held.wait().await;
        server.fixture.release.add_permits(reads);
        queued
    };
    let (replies, pending) = tokio::time::timeout(
        Duration::from_secs(15),
        futures::future::join(responses, feed),
    )
    .await
    .unwrap();
    let snapshot = profile.snapshot();
    let errors = snapshot.metric(Metric::WorkerError);
    let rejected = snapshot.metric(Metric::WorkerRejected);
    let misses = snapshot.metric(Metric::WorkerBackingMiss);
    let correct = replies
        .iter()
        .enumerate()
        .filter(|(i, result)| {
            let expected = &server.fixture.bodies[&format!("input{:03}", i % WAVE)];
            result
                .as_ref()
                .is_ok_and(|r| r.data.as_ref() == &expected[17..expected.len().min(8209)])
        })
        .count();
    let wire = server.fixture.requests.load(Ordering::SeqCst);
    drop(replies);
    for (inode, fh) in handles {
        fs.release(req, inode, fh, 0, 0, false).await.unwrap();
    }
    assert_eq!(std::fs::read_dir(upper).unwrap().count(), 0);
    let gone = Arc::downgrade(&lower);
    drop((fs, lower));
    tokio::time::timeout(Duration::from_secs(5), async {
        // On a multi-thread runtime the final Arc can reach zero before
        // its destructor finishes dropping the cache and its charged owners.
        while gone.strong_count() != 0
            || server.reader.content_usage().construction_bytes != 0
            || server.reader.content_usage().output_bytes != 0
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(server.reader.content_usage().output_bytes, 0);
    assert_eq!(errors, 0);
    assert_eq!(rejected, 0);
    assert_eq!(correct, reads);
    assert_eq!(wire, reads);
    assert_eq!(misses, reads as u64);
    assert!(pending > 0 && pending < reads);
    assert_eq!(snapshot.workers_active, 0);
    pending
}

#[tokio::test]
async fn overlay_missing_cas_burst() {
    let _serial = TEST_LOCK.lock().await;
    let held = tokio::sync::Barrier::new(1);
    assert!(missing_burst(525, false, &held).await <= 102);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "three simultaneous readers with 96 near-limit objects each"]
async fn overlay_missing_cas_large_across_scopes() {
    let _serial = TEST_LOCK.lock().await;
    let held = Arc::new(tokio::sync::Barrier::new(3));
    // Each scope has its own HTTP and decode work. Running all three
    // futures on the test driver's single thread serializes even the
    // fixture encoders, unlike independent FUSE dispatchers.
    let launch = || {
        let held = held.clone();
        tokio::spawn(async move { missing_burst(96, true, &held).await })
    };
    let (a, b, c) = tokio::join!(launch(), launch(), launch());
    let (a, b, c) = (a.unwrap(), b.unwrap(), c.unwrap());
    assert!(a <= 14 && b <= 14 && c <= 14);
    assert!(a + b + c <= 29);
}
