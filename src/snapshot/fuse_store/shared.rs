//! Process-local MST/2 OBJECT reuse between live lazy mounts of one bound
//! snapshot. No path proof, credential, lease or durable pin is shared.
use std::{
    collections::HashMap,
    mem::size_of,
    path::PathBuf,
    sync::{Arc, Mutex, OnceLock, Weak},
    time::Duration,
};

use tokio::sync::Mutex as AsyncMutex;

use super::ContentKey;
use crate::snapshot::{
    content::{BudgetClass, ContentBudget, Reservation},
    ContentBudgetLimits, ProvenSnapshotFile, ScopeCache, SnapshotError, SnapshotReader,
    VerifiedContent,
};

const SHARDS: usize = 256;
const SLOTS: usize = 32;
const MAX_VIEWS: usize = 64;
const POOL_BYTES: usize = 64 * 1024 * 1024;
type View = (PathBuf, String, String);
type Row = (ContentKey, Arc<VerifiedContent>);

// All views together share this separate ceiling *inside* the normal process
// output quota. Never pin the producing reader's local credits on behalf of
// a peer or let a cache hit escape the consuming reader's quota.
fn pool() -> &'static ContentBudget {
    static BUDGET: OnceLock<Arc<ContentBudget>> = OnceLock::new();
    BUDGET.get_or_init(|| ContentBudget::new(ContentBudgetLimits::new(POOL_BYTES, 1024).unwrap()))
}

struct Rows {
    entries: Vec<Row>,
    next: usize,
    _table: Reservation,
}

impl Rows {
    fn new() -> Option<Self> {
        let table = pool()
            .reserve(BudgetClass::Output, SLOTS * size_of::<Row>())
            .ok()?;
        let mut entries = Vec::new();
        entries.try_reserve_exact(SLOTS).ok()?;
        (entries.capacity() == SLOTS).then_some(Self {
            entries,
            next: 0,
            _table: table,
        })
    }

    fn insert(&mut self, key: ContentKey, body: &VerifiedContent) {
        let entry = match body.copy_to_budget(pool()) {
            Ok(copy) => (key, copy),
            Err(_) => return,
        };
        if self.entries.len() == SLOTS {
            self.entries[self.next] = entry;
            self.next = (self.next + 1) % SLOTS;
        } else {
            self.entries.push(entry);
        }
    }
}

pub(crate) struct SharedObjects {
    shards: Box<[AsyncMutex<Option<Rows>>; SHARDS]>,
    _table: Reservation,
}

impl SharedObjects {
    pub(crate) fn join(scope: &ScopeCache, reader: &SnapshotReader) -> Option<Arc<Self>> {
        static VIEWS: OnceLock<Mutex<HashMap<View, Weak<SharedObjects>>>> = OnceLock::new();
        let id = (
            scope.dir().to_owned(),
            reader.authorized_context().cache_domain().id().to_owned(),
            reader.snapshot_id().to_owned(),
        );
        let mut views = VIEWS.get_or_init(Default::default).lock().unwrap();
        if let Some(peer) = views.get(&id).and_then(Weak::upgrade) {
            return Some(peer);
        }
        views.retain(|_, weak| weak.strong_count() != 0);
        if views.len() >= MAX_VIEWS {
            return None;
        }
        let table = pool()
            .reserve(
                BudgetClass::Output,
                size_of::<Self>()
                    + SHARDS * size_of::<AsyncMutex<Option<Rows>>>()
                    + 2 * size_of::<usize>(),
            )
            .ok()?;
        let view = Arc::new(Self {
            shards: Box::new(std::array::from_fn(|_| AsyncMutex::new(None))),
            _table: table,
        });
        views.insert(id, Arc::downgrade(&view));
        Some(view)
    }

    /// Called only after this mount's own path validation and a true local
    /// CAS miss. A bounded wait collapses concurrent fetches. Cancellation
    /// unlocks the shard, and no failed request installs an entry.
    pub(crate) async fn fetch(
        &self,
        key: ContentKey,
        reader: &SnapshotReader,
        proven: &ProvenSnapshotFile,
    ) -> Result<Arc<VerifiedContent>, SnapshotError> {
        reader.client().validate_file_size(proven.file().size)?;
        reader.client().validate_path(&proven.file().rel_path)?;
        let shard = &self.shards[usize::from(key.digest[0])];
        let Ok(mut guard) = tokio::time::timeout(Duration::from_secs(1), shard.lock()).await else {
            return reader.read_proven_content(proven, true).await;
        };
        if let Some((_, body)) = guard
            .as_ref()
            .and_then(|rows| rows.entries.iter().find(|(id, _)| *id == key))
        {
            let body = body.clone();
            drop(guard);
            proven.validate(reader).await?;
            return body.copy_to_budget(&reader.content_scope);
        }
        let body = reader.read_proven_content(proven, true).await?;
        proven.validate(reader).await?;
        if body.matches_integrity(&key.digest, key.size) {
            if guard.is_none() {
                *guard = Rows::new();
            }
            if let Some(rows) = guard.as_mut() {
                rows.insert(key, &body);
            }
        }
        Ok(body)
    }
}
