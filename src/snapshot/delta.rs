//! Compare two authorized, fixed MST/2 views. A parent proves each child
//! digest. Equal *logical paths* with equal directory roots need no descent.
//! This is a delta from a verified base, never a proof of an arbitrary checkout.
use std::{
    collections::{BTreeMap, VecDeque},
    sync::Arc,
};

use mst2_codec::metapage::{page_id, EntryKind, Page, MAX_DEPTH};
use serde::Serialize;

use super::{
    closure::decode_page,
    frames::MetadataPageItem,
    proven_file::{ProvenDirectoryEntries, ProvenSnapshotDirectory as Dir},
    ProvenSnapshotFile, SnapshotError as Error, SnapshotErrorCode as Code, SnapshotFile,
    SnapshotReader,
};

#[derive(Default, Debug, Serialize)]
pub struct DeltaMeters {
    pub compared_directories: usize,
    pub skipped_subtrees: usize,
    pub requests: usize,
    pub wire_pages: usize,
    pub page_bytes: usize,
    pub entries: usize,
}

/// A file replacement has both sides. A type change to/from a directory
/// additionally appears in the directory list. Never interpret absence after
/// an incomplete proof as a deletion.
pub struct FileChange {
    pub before: Option<SnapshotFile>,
    pub after: Option<Arc<ProvenSnapshotFile>>,
}

#[derive(Default)]
pub struct SnapshotDelta {
    pub files: BTreeMap<String, FileChange>,
    pub added_dirs: Vec<String>,
    pub removed_dirs: Vec<String>,
    pub meters: DeltaMeters,
}

const ENTRY_LIMIT: usize = 262_144;
const CHANGE_LIMIT: usize = 16_384;
const PAGE_LIMIT: usize = 16_384;
const PROOF_LIMIT: usize = 64 << 20;

fn limit() -> Error {
    Error::new(
        Code::ProofBudgetExceeded,
        "delta proof budget exceeded; request a fresh base",
    )
}

fn invalid() -> Error {
    Error::new(
        Code::IntegrityError,
        "incomplete or unrelated delta witness",
    )
}

async fn directory(
    reader: &SnapshotReader,
    dir: &Arc<Dir>,
    meters: &mut DeltaMeters,
) -> Result<ProvenDirectoryEntries, Error> {
    dir.validate(reader)?;
    let path = format!("/{}", dir.path());
    let mut pending = VecDeque::from([(Vec::<u8>::new(), dir.root().to_owned())]);
    let mut verified = BTreeMap::<String, Vec<u8>>::new();
    let mut routes = BTreeMap::new();
    while !pending.is_empty() {
        let count = pending
            .len()
            .min(reader.client().metadata_item_limit())
            .min(64);
        if count == 0 || meters.wire_pages + count > PAGE_LIMIT {
            return Err(limit());
        }
        let mut items = Vec::with_capacity(count);
        let mut allowed = std::collections::BTreeSet::new();
        for (route, id) in pending.drain(..count) {
            if route.len() > MAX_DEPTH || routes.insert(route.clone(), id.clone()).is_some() {
                return Err(invalid());
            }
            for n in 0..=route.len() {
                allowed.insert(routes.get(&route[..n]).ok_or_else(invalid)?.clone());
            }
            items.push(MetadataPageItem {
                directory_path: path.clone(),
                route,
                expected_digest: Some(id),
            });
        }
        reader.ensure_lease().await?;
        let batch = reader
            .client()
            .metadata_pages(reader.snapshot_id(), &items, reader.encoding_hint())
            .await?;
        meters.requests += 1;
        for (id, bytes) in batch {
            meters.wire_pages += 1;
            meters.page_bytes += bytes.len();
            if meters.wire_pages > PAGE_LIMIT || meters.page_bytes > PROOF_LIMIT {
                return Err(limit());
            }
            let key = format!("sha256:{}", hex::encode(id));
            if page_id(&bytes) != id
                || !allowed.remove(&key)
                || verified.get(&key).is_some_and(|b| *b != bytes)
            {
                return Err(invalid());
            }
            verified.insert(key, bytes);
        }
        for item in items {
            let key = item.expected_digest.ok_or_else(invalid)?;
            let bytes = verified.get(&key).ok_or_else(invalid)?;
            if let Page::Branch { children, .. } = decode_page(bytes)? {
                if pending.len() + children.len() + meters.wire_pages > PAGE_LIMIT {
                    return Err(limit());
                }
                for child in children {
                    let mut route = item.route.clone();
                    route.push(child.label);
                    pending.push_back((
                        route,
                        format!("sha256:{}", hex::encode(child.child_page_id)),
                    ));
                }
            }
        }
    }
    // Reuse the lazy mount's canonical radix, count, name and profile checks.
    let proof = dir
        .verify(reader, &verified, ENTRY_LIMIT - meters.entries)
        .await?;
    meters.entries += proof.entries().len();
    if meters.entries > ENTRY_LIMIT {
        return Err(limit());
    }
    Ok(proof)
}

