//! Materialize a verified change set, with no name from the source used as
//! a local filesystem path. Only a successful, synced generation is visible.
use super::{check, private, transport::path_ok, Result, Staging};
use crate::snapshot::{Mst2Client, ResolveRequest, ResolveTarget, SnapshotReader};
use crate::util::{config, mount_owner::mount_owner};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::{File, OpenOptions},
    io::{self, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::Instant,
};

fn put(path: &Path, data: &[u8]) -> Result<()> {
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o400)
        .open(path)?;
    file.write_all(data)?;
    file.sync_all()?;
    Ok(())
}

async fn materialize(base: &SnapshotReader, next: &SnapshotReader, output: &Path) -> Result<Value> {
    let parent = output.parent().ok_or("missing output parent")?;
    let owner = mount_owner();
    // SAFETY: geteuid has no arguments.
    check(
        unsafe { libc::geteuid() } == owner.uid && owner.uid != 0,
        "run as the checkout owner",
    )?;
    private(parent, owner.uid)?;
    check(
        output.file_name().is_some() && !output.try_exists()?,
        "expected a new output directory",
    )?;
    let start = Instant::now();
    let changes = next.changes_since(base).await?;
    let proof_us = start.elapsed().as_micros();
    let stage = Staging::new(parent)?;
    let mut seen = BTreeMap::new();
    let mut files = Vec::new();
    let mut size = 0u64;
    for dir in changes.added_dirs.iter().chain(&changes.removed_dirs) {
        check(path_ok(dir), "unsafe directory change")?;
    }
    for (name, change) in changes.files {
        check(path_ok(&name), "unsafe changed path")?;
        if let Some(token) = &change.after {
            let file = token.file();
            let sha = file
                .content_digest
                .strip_prefix("sha256:")
                .ok_or("invalid file digest")?;
            check(
                super::hex_id(sha) && file.rel_path == name,
                "invalid delta member",
            )?;
            if let Some(previous) = seen.insert(file.content_digest.clone(), file.size) {
                check(
                    previous == file.size,
                    "inconsistent length for a repeated body",
                )?;
            } else {
                size = size.checked_add(file.size).ok_or("change too large")?;
                check(
                    size <= 512 << 20,
                    "delta exceeds budget; export a fresh base",
                )?;
                let frames = if file.size <= crate::snapshot::OBJECT_CAP {
                    next.capabilities().features.objects
                } else {
                    next.capabilities().features.chunk_reads
                };
                let data = next.read_proven_content(token, frames).await?;
                put(&stage.path.join(sha), data.as_bytes())?;
            }
        }
        files.push(json!({"path":name,"before":change.before,"after":change.after.as_ref().map(|t|t.file())}));
    }
    let receipt = json!({
        "schema":"scorpio-mst2-delta-v1",
        "scope":next.descriptor().scope,
        "domain":next.authorized_context().cache_domain().id(),
        "base":base.snapshot_id(), "target":next.snapshot_id(),
        "from_view":base.descriptor().namespace_view_id, "to_view":next.descriptor().namespace_view_id,
        "added_dirs":changes.added_dirs, "removed_dirs":changes.removed_dirs,
        "files":files, "proof":changes.meters, "proof_us":proof_us,
        "objects":seen.len(), "content_bytes":size,
    });
    put(
        &stage.path.join("manifest.json"),
        &serde_json::to_vec(&receipt)?,
    )?;
    File::open(&stage.path)?.sync_all()?;
    base.ensure_lease().await?;
    next.ensure_lease().await?;
    stage.publish(output)?;
    File::open(parent)?.sync_all()?;
    Ok(receipt)
}

async fn resolve(client: &Mst2Client, scope: &str, view: &str) -> Result<SnapshotReader> {
    let mut req = ResolveRequest::latest(scope, 300);
    req.target = ResolveTarget::View {
        view_id: view.into(),
    };
    Ok(SnapshotReader::resolve_request(client.clone(), &req).await?)
}
async fn execute(
    scope: &str,
    from: &str,
    expected: &str,
    to: &str,
    output: &Path,
) -> Result<Value> {
    let token = config::mst2_auth_token();
    let client = Mst2Client::with_token(
        config::mst2_base_url(),
        (!token.is_empty()).then(|| token.to_owned()),
    );
    let base = resolve(&client, scope, from).await?;
    let result = async {
        check(
            base.snapshot_id() == expected && base.descriptor().namespace_view_id == from,
            "wrong starting snapshot",
        )?;
        let next = resolve(&client, scope, to).await?;
        let result = if next.descriptor().namespace_view_id == to {
            materialize(&base, &next, output).await
        } else {
            Err("wrong target view".into())
        };
        if base.lease_id() != next.lease_id() {
            let _ = client.release_lease(next.lease_id()).await;
        }
        result
    }
    .await;
    let _ = client.release_lease(base.lease_id()).await;
    result
}

pub async fn run(
    scope: String,
    from: String,
    expected: String,
    to: String,
    output: PathBuf,
) -> i32 {
    match execute(&scope, &from, &expected, &to, &output).await {
        Ok(receipt) => {
            if writeln!(io::stdout().lock(), "{receipt}").is_ok() {
                super::super::exit::SUCCESS
            } else {
                super::super::exit::INTERNAL
            }
        }
        Err(e) => {
            eprintln!("Delta export failed: {e}");
            super::super::exit::INTERNAL
        }
    }
}
