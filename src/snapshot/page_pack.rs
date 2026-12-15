//! Private page storage for one fixed workspace. The two independent proofs
//! (retention and COMPLETE) already record a sorted list of page IDs and sizes.
//! A pack is just those canonical bytes concatenated in that order, with no
//! embedded paths or offsets. Never interpret missing/corrupt packs as loose
//! files, or accept a page without checking the canonical descriptor graph.

use std::{collections::BTreeMap, path::Path};

use mst2_codec::metapage::PAGE_MAX_BYTES;
use serde::{Deserialize, Serialize};

use super::{cache_retention, SnapshotError, SnapshotErrorCode, ValidatedSnapshotClosure};

pub(super) const PACK_FILE: &str = "pages.pack";
// Bound the additional contiguous allocation independently of the scope's
// (potentially much larger) metadata budget.
pub(super) const MAX_PACK_BYTES: usize = 8 * 1024 * 1024;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum PageLayout {
    #[default]
    Loose,
    OwnerPackV1,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct PageDependency {
    pub page_id: String,
    pub size: u64,
}

impl PageLayout {
    pub fn is_loose(&self) -> bool {
        *self == Self::Loose
    }

    pub fn for_owner(count: usize, bytes: usize, max_delete_bytes: u64) -> Self {
        // A retired owner must not leave an indivisible file larger than a
        // collection pass can ever remove.
        if count > 1 && bytes <= MAX_PACK_BYTES && bytes as u64 <= max_delete_bytes {
            Self::OwnerPackV1
        } else {
            Self::Loose
        }
    }
}

fn invalid() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::IntegrityError,
        "invalid or incomplete owner metadata pack",
    )
}

pub(super) fn matches(closure: &ValidatedSnapshotClosure, bytes: &[u8]) -> bool {
    let mut rest = bytes;
    for page in closure.pages().values() {
        let Some(tail) = rest.strip_prefix(page.as_slice()) else {
            return false;
        };
        rest = tail;
    }
    rest.is_empty()
}

/// The retention record is published before hydration starts. Before committing
/// a pin, verify the actual durable bytes against the same fixed-root closure.
pub(super) fn verify_for_commit(
    root: &Path,
    closure: &ValidatedSnapshotClosure,
) -> Result<(), SnapshotError> {
    let pack = read(root)?;
    if !matches(closure, &pack) {
        return Err(invalid());
    }
    Ok(())
}

pub(super) fn read(root: &Path) -> Result<Vec<u8>, SnapshotError> {
    read_optional(root)?.ok_or_else(invalid)
}

pub(super) fn read_optional(root: &Path) -> Result<Option<Vec<u8>>, SnapshotError> {
    match cache_retention::read_optional_bytes(
        &root.join(cache_retention::RETENTION_DIR).join(PACK_FILE),
        MAX_PACK_BYTES,
    ) {
        // No valid pack can be this large. A fresh, verified closure may
        // replace it atomically. Propagate all actual I/O failures.
        Err(error) if error.code == SnapshotErrorCode::LimitExceeded => Ok(None),
        result => result,
    }
}

/// Both callers feed this map to ValidatedSnapshotClosure, which verifies
/// every digest, the route witnesses, and exact reachability from the root.
pub(super) fn unpack(
    dependencies: &[PageDependency],
    mut bytes: &[u8],
) -> Result<BTreeMap<String, Vec<u8>>, SnapshotError> {
    if bytes.len() > MAX_PACK_BYTES || dependencies.is_empty() {
        return Err(invalid());
    }
    let mut pages = BTreeMap::new();
    for dependency in dependencies {
        let size = usize::try_from(dependency.size).map_err(|_| invalid())?;
        if !(1..=PAGE_MAX_BYTES).contains(&size)
            || size > bytes.len()
            || pages
                .last_key_value()
                .is_some_and(|(id, _)| id >= &dependency.page_id)
        {
            return Err(invalid());
        }
        let (page, tail) = bytes.split_at(size);
        bytes = tail;
        pages.insert(dependency.page_id.clone(), page.to_vec());
    }
    if !bytes.is_empty() {
        return Err(invalid());
    }
    Ok(pages)
}