enum Child {
    Directory(Arc<Dir>),
    File(Arc<ProvenSnapshotFile>),
}
type Children = BTreeMap<String, Child>;

async fn children(
    reader: &SnapshotReader,
    dir: Option<&Arc<Dir>>,
    meters: &mut DeltaMeters,
) -> Result<Children, Error> {
    let mut out = BTreeMap::new();
    if let Some(dir) = dir {
        let proof = directory(reader, dir, meters).await?;
        for (index, entry) in proof.entries().iter().enumerate() {
            let (path, node) = if entry.kind == EntryKind::Directory {
                let d = proof.directory(index)?;
                (d.path().to_string(), Child::Directory(d))
            } else {
                let f = proof.file(index)?;
                (f.file().rel_path.clone(), Child::File(f))
            };
            if out.insert(path, node).is_some() {
                return Err(invalid());
            }
        }
    }
    Ok(out)
}

fn split(child: Option<Child>) -> (Option<Arc<Dir>>, Option<Arc<ProvenSnapshotFile>>) {
    match child {
        Some(Child::Directory(d)) => (Some(d), None),
        Some(Child::File(f)) => (None, Some(f)),
        None => (None, None),
    }
}

impl SnapshotReader {
    /// Compare in the same authority domain and scope. Re-authorize both
    /// views even if their root digests are equal.
    pub async fn changes_since(&self, old: &SnapshotReader) -> Result<SnapshotDelta, Error> {
        if self.authorized_context().cache_domain() != old.authorized_context().cache_domain()
            || self.descriptor().scope != old.descriptor().scope
        {
            return Err(Error::new(
                Code::ScopeForbidden,
                "delta authority or scope changed",
            ));
        }
        if !self.capabilities().features.metadata_pages
            || !old.capabilities().features.metadata_pages
        {
            return Err(Error::new(
                Code::SnapshotNotReady,
                "delta needs metadata/pages",
            ));
        }
        let mut out = SnapshotDelta::default();
        let mut queue = VecDeque::from([(Some(Dir::scope_root(old)), Some(Dir::scope_root(self)))]);
        while let Some((base, next)) = queue.pop_front() {
            if let (Some(a), Some(b)) = (&base, &next) {
                if a.path() != b.path() {
                    return Err(invalid());
                }
                if a.root() == b.root() {
                    out.meters.skipped_subtrees += 1;
                    continue;
                }
            }
            out.meters.compared_directories += 1;
            let mut a = children(old, base.as_ref(), &mut out.meters).await?;
            let mut b = children(self, next.as_ref(), &mut out.meters).await?;
            let paths: std::collections::BTreeSet<_> = a.keys().chain(b.keys()).cloned().collect();
            for path in paths {
                let (left, before) = split(a.remove(&path));
                let (right, after) = split(b.remove(&path));
                if left.is_some() || right.is_some() {
                    if left.is_none() {
                        out.added_dirs.push(path.clone());
                    }
                    if right.is_none() {
                        out.removed_dirs.push(path.clone());
                    }
                    queue.push_back((left, right));
                }
                let before = before.map(|f| f.file().clone());
                if before.as_ref() != after.as_ref().map(|f| f.file()) {
                    out.files.insert(path, FileChange { before, after });
                }
                if out.files.len() + out.added_dirs.len() + out.removed_dirs.len() > CHANGE_LIMIT {
                    return Err(limit());
                }
            }
        }
        old.ensure_lease().await?;
        self.ensure_lease().await?;
        Ok(out)
    }
}
