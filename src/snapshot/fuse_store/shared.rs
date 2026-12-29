//! Process-local MST/2 OBJECT reuse between live lazy mounts of one bound
//! snapshot. No path proof, credential, lease or durable pin is shared.
use std::{
    collections::{HashMap, VecDeque},
    mem::size_of,
    path::PathBuf,
    sync::{Arc, Mutex, OnceLock, Weak},
    time::Duration,
};

use tokio::sync::Mutex as AsyncMutex;

use super::{facts::Facts, fetch_wire, page_hints::PageHints, ContentKey};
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
fn pool() -> &'static Arc<ContentBudget> {
    static BUDGET: OnceLock<Arc<ContentBudget>> = OnceLock::new();
    BUDGET.get_or_init(|| ContentBudget::new(ContentBudgetLimits::new(POOL_BYTES, 1024).unwrap()))
}

struct Rows {
    entries: VecDeque<Row>,
    _table: Reservation,
}

impl Rows {
    fn new(budget: &ContentBudget) -> Option<Self> {
        let table = budget
            .reserve(BudgetClass::Output, SLOTS * size_of::<Row>())
            .ok()?;
        let mut entries = VecDeque::new();
        entries.try_reserve_exact(SLOTS).ok()?;
        (entries.capacity() == SLOTS).then_some(Self {
            entries,
            _table: table,
        })
    }

    fn insert(&mut self, key: ContentKey, body: &VerifiedContent, budget: &ContentBudget) {
        // Free the oldest references *before* trying to reserve a replacement.
        // Otherwise a full byte pool can serve the first part of a scan forever
        // and miss every later request, even from a concurrent sibling view.
        // Never wait for held copies, borrow quota, or lock another shard.
        while !self.entries.is_empty()
            && (self.entries.len() == SLOTS || !body.copy_may_fit(budget))
        {
            self.entries.pop_front();
        }
        // Other shards may race this hint. A lost race skips optional retention.
        if let Ok(copy) = body.copy_to_budget(budget) {
            self.entries.push_back((key, copy));
        }
    }
}

pub(crate) struct SharedObjects {
    budget: Arc<ContentBudget>,
    hints: PageHints,
    facts: Facts,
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
        let view = Self::allocate(pool().clone())?;
        views.insert(id, Arc::downgrade(&view));
        Some(view)
    }

    fn allocate(budget: Arc<ContentBudget>) -> Option<Arc<Self>> {
        let table = budget
            .reserve(
                BudgetClass::Output,
                size_of::<Self>()
                    + SHARDS * size_of::<AsyncMutex<Option<Rows>>>()
                    + 2 * size_of::<usize>(),
            )
            .ok()?;
        Some(Arc::new(Self {
            budget,
            hints: PageHints::default(),
            facts: Facts::default(),
            shards: Box::new(std::array::from_fn(|_| AsyncMutex::new(None))),
            _table: table,
        }))
    }

    #[cfg(test)]
    pub(in crate::snapshot) fn with_test_budget(budget: Arc<ContentBudget>) -> Arc<Self> {
        Self::allocate(budget).unwrap()
    }

    pub(in crate::snapshot) fn share_file(&self, proof: &mut Arc<ProvenSnapshotFile>) {
        if let Some(unique) = Arc::get_mut(proof) {
            if let Some(peer) = self.facts.peer(&self.budget, &unique.shared_file()) {
                unique.reuse_equal_description(peer);
            }
        }
    }

    pub(in crate::snapshot) fn hint(&self, digest: &[u8; 32]) -> Option<Vec<u8>> {
        self.hints.get(digest)
    }

    pub(in crate::snapshot) fn remember(&self, id: &str, bytes: &[u8]) -> bool {
        crate::snapshot::frames::parse_digest(id)
            .is_ok_and(|digest| self.hints.remember(&self.budget, digest, bytes))
    }

    /// Called only after this mount's own path validation and a true local
    /// CAS miss. A bounded wait collapses concurrent fetches. Cancellation
    /// unlocks the shard, and no failed request installs an entry.
    /// Only actual misses (including lock timeouts) need wire admission.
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
            return fetch_wire(reader, proven, true).await;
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
        let body = fetch_wire(reader, proven, true).await?;
        proven.validate(reader).await?;
        if body.matches_integrity(&key.digest, key.size) {
            if guard.is_none() {
                *guard = Rows::new(&self.budget);
            }
            if let Some(rows) = guard.as_mut() {
                rows.insert(key, &body, &self.budget);
            }
        }
        Ok(body)
    }
}
