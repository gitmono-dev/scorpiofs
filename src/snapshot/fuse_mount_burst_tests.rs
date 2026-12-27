//! Opt-in kernel coverage for the same v3 read path as the overlay tests.

use std::path::PathBuf;

use super::*;

// Exercise the real v3 service, the FUSE helper and kernel read requests.
// Keep optional because generic CI and containers may lack /dev/fuse.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires non-root Linux with /dev/fuse and user_allow_other"]
async fn overlay_native_v3_cold_reads_and_private_copy_up() {
    use crate::workspace::{
        CreateWorkspace, DestroyWorkspace, MountState, UpperPolicy, WorkspaceConfig,
        WorkspaceDelivery, WorkspaceService, WorkspaceTarget,
    };

    assert_ne!(unsafe { libc::geteuid() }, 0);
    let _serial = TEST_LOCK.lock().await;
    async fn canonical_resolve(
        state: HttpState<Arc<Fixture>>,
        Json(request): Json<Value>,
    ) -> Json<Value> {
        let Json(mut reply) = resolve(state).await;
        reply["writer_epoch"] = json!("1");
        reply["resolved_at"] = json!("2026-01-01T00:00:00Z");
        reply["delivery"] = request["delivery"].clone();
        Json(reply)
    }
    let fixture = Arc::new(Fixture::new(false, true).with_many_small_files());
    let app = Router::new()
        .route(
            "/api/v2/snapshots/capabilities",
            get(|| async {
                Json(
                    serde_json::from_str::<Value>(include_str!(
                        "../../tests/fixtures/mst2_capabilities_0_2_1.json"
                    ))
                    .unwrap(),
                )
            }),
        )
        .route("/api/v2/snapshots/resolve", post(canonical_resolve))
        .route("/api/v2/snapshots/{sid}/metadata/pages", post(metadata))
        .route("/api/v2/snapshots/{sid}/objects", post(objects))
        .with_state(fixture);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client =
        crate::snapshot::Mst2Client::new(format!("http://{}", listener.local_addr().unwrap()));
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let base = tempfile::tempdir().unwrap();
    let mut config = WorkspaceConfig::new(base.path().join("work"), base.path().join("cache"));
    config.read_profile = true;
    let service = WorkspaceService::new(client, config).unwrap();
    let request = CreateWorkspace {
        target: WorkspaceTarget::Latest,
        scope: "/project".into(),
        delivery: WorkspaceDelivery::Lazy,
        upper_policy: UpperPolicy::Private,
    };
    let first = service.create(request.clone()).await.unwrap();
    let second = service.create(request).await.unwrap();
    let mounted = |path: &str| {
        std::fs::read_to_string("/proc/self/mountinfo")
            .unwrap()
            .lines()
            .any(|line| line.split_whitespace().nth(4) == Some(path) && line.contains(" - fuse"))
    };
    let visible = mounted(&first.mountpoint) && mounted(&second.mountpoint);
    let root = PathBuf::from(&first.mountpoint);
    let peer = PathBuf::from(&second.mountpoint);
    let reads = tokio::task::spawn_blocking(move || {
        use std::io::{Read, Write};
        // Open before the burst. A failed open cannot strand the barrier.
        let files: Vec<_> = (0..64)
            .map(|i| std::fs::File::open(root.join(format!("file{i:03}"))).unwrap())
            .collect();
        let fire = std::sync::Barrier::new(files.len());
        let count = std::thread::scope(|scope| {
            let fire = &fire;
            let jobs: Vec<_> = files
                .into_iter()
                .enumerate()
                .map(|(index, mut file)| {
                    scope.spawn(move || {
                        let mut data = [0; 8192];
                        fire.wait();
                        file.read_exact(&mut data).is_ok() && data == [index as u8; 8192]
                    })
                })
                .collect();
            jobs.into_iter()
                .map(|job| job.join().unwrap())
                .filter(|ok| *ok)
                .count()
        });
        let path = root.join("file000");
        let mut file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        file.write_all(b"edit").unwrap();
        file.sync_all().unwrap();
        drop(file);
        let mut expected = [0; 8192];
        expected[..4].copy_from_slice(b"edit");
        assert_eq!(std::fs::read(path).unwrap(), expected);
        assert_eq!(std::fs::read(peer.join("file000")).unwrap(), [0; 8192]);
        count
    })
    .await;
    let stats = service.read_profile(&first.workspace_id).await;
    // Retire both native owners before inspecting results, including failed reads.
    let cleanup = service
        .destroy(
            &first.workspace_id,
            DestroyWorkspace {
                discard_dirty: true,
            },
        )
        .await;
    let cleanup_peer = service
        .destroy(&second.workspace_id, DestroyWorkspace::default())
        .await;
    service.shutdown_cleanup().await.unwrap();
    server.abort();
    cleanup.unwrap();
    cleanup_peer.unwrap();
    assert!(!mounted(&first.mountpoint) && !mounted(&second.mountpoint));
    assert!(visible);
    assert_eq!(first.mount_state, MountState::Mounted);
    assert_eq!(second.mount_state, MountState::Mounted);
    let done = stats.unwrap().profile;
    assert_eq!(reads.unwrap(), 64);
    assert!(done.metric(Metric::WorkerBackingMiss) >= 64);
    assert_eq!(done.metric(Metric::WorkerRejected), 0);
    assert_eq!(done.workers_active, 0);
}
