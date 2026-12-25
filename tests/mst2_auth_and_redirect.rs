//! Authentication fail-loud and cross-origin redirect refusal tests for `Mst2Client`.

use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc, Mutex,
};

use axum::{
    body::Body,
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::any,
    Json, Router,
};
use scorpiofs::snapshot::{Mst2Client, SnapshotErrorCode};
use serde_json::json;

struct CountingServer {
    base: String,
    requests: Arc<AtomicUsize>,
    seen_auth: Arc<Mutex<Vec<Option<String>>>>,
    seen_lease: Arc<Mutex<Vec<Option<String>>>>,
    task: tokio::task::JoinHandle<()>,
}

impl CountingServer {
    async fn start(handler: impl Fn() -> Response + Send + Sync + 'static) -> Self {
        let requests = Arc::new(AtomicUsize::new(0));
        let seen_auth = Arc::new(Mutex::new(Vec::new()));
        let seen_lease = Arc::new(Mutex::new(Vec::new()));
        let handler = Arc::new(handler);

        let app = Router::new().route(
            "/{*path}",
            any({
                let requests = Arc::clone(&requests);
                let seen_auth = Arc::clone(&seen_auth);
                let seen_lease = Arc::clone(&seen_lease);
                move |headers: HeaderMap| {
                    let requests = Arc::clone(&requests);
                    let seen_auth = Arc::clone(&seen_auth);
                    let seen_lease = Arc::clone(&seen_lease);
                    let handler = Arc::clone(&handler);
                    async move {
                        requests.fetch_add(1, Ordering::SeqCst);
                        seen_auth.lock().unwrap().push(
                            headers
                                .get(header::AUTHORIZATION)
                                .and_then(|v| v.to_str().ok())
                                .map(str::to_owned),
                        );
                        seen_lease.lock().unwrap().push(
                            headers
                                .get("x-mega-snapshot-lease")
                                .and_then(|v| v.to_str().ok())
                                .map(str::to_owned),
                        );
                        handler()
                    }
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let task = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        Self {
            base: format!("http://{addr}"),
            requests,
            seen_auth,
            seen_lease,
            task,
        }
    }
}

impl Drop for CountingServer {
    fn drop(&mut self) {
        self.task.abort();
    }
}

#[tokio::test]
async fn cross_origin_redirects_are_refused_without_leaking_credentials_or_lease() {
    let origin_b = CountingServer::start(|| StatusCode::OK.into_response()).await;
    for status in [
        StatusCode::MOVED_PERMANENTLY,
        StatusCode::FOUND,
        StatusCode::TEMPORARY_REDIRECT,
        StatusCode::PERMANENT_REDIRECT,
    ] {
        let target = format!("{}/api/v2/snapshots/capabilities", origin_b.base);
        let origin_a = CountingServer::start(move || {
            Response::builder()
                .status(status)
                .header(header::LOCATION, &target)
                .body(Body::empty())
                .unwrap()
        })
        .await;

        let client = Mst2Client::with_token(&origin_a.base, Some("secret-bearer-token".into()));
        client.bind_lease("lease-abc-123");

        let get_err = client
            .capabilities()
            .await
            .expect_err("redirect on GET must be refused");
        assert_eq!(get_err.http_status, status.as_u16());

        let post_err = client
            .lookup(
                "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                &["/README.md".to_string()],
            )
            .await
            .expect_err("redirect on POST must be refused");
        assert_eq!(post_err.http_status, status.as_u16());

        assert_eq!(origin_a.requests.load(Ordering::SeqCst), 2);
        assert_eq!(
            *origin_a.seen_auth.lock().unwrap(),
            vec![
                Some("Bearer secret-bearer-token".to_string()),
                Some("Bearer secret-bearer-token".to_string()),
            ]
        );
        assert_eq!(
            *origin_a.seen_lease.lock().unwrap(),
            vec![
                Some("lease-abc-123".to_string()),
                Some("lease-abc-123".to_string()),
            ]
        );
        assert_eq!(
            origin_b.requests.load(Ordering::SeqCst),
            0,
            "origin B must never receive redirected requests for {status}"
        );
        assert!(origin_b.seen_auth.lock().unwrap().is_empty());
        assert!(origin_b.seen_lease.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn require_auth_fails_loudly_before_sending_any_request() {
    let server = CountingServer::start(|| StatusCode::OK.into_response()).await;

    for token in [None, Some(String::new()), Some("   ".to_string())] {
        let client = Mst2Client::with_token(&server.base, token).with_require_auth(true);
        let err = client
            .capabilities()
            .await
            .expect_err("missing token must fail upfront");
        assert_eq!(err.code, SnapshotErrorCode::Unauthenticated);
        assert_eq!(err.http_status, 0);
        assert!(
            err.message.contains("mst2_auth_token")
                && err.message.contains("SCORPIO_MST2_AUTH_TOKEN"),
            "unexpected message: {}",
            err.message
        );
        assert_eq!(client.retry_count(), 0);
    }

    assert_eq!(
        server.requests.load(Ordering::SeqCst),
        0,
        "no HTTP request may be issued when require_auth is true and token is absent"
    );

    let authed =
        Mst2Client::with_token(&server.base, Some("valid-token".into())).with_require_auth(true);
    let _ = authed.capabilities().await;
    assert_eq!(server.requests.load(Ordering::SeqCst), 1);
    assert_eq!(
        *server.seen_auth.lock().unwrap(),
        vec![Some("Bearer valid-token".to_string())]
    );
}

#[tokio::test]
async fn unauthenticated_401_without_token_fails_on_first_attempt_with_actionable_error() {
    let canonical_retryable = CountingServer::start(|| {
        (
            StatusCode::UNAUTHORIZED,
            Json(json!({
                "error": {
                    "code": "UNAUTHENTICATED",
                    "message": "missing credential",
                    "request_id": "req-401-retryable",
                    "retryable": true
                }
            })),
        )
            .into_response()
    })
    .await;
    let plain_401 = CountingServer::start(|| {
        Response::builder()
            .status(StatusCode::UNAUTHORIZED)
            .body(Body::from("Unauthorized"))
            .unwrap()
    })
    .await;
    let truncated_401_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let truncated_401_addr = truncated_401_listener.local_addr().unwrap();
    let truncated_401_requests = Arc::new(AtomicUsize::new(0));
    let truncated_401_requests_task = Arc::clone(&truncated_401_requests);
    let truncated_401_task = tokio::spawn(async move {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        while let Ok((mut stream, _)) = truncated_401_listener.accept().await {
            truncated_401_requests_task.fetch_add(1, Ordering::SeqCst);
            let mut buf = [0u8; 4096];
            let mut used = 0;
            while used < buf.len() && !buf[..used].windows(4).any(|w| w == b"\r\n\r\n") {
                match stream.read(&mut buf[used..]).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => used += n,
                }
            }
            let _ = stream
                .write_all(
                    b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 1024\r\nConnection: close\r\n\r\ntrunc",
                )
                .await;
            let _ = stream.shutdown().await;
        }
    });

    let truncated_401_base = format!("http://{truncated_401_addr}");
    for (label, base, requests) in [
        (
            "canonical_retryable",
            canonical_retryable.base.as_str(),
            &canonical_retryable.requests,
        ),
        ("plain_401", plain_401.base.as_str(), &plain_401.requests),
        (
            "truncated_401",
            truncated_401_base.as_str(),
            &truncated_401_requests,
        ),
    ] {
        let client = Mst2Client::new(base);
        let err = client
            .capabilities()
            .await
            .expect_err("401 must fail immediately");
        assert_eq!(err.code, SnapshotErrorCode::Unauthenticated, "{label}");
        assert_eq!(err.http_status, 401, "{label}");
        assert!(
            err.message.contains("mst2_auth_token")
                && err.message.contains("SCORPIO_MST2_AUTH_TOKEN"),
            "{label}: unexpected message: {}",
            err.message
        );
        assert_eq!(
            requests.load(Ordering::SeqCst),
            1,
            "{label}: must not retry"
        );
        assert_eq!(client.retry_count(), 0, "{label}: must record 0 retries");
    }
    truncated_401_task.abort();
}

#[test]
fn cli_rejects_require_auth_without_token_with_config_exit_code() {
    let temp = tempfile::tempdir().unwrap();
    let config = temp.path().join("scorpio.toml");
    std::fs::write(
        &config,
        "mst2_base_url = \"http://127.0.0.1:19700\"\nmst2_require_auth = true\nmst2_auth_token = \"\"\n",
    )
    .unwrap();

    let output = std::process::Command::new(env!("CARGO_BIN_EXE_scorpio"))
        .env_clear()
        .envs(std::env::vars_os().filter(|(k, _)| !k.to_string_lossy().starts_with("SCORPIO_")))
        .args([
            "--config-path",
            config.to_str().unwrap(),
            "serve",
            "--http-addr",
            "127.0.0.1:0",
        ])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("mst2_auth_token") && stderr.contains("SCORPIO_MST2_AUTH_TOKEN"),
        "unexpected stderr: {stderr}"
    );

    let default_config = temp.path().join("default.toml");
    std::fs::write(
        &default_config,
        "mst2_base_url = \"http://127.0.0.1:19700\"\n",
    )
    .unwrap();
    let env_output = std::process::Command::new(env!("CARGO_BIN_EXE_scorpio"))
        .env_clear()
        .envs(std::env::vars_os().filter(|(k, _)| !k.to_string_lossy().starts_with("SCORPIO_")))
        .env("SCORPIO_MST2_REQUIRE_AUTH", "true")
        .args([
            "--config-path",
            default_config.to_str().unwrap(),
            "serve",
            "--http-addr",
            "127.0.0.1:0",
        ])
        .output()
        .unwrap();
    assert_eq!(env_output.status.code(), Some(2), "{env_output:?}");
    let env_stderr = String::from_utf8_lossy(&env_output.stderr);
    assert!(
        env_stderr.contains("mst2_auth_token") && env_stderr.contains("SCORPIO_MST2_AUTH_TOKEN"),
        "unexpected stderr: {env_stderr}"
    );
}

#[cfg(target_os = "linux")]
#[test]
fn checkout_commands_require_credentials_before_publishing() {
    let temp = tempfile::tempdir().unwrap();
    let config = temp.path().join("scorpio.toml");
    std::fs::write(&config, "mst2_require_auth = true\n").unwrap();
    let output = temp.path().join("receipt");
    let cache = temp.path().join("images");
    std::fs::create_dir(&cache).unwrap();
    for args in [
        vec![
            "image",
            "/project",
            "--cache-dir",
            cache.to_str().unwrap(),
            "--nydus",
            "/bin/false",
        ],
        vec![
            "delta",
            "/project",
            "--from-view",
            "base",
            "--base-snapshot",
            "snapshot",
            "--view-id",
            "target",
            "--output",
            output.to_str().unwrap(),
        ],
    ] {
        let result = std::process::Command::new(env!("CARGO_BIN_EXE_scorpio"))
            .env_clear()
            .envs(std::env::vars_os().filter(|(k, _)| !k.to_string_lossy().starts_with("SCORPIO_")))
            .arg("--config-path")
            .arg(&config)
            .args(args)
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(2), "{result:?}");
        assert!(String::from_utf8_lossy(&result.stderr).contains("SCORPIO_MST2_AUTH_TOKEN"));
        assert!(!output.exists());
        assert!(std::fs::read_dir(&cache).unwrap().next().is_none());
    }
}
