//! Read-only FUSE filesystem backed by a fixed MST/2 snapshot view.
//!
//! Minimal, self-contained mount over [`SnapshotReader`]: every name maps
//! through the fixed view (no live-ref following); file content comes from
//! digest-verified blob reads cached in memory. A workspace OverlayFs uses
//! this view as its read-only lower layer; writes stay in its private upper.
//!
//! Symlinks are served with real symlink semantics (spec 07 §1): the view
//! exposes them as `fs_kind = "symlink"` whose content is the target bytes,
//! so `readlink` returns that target and the kernel — not this filesystem —
//! decides how to traverse it. Opening a symlink inode directly is ELOOP.

use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
    ffi::OsStr,
    sync::{Arc, Mutex as StdMutex, OnceLock},
    time::Duration,
};

use asyncfuse::{
    raw::{
        prelude::*,
        reply::{DirectoryEntry, DirectoryEntryPlus, ReplyDirectoryPlus},
    },
    Errno, FileType, Inode, Result,
};
use bytes::Bytes;
use futures::stream::try_unfold;

use crate::{
    snapshot::{
        cas_content::VerifiedCasContent,
        cas_range::VerifiedCasRange,
        cas_worker::{CasReadScope, LocalCasAccess, RequestMeters, WorkResult},
        closure::ValidatedSnapshotClosure,
        content::{BudgetClass, ContentBudget, Reservation},
        durable::{DurableStore, LocalCasRangeMeters},
        fixed_directory_index::{DirectoryEntries, FixedDirectoryIndex},
        fuse_owned::{
            ContentEntry, OnlineContentEntry, OnlineFuseCache, OnlineRangeEntry, OwnedFuseCache,
            RangeEntry, ReplyAdmission, StoreRangeCache,
        },
        fuse_store::{fetch_wire, ContentKey, SharedObjects, StoreContent, StoreSmallCache},
        online_file::OnlineSnapshotFile,
        proven_file::{ProvenDirectoryEntries, ProvenSnapshotDirectory},
        ContentBudgetLimits, FileMembershipError, MetadataProofLimits, OwnedChunkedFile,
        ProvenSnapshotFile, ScopeCache, SnapshotDirectoryEntry, SnapshotError, SnapshotErrorCode,
        SnapshotFile, SnapshotNodeIdentity, SnapshotPathState, SnapshotReader,
    },
    util::{
        file_attr::make_file_attr,
        mutation_fence::MutationPause,
        read_profile::{phase, Metric, Phase, ReadProfile},
    },
};

pub(crate) const ROOT_INODE: u64 = 1;
pub(crate) const TTL: Duration = Duration::from_secs(60);

const PAGE_LEARNING_JOBS: usize = 4;

struct PageLearning {
    hints: AdmittedPages,
    _job: tokio::sync::OwnedSemaphorePermit,
}

pub(super) struct AdmittedPages {
    // Keep the payload charged through the last IO owner or in-flight reader.
    // The blocking-job permit, in contrast, is only needed for disk IO.
    pages: BTreeMap<String, Vec<u8>>,
    _payload: Reservation,
}

fn admit_page_learning(
    reader: &SnapshotReader,
    pages: BTreeMap<String, Vec<u8>>,
) -> std::result::Result<PageLearning, SnapshotError> {
    static JOBS: OnceLock<Arc<tokio::sync::Semaphore>> = OnceLock::new();
    let jobs = JOBS.get_or_init(|| Arc::new(tokio::sync::Semaphore::new(PAGE_LEARNING_JOBS)));
    let limit = || {
        SnapshotError::new(
            SnapshotErrorCode::LimitExceeded,
            "lazy metadata page learning admission is full",
        )
    };
    let payload_bytes = pages
        .values()
        .try_fold(0usize, |total, bytes| total.checked_add(bytes.capacity()))
        .ok_or_else(limit)?;
    let job = jobs.clone().try_acquire_owned().map_err(|_| limit())?;
    let payload = reader
        .content_scope
        .reserve(BudgetClass::Construction, payload_bytes)?;
    Ok(PageLearning {
        hints: AdmittedPages {
            pages,
            _payload: payload,
        },
        _job: job,
    })
}

#[derive(Clone)]
pub(crate) struct DirNode {
    /// Scope-relative path, no leading slash ("" for root).
    #[allow(dead_code)]
    path: String,
    /// child basename -> inode
    children: FixedDirectoryIndex,
    /// inode of the parent directory (`..`); the root is its own parent.
    parent: u64,
    /// Lazy mounts: has this directory's page been fetched and its children
    /// created? Eager mounts are born loaded.
    loaded: bool,
    /// The directory's own MTP2 page id (the parent entry commits to it) —
    /// the lazy fetch target. Eager dirs carry it too (cheap, useful).
    page_id: Option<String>,
    membership: Option<Arc<ProvenSnapshotDirectory>>,
}

#[derive(Clone)]
pub(crate) struct FileNode {
    file: Arc<SnapshotFile>,
    proven: Option<Arc<ProvenSnapshotFile>>,
    online_file: Option<Arc<OnlineSnapshotFile>>,
}

impl std::ops::Deref for FileNode {
    type Target = SnapshotFile;
    fn deref(&self) -> &Self::Target {
        &self.file
    }
}

#[derive(Clone)]
pub(crate) enum Node {
    Dir(Box<DirNode>),
    File(FileNode),
}

impl Node {
    // Keep the common file entry small in every inode table slot.
    fn directory(dir: DirNode) -> Self {
        Self::Dir(Box::new(dir))
    }
}

struct State {
    next_inode: u64,
    nodes: HashMap<u64, Node>,
    /// Modern online mounts retain paid payload/reply owners in fixed slots.
    owned: Option<OwnedFuseCache>,
    online: Option<OnlineFuseCache>,
    /// Stored online/local mounts retain paid content independently of page hints.
    store_small: Option<StoreSmallCache>,
    store_ranges: Option<StoreRangeCache>,
    /// Lazy mounts: directory pages are fetched on first readdir/lookup.
    lazy: bool,
    /// None for legacy file-only manifests, which cannot prove namespace absence.
    namespace_scope: Option<String>,
}

impl State {
    fn mounted(self) -> Arc<StdMutex<Self>> {
        let stored = self.store_small.is_some() || self.store_ranges.is_some();
        let cache = Arc::new(StdMutex::new(self));
        if stored {
            super::content::track_cache(&cache);
        }
        cache
    }
}

impl super::content_reclaim::Discardable for StdMutex<State> {
    fn discard_idle(&self) {
        // A request or a kernel reply may still own these bytes. Only
        // dropping the last owner releases its reservation. Never remove
        // namespace entries or any other view's proof or durable pin.
        let Ok(mut state) = self.try_lock() else {
            return;
        };
        if let Some(cache) = &mut state.store_small {
            cache.discard_idle();
        }
        if let Some(cache) = &mut state.store_ranges {
            cache.ranges.discard_idle();
        }
    }
}

struct LocalCasScope {
    budget: Arc<ContentBudget>,
    workers: Arc<CasReadScope>,
    access: LocalCasAccess,
}

/// Coalesces concurrent lazy proof loads for one directory inode.
///
/// FUSE may issue lookup and readdir requests for the same inode at once. A
/// shared watch gate ensures only one request pays for the metadata proof,
/// eliminates lost wakeups between owner completion and waiter registration,
/// and wakes all waiters with a bounded error if the owner is cancelled.
struct DirectoryLoadGate {
    result: tokio::sync::watch::Sender<Option<std::result::Result<(), SnapshotError>>>,
}

impl DirectoryLoadGate {
    fn new() -> Self {
        let (result, _) = tokio::sync::watch::channel(None);
        Self { result }
    }

    async fn wait(&self) -> std::result::Result<(), SnapshotError> {
        let mut rx = self.result.subscribe();
        let result = match rx.wait_for(Option::is_some).await {
            Ok(guard) => guard.clone().unwrap_or_else(|| {
                Err(SnapshotError::new(
                    SnapshotErrorCode::Internal,
                    "lazy directory load ended without a result",
                ))
            }),
            Err(_) => Err(SnapshotError::new(
                SnapshotErrorCode::Internal,
                "lazy directory load ended without a result",
            )),
        };
        result
    }
}

struct DirectoryLoadOwner {
    inode: Inode,
    gate: Arc<DirectoryLoadGate>,
    loads: Arc<StdMutex<HashMap<Inode, Arc<DirectoryLoadGate>>>>,
    finished: bool,
}

impl DirectoryLoadOwner {
    fn new(
        inode: Inode,
        gate: Arc<DirectoryLoadGate>,
        loads: Arc<StdMutex<HashMap<Inode, Arc<DirectoryLoadGate>>>>,
    ) -> Self {
        Self {
            inode,
            gate,
            loads,
            finished: false,
        }
    }

    fn release_entry(&self) {
        let mut loads = self
            .loads
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if loads
            .get(&self.inode)
            .is_some_and(|current| Arc::ptr_eq(current, &self.gate))
        {
            loads.remove(&self.inode);
        }
    }

    fn finish(&mut self, result: std::result::Result<(), SnapshotError>) {
        self.release_entry();
        self.gate.result.send_replace(Some(result));
        self.finished = true;
    }
}

impl Drop for DirectoryLoadOwner {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        self.release_entry();
        self.gate.result.send_replace(Some(Err(SnapshotError::new(
            SnapshotErrorCode::TemporaryUnavailable,
            "lazy directory load was cancelled",
        ))));
    }
}

fn owned_cache(
    reader: Option<&SnapshotReader>,
    store: Option<&Arc<DurableStore>>,
) -> std::result::Result<Option<OwnedFuseCache>, crate::snapshot::SnapshotError> {
    reader
        .filter(|reader| store.is_none() && reader.capabilities().features.metadata_pages)
        .map(OwnedFuseCache::new)
        .transpose()
}

fn stored_caches(
    reader: Option<&SnapshotReader>,
    store: Option<&Arc<DurableStore>>,
) -> std::result::Result<
    (Option<StoreSmallCache>, Option<StoreRangeCache>),
    crate::snapshot::SnapshotError,
> {
    let Some(reader) =
        reader.filter(|reader| store.is_some() && reader.capabilities().features.metadata_pages)
    else {
        return Ok((None, None));
    };
    Ok((
        Some(StoreSmallCache::new(&reader.content_scope)?),
        Some(StoreRangeCache::new(reader)?),
    ))
}

/// Kernel file type for one view entry. Symlinks are their own type, not
/// regular files (spec 07 §1); directories are handled by their node.
fn entry_kind(node: &Node) -> FileType {
    match node {
        Node::Dir(_) => FileType::Directory,
        Node::File(f) if f.fs_kind == "symlink" => FileType::Symlink,
        Node::File(_) => FileType::RegularFile,
    }
}

fn is_symlink(node: &Node) -> bool {
    matches!(node, Node::File(f) if f.fs_kind == "symlink")
}

/// One directory entry as the kernel sees it, before it is split into the
/// `readdir` and `readdirplus` reply shapes.
struct ListEntry {
    inode: u64,
    kind: Option<FileType>,
    name: String,
    offset: i64,
}

struct DirectoryListing {
    entries: DirectoryEntries,
    inode: u64,
    parent: u64,
    next: usize,
}

impl DirectoryListing {
    fn next(&mut self) -> Option<ListEntry> {
        let (inode, name, kind) = match self.next {
            0 => (self.inode, ".".to_owned(), Some(FileType::Directory)),
            1 => (self.parent, "..".to_owned(), Some(FileType::Directory)),
            index => {
                let (name, inode) = self.entries.get(index - 2)?;
                (*inode, name.clone(), None)
            }
        };
        self.next += 1;
        Some(ListEntry {
            inode,
            kind,
            name,
            offset: self.next as i64,
        })
    }
}

fn seal_directory_indices(state: &mut State) {
    for node in state.nodes.values_mut() {
        if let Node::Dir(directory) = node {
            directory.children.seal();
        }
    }
}

/// Read-only FUSE filesystem over one resolved snapshot.
pub struct Mst2Fuse {
    read_profile: Option<Arc<ReadProfile>>,
    reader: Option<SnapshotReader>,
    store: Option<Arc<DurableStore>>,
    /// Hints only, in the real owned workspace's authorized scope directory.
    scope_pages: Option<ScopeCache>,
    async_hints: bool,
    shared_objects: Option<Arc<SharedObjects>>,
    /// Retained for all reads of one local mount; no reader or wire fallback.
    local_cas: Option<LocalCasScope>,
    state: Arc<StdMutex<State>>,
    metadata_limits: MetadataProofLimits,
    directory_loads: Arc<StdMutex<HashMap<Inode, Arc<DirectoryLoadGate>>>>,
}

impl Mst2Fuse {
    pub(crate) fn with_async_hints(mut self, enabled: bool) -> Self {
        self.async_hints = enabled;
        self
    }

    pub(crate) fn with_read_profile(mut self, profile: Option<Arc<ReadProfile>>) -> Self {
        self.read_profile = profile;
        self
    }

    pub(crate) fn read_profile(&self) -> Option<&Arc<ReadProfile>> {
        self.read_profile.as_ref()
    }

    fn read_small_cas(
        store: &DurableStore,
        digest: &str,
        size: u64,
        budget: &ContentBudget,
        profile: Option<&Arc<ReadProfile>>,
    ) -> std::result::Result<Option<Arc<VerifiedCasContent>>, SnapshotError> {
        let Some(profile) = profile else {
            return VerifiedCasContent::read(store, digest, size, budget);
        };
        let mut meters = super::cas_content::SmallCasWorkMeters::default();
        let result = VerifiedCasContent::read_profiled(store, digest, size, budget, &mut meters);
        profile.add_many(&[
            (Metric::SmallCasCalls, 1),
            (Metric::SmallCasReadAttempts, meters.read_calls),
            (Metric::SmallCasReadBytes, meters.read_returned_bytes),
            (Metric::SmallCasReadEof, meters.eof_reads),
            (Metric::SmallCasReadInterrupted, meters.interrupted_reads),
            (Metric::SmallCasWholeHashBytes, meters.whole_sha256_bytes),
            (Metric::SmallCasAppendBytes, meters.scratch_append_bytes),
        ]);
        profile.record_phase(Phase::SmallCas, meters.primitive_wall_ns);
        // Positive subphase samples are recorded only when that timed work ran.
        for (phase, duration) in [
            (Phase::SmallCasOpen, meters.safe_open_wall_ns),
            (Phase::SmallCasFstat, meters.fstat_wall_ns),
            (Phase::SmallCasRead, meters.read_loop_wall_ns),
            (Phase::SmallCasHash, meters.whole_hash_wall_ns),
        ] {
            if duration > 0 {
                profile.record_phase(phase, duration);
            }
        }
        if meters.overflow {
            profile.mark_overflow();
        }
        result
    }

    async fn validate_proven(
        &self,
        proven: &ProvenSnapshotFile,
        reader: &SnapshotReader,
    ) -> Result<()> {
        let _phase = phase(self.read_profile.as_ref(), Phase::ValidateProvenFile);
        proven.validate(reader).await.map_err(io_err)
    }
    /// Build the FUSE view eagerly from the full file manifest. The view is
    /// fixed, so the inode tree never goes stale.
    pub async fn from_reader(
        reader: SnapshotReader,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        if reader.capabilities().features.metadata_pages {
            let closure = reader.snapshot_closure().await?;
            reader.seed_content_membership(&closure)?;
            return Self::build_snapshot_closure(Some(reader), None, &closure);
        }
        let manifest = reader.file_manifest().await?;
        Self::build(Some(reader), None, manifest)?.with_online_paths()
    }

    /// Build over a reader *and* a durable store: content is served from the
    /// verified local CAS when present (no network on the read path).
    pub async fn from_reader_with_store(
        reader: SnapshotReader,
        store: Arc<DurableStore>,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        store.bind_reader(&reader)?;
        if reader.capabilities().features.metadata_pages {
            let closure = reader.snapshot_closure().await?;
            return Self::from_snapshot_manifest(reader, store, closure);
        }
        let manifest = reader.file_manifest().await?;
        Self::build(Some(reader), Some(store), manifest)?.with_online_paths()
    }

    /// Reopen a completed, pinned hydration with no server contact at all.
    /// The caller establishes local access policy. Cold reads verify against
    /// the fixed digest; paid immutable owners can serve repeated small reads.
    pub fn from_store(
        store: Arc<DurableStore>,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        let manifest = store.manifest()?;
        Self::build(None, Some(store), manifest)?.with_local_cas(LocalCasAccess::CallerEstablished)
    }

    /// Build from a verified complete snapshot closure without walking its
    /// pages again. Explicit directories preserve empty directories and
    /// give each alias path its own inode.
    pub fn from_snapshot_manifest(
        reader: SnapshotReader,
        store: Arc<DurableStore>,
        closure: ValidatedSnapshotClosure,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        store.bind_reader(&reader)?;
        closure.matches_descriptor(reader.descriptor())?;
        for directory in closure.directories() {
            reader
                .authorized_context()
                .validate_relative_path(&directory.rel_path)?;
        }
        for file in closure.files() {
            reader
                .authorized_context()
                .validate_relative_path(&file.rel_path)?;
        }
        reader.seed_content_membership(&closure)?;
        Self::build_snapshot_closure(Some(reader), Some(store), &closure)
    }

    /// Reopen the store's complete snapshot closure using only verified local
    /// metadata and content. This constructor does not grant offline access
    /// authority; the caller must establish any required local access policy.
    /// Legacy file-only completion is accepted only by [`Self::from_store`].
    pub fn from_snapshot_store(
        store: Arc<DurableStore>,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        let closure = store.snapshot_manifest()?;
        Self::build_snapshot_closure(None, Some(store), &closure)?
            .with_local_cas(LocalCasAccess::CallerEstablished)
    }

    /// Reopen a complete snapshot without contacting the service, but only
    /// when the caller presents the exact server-issued grant and local actor
    /// domain that were committed with the store.
    pub fn from_snapshot_store_with_grant(
        store: Arc<DurableStore>,
        grant: &crate::snapshot::OfflineGrant,
        actor_domain_id: &str,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        store.validate_offline_grant(grant, actor_domain_id)?;
        let closure = store.snapshot_manifest()?;
        Self::build_snapshot_closure(None, Some(store), &closure)?
            .with_local_cas(LocalCasAccess::GrantCheckedOnReopen)
    }

    // Only the validated public local constructors enable this lane. A raw
    // metadata fixture does not acquire local authority by containing a store.
    fn with_local_cas(
        mut self,
        access: LocalCasAccess,
    ) -> std::result::Result<Self, SnapshotError> {
        if self.reader.is_some() || self.store.is_none() {
            return Err(SnapshotError::new(
                SnapshotErrorCode::Internal,
                "local CAS scope requires a readerless stored mount",
            ));
        }
        let budget = ContentBudget::new(ContentBudgetLimits::default());
        let small = StoreSmallCache::new(&budget)?;
        let workers = budget.cas_workers();
        self.state.lock().unwrap().store_small = Some(small);
        super::content::track_cache(&self.state);
        self.local_cas = Some(LocalCasScope {
            budget,
            workers,
            access,
        });
        Ok(self)
    }

    // Called only after a public constructor's completed fixed-SID JSON
    // manifest walk. Raw metadata builders cannot mint this online binding.
    fn with_online_paths(self) -> std::result::Result<Self, SnapshotError> {
        let reader = self.reader.as_ref().ok_or_else(|| {
            SnapshotError::new(
                SnapshotErrorCode::Internal,
                "online manifest needs a reader",
            )
        })?;
        if reader.capabilities().features.metadata_pages {
            return Err(SnapshotError::new(
                SnapshotErrorCode::Internal,
                "metadata-pages readers require the real fixed-root owner path",
            ));
        }
        reader.local_lease_status()?;
        let cache = OnlineFuseCache::new(reader)?;
        let mut state = self.state.lock().unwrap();
        for node in state.nodes.values_mut() {
            if let Node::File(file) = node {
                file.online_file = Some(OnlineSnapshotFile::from_manifest_file(
                    reader,
                    SnapshotFile {
                        rel_path: file.rel_path.clone(),
                        fs_kind: file.fs_kind.clone(),
                        size: file.size,
                        content_digest: file.content_digest.clone(),
                    },
                )?);
            }
        }
        reader.local_lease_status()?;
        state.online = Some(cache);
        drop(state);
        Ok(self)
    }

    #[cfg(test)]
    pub(super) fn online_file_for_test(&self, inode: Inode) -> Option<Arc<OnlineSnapshotFile>> {
        match self.state.lock().unwrap().nodes.get(&inode) {
            Some(Node::File(file)) => file.online_file.clone(),
            _ => None,
        }
    }

    /// Lazy mount: the tree starts at the scope root's verified page tree,
    /// and child directory pages are fetched on first
    /// readdir/lookup. File content materializes on open through the existing
    /// per-file paths (memory -> CAS -> OBJECT -> chunk ranges). The view is
    /// fixed, so lazily created inodes never go stale.
    pub async fn from_reader_lazy(
        reader: SnapshotReader,
        store: Option<Arc<DurableStore>>,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        Self::from_reader_lazy_with_limits(reader, store, MetadataProofLimits::default()).await
    }

    /// Same fixed lazy view, with explicit local namespace-proof bounds.
    pub async fn from_reader_lazy_with_limits(
        reader: SnapshotReader,
        store: Option<Arc<DurableStore>>,
        metadata_limits: MetadataProofLimits,
    ) -> std::result::Result<Self, SnapshotError> {
        Self::from_reader_lazy_with_limits_inner(reader, store, metadata_limits, true).await
    }

    /// Build a lazy view without proving the root page during admission.
    ///
    /// A v3 workspace only needs the immutable metadata root identity before
    /// exposing its mount. The root page is still fully verified when the
    /// kernel first asks for lookup/readdir/opendir, but deferring that proof
    /// keeps workspace creation independent of the size of the root directory.
    pub(crate) async fn from_reader_lazy_deferred(
        reader: SnapshotReader,
        store: Option<Arc<DurableStore>>,
        metadata_limits: MetadataProofLimits,
    ) -> std::result::Result<Self, SnapshotError> {
        Self::from_reader_lazy_with_limits_inner(reader, store, metadata_limits, false).await
    }

    async fn from_reader_lazy_with_limits_inner(
        reader: SnapshotReader,
        store: Option<Arc<DurableStore>>,
        metadata_limits: MetadataProofLimits,
        eager_root: bool,
    ) -> std::result::Result<Self, SnapshotError> {
        if metadata_limits.max_directory_pages == 0
            || metadata_limits.max_directory_entries == 0
            || metadata_limits.max_cached_nodes == 0
        {
            return Err(SnapshotError::new(
                SnapshotErrorCode::InvalidRequest,
                "metadata proof bounds must be nonzero",
            ));
        }
        if let Some(store) = &store {
            store.bind_reader(&reader)?;
        }
        let scope_pages = match &store {
            Some(store) if store.workspace_binding()?.is_some() => {
                let scope = store.content_dir().parent().ok_or_else(|| {
                    SnapshotError::new(
                        SnapshotErrorCode::Internal,
                        "workspace metadata cache has no scope",
                    )
                })?;
                reader.authorized_context().bind_scope_cache(scope)?;
                Some(ScopeCache::open(scope)?)
            }
            _ => None,
        };
        let root_page_id = reader.descriptor().metadata_root.clone();
        let root_membership = ProvenSnapshotDirectory::scope_root(&reader);
        let (store_small, store_ranges) = stored_caches(Some(&reader), store.as_ref())?;
        let mut state = State {
            next_inode: ROOT_INODE,
            nodes: HashMap::new(),
            owned: owned_cache(Some(&reader), store.as_ref())?,
            online: None,
            store_small,
            store_ranges,
            lazy: true,
            namespace_scope: Some(reader.descriptor().scope.clone()),
        };
        state.nodes.insert(
            ROOT_INODE,
            Node::directory(DirNode {
                path: String::new(),
                children: FixedDirectoryIndex::default(),
                parent: ROOT_INODE,
                loaded: false,
                page_id: Some(root_page_id.clone()),
                membership: Some(root_membership),
            }),
        );
        let shared_objects = scope_pages
            .as_ref()
            .filter(|_| reader.capabilities().features.objects)
            .and_then(|scope| SharedObjects::join(scope, &reader));
        let view = Mst2Fuse {
            shared_objects,
            read_profile: None,
            reader: Some(reader),
            store,
            scope_pages,
            async_hints: false,
            local_cas: None,
            state: state.mounted(),
            metadata_limits,
            directory_loads: Arc::new(StdMutex::new(HashMap::new())),
        };
        if eager_root {
            view.ensure_dir_loaded(ROOT_INODE).await?;
        }
        Ok(view)
    }

    /// Fetch one directory's MTP2 page tree (the root page plus, for wide
    /// directories, the branch pages the root commits to) and create its
    /// child inodes. The page ids come from the parent entry and the branch
    /// children themselves, so every fetch is bound to what the fixed view
    /// committed to.
    async fn ensure_dir_loaded(
        &self,
        inode: Inode,
    ) -> std::result::Result<(), crate::snapshot::SnapshotError> {
        self.check_metadata_lease()?;
        let (gate, owner) = {
            let state = self.state.lock().unwrap();
            if !matches!(state.nodes.get(&inode), Some(Node::Dir(d)) if !d.loaded) {
                return Ok(());
            }
            let mut loads = self.directory_loads.lock().unwrap();
            if let Some(gate) = loads.get(&inode) {
                (gate.clone(), false)
            } else {
                let gate = Arc::new(DirectoryLoadGate::new());
                loads.insert(inode, gate.clone());
                (gate, true)
            }
        };
        let result = if owner {
            let mut owner_guard =
                DirectoryLoadOwner::new(inode, gate.clone(), self.directory_loads.clone());
            let result = self.load_directory(inode).await;
            owner_guard.finish(result.clone());
            result
        } else {
            gate.wait().await
        };
        self.check_metadata_lease()?;
        result
    }

    // Recorded nodes remain usable by a paused local upper scan. Loading a
    // missing directory still requires the existing live lease at both ends.
    async fn load_directory(
        &self,
        inode: Inode,
    ) -> std::result::Result<(), crate::snapshot::SnapshotError> {
        let (path, page_id, membership) = {
            let state = self.state.lock().unwrap();
            match state.nodes.get(&inode) {
                Some(Node::Dir(d)) if !d.loaded => {
                    (d.path.clone(), d.page_id.clone(), d.membership.clone())
                }
                _ => {
                    if let Some(profile) = &self.read_profile {
                        profile.add(Metric::DirectoryLoadSkipped, 1);
                    }
                    return Ok(());
                } // loaded, or not a lazily-fetchable dir
            }
        };
        let _phase = phase(self.read_profile.as_ref(), Phase::DirectoryLoad);
        if let Some(profile) = &self.read_profile {
            profile.add(Metric::DirectoryLoad, 1);
        }
        let reader = self.reader.as_ref().ok_or_else(|| {
            crate::snapshot::SnapshotError::new(
                crate::snapshot::SnapshotErrorCode::Internal,
                "lazy mount requires a live reader",
            )
        })?;
        let page_id = page_id.ok_or_else(|| {
            crate::snapshot::SnapshotError::new(
                crate::snapshot::SnapshotErrorCode::Internal,
                "directory page id missing",
            )
        })?;
        let membership = membership.ok_or_else(|| {
            SnapshotError::new(
                SnapshotErrorCode::IntegrityError,
                "lazy directory proof missing",
            )
        })?;
        if membership.path() != path || membership.root() != page_id {
            return Err(SnapshotError::new(
                SnapshotErrorCode::IntegrityError,
                "lazy directory differs from its fixed-root membership",
            ));
        }
        membership.validate(reader)?;
        reader.ensure_lease().await?;
        let sid = reader.snapshot_id().to_string();
        let dir_path = format!("/{path}");

        reader.authorized_context().validate_relative_path(&path)?;
        // Fetch only this directory's radix dependencies. Hashes alone do
        // not certify namespace absence: the complete canonical partition
        // and every child's actual count are proved before publishing nodes.
        // Best-effort subdirectory learning can stay in volatile storage
        // when multiple lazy views share a fixed authorized root. Root
        // discovery, ordinary single mounts and durable pins are unchanged.
        let hints = self
            .shared_objects
            .as_ref()
            .filter(|pool| self.async_hints && !path.is_empty() && Arc::strong_count(pool) > 1);
        let mut proof_pages = BTreeMap::new();
        let mut wire_page_ids = HashSet::new();
        let mut directory_miss = None;
        let mut shared_pages = None;
        let mut routes: VecDeque<(Vec<u8>, String)> =
            VecDeque::from([(Vec::new(), page_id.clone())]);
        let mut route_ids = HashMap::new();
        let mut seen = HashSet::new();
        seen.insert(page_id.clone());
        while !routes.is_empty() {
            let take = routes
                .len()
                .min(64)
                .min(reader.client.metadata_item_limit());
            let batch: Vec<(Vec<u8>, String)> = routes.drain(..take).collect();
            for (route, expected) in &batch {
                route_ids.insert(route.clone(), expected.clone());
            }
            let items: Vec<crate::snapshot::frames::MetadataPageItem> = batch
                .iter()
                .map(
                    |(route, expected)| crate::snapshot::frames::MetadataPageItem {
                        directory_path: dir_path.clone(),
                        route: route.clone(),
                        expected_digest: Some(expected.clone()),
                    },
                )
                .collect();
            reader.ensure_lease().await?;
            let mut pages = Vec::new();
            let mut missing = Vec::new();
            for item in items {
                let expected = item.expected_digest.as_ref().expect("fixed page digest");
                if let Some(cache) = &self.scope_pages {
                    // Preserve error semantics of actual disk reads. Both
                    // sources must still pass full path and canonical checks.
                    let probe = || -> std::result::Result<_, SnapshotError> {
                        let disk = cache.read_page_verified_bounded(expected)?;
                        if let (None, Some(pool)) = (&disk, hints) {
                            return Ok(pool.hint(&crate::snapshot::frames::parse_digest(expected)?));
                        }
                        Ok(disk)
                    };
                    let mut cached = probe()?;
                    if cached.is_none() && item.route.is_empty() {
                        (directory_miss, shared_pages) =
                            super::directory_miss::DirectoryMiss::join(
                                cache.dir(),
                                crate::snapshot::frames::parse_digest(expected)?,
                            )
                            .await;
                        reader.ensure_lease().await?;
                        // A writer may have finished just before registration.
                        // Never use another workspace's decoded tree or lease.
                        cached = probe()?;
                    }
                    // Shared bytes take the same digest, route, canonical
                    // partition and fixed-root checks as network responses.
                    if cached.is_none() {
                        cached = shared_pages
                            .as_ref()
                            .and_then(|hints| hints.pages.get(expected))
                            .cloned();
                    }
                    if let Some(bytes) = cached {
                        if let Some(profile) = &self.read_profile {
                            profile.add(Metric::MetadataLocalPages, 1);
                        }
                        pages.push((crate::snapshot::frames::parse_digest(expected)?, bytes));
                        continue;
                    }
                }
                missing.push(item);
            }
            if !missing.is_empty() {
                wire_page_ids.extend(
                    missing
                        .iter()
                        .filter_map(|item| item.expected_digest.clone()),
                );
                let wire = reader
                    .client
                    .metadata_pages(&sid, &missing, reader.encoding_hint())
                    .await?;
                if let Some(profile) = &self.read_profile {
                    profile.add(Metric::MetadataWirePages, wire.len() as u64);
                }
                pages.extend(wire);
            }
            let mut allowed = HashSet::new();
            for (route, _) in &batch {
                for depth in 0..=route.len() {
                    if let Some(id) = route_ids.get(&route[..depth]) {
                        allowed.insert(id.clone());
                    }
                }
            }
            for (pid, bytes) in pages {
                let id = format!("sha256:{}", crate::snapshot::frames::hex32(&pid));
                if !allowed.contains(&id) || mst2_codec::metapage::page_id(&bytes) != pid {
                    return Err(SnapshotError::new(
                        SnapshotErrorCode::DigestMismatch,
                        "lazy directory returned an uncommitted or corrupt radix page",
                    ));
                }
                proof_pages.insert(id, bytes);
            }
            for (route, expected) in &batch {
                let bytes = proof_pages.get(expected).ok_or_else(|| {
                    SnapshotError::new(
                        SnapshotErrorCode::DigestMismatch,
                        "lazy page walk did not return an expected page",
                    )
                })?;
                let page = crate::snapshot::closure::decode_page(bytes)?;
                match &page {
                    mst2_codec::metapage::Page::Leaf { .. } => {}
                    mst2_codec::metapage::Page::Branch { children, .. } => {
                        for c in children {
                            let mut next = route.clone();
                            next.push(c.label);
                            if next.len() > mst2_codec::metapage::MAX_DEPTH {
                                return Err(SnapshotError::new(
                                    SnapshotErrorCode::LimitExceeded,
                                    "metadata radix depth exceeds 255",
                                ));
                            }
                            let child_id = format!(
                                "sha256:{}",
                                crate::snapshot::frames::hex32(&c.child_page_id)
                            );
                            if seen.insert(child_id.clone()) {
                                if seen.len() > self.metadata_limits.max_directory_pages {
                                    return Err(SnapshotError::new(
                                        SnapshotErrorCode::ProofBudgetExceeded,
                                        "lazy directory radix page budget exceeded",
                                    ));
                                }
                                routes.push_back((next, child_id));
                            }
                        }
                    }
                }
            }
        }

        drop(shared_pages);
        let all_entries = membership
            .verify(
                reader,
                &proof_pages,
                self.metadata_limits.max_directory_entries,
            )
            .await?;

        // Only the complete canonical directory proof authenticates these
        // hints. Move wire payloads into their actual blocking IO owner;
        // cancellation cannot release its store, fence or write admission.
        if let (Some(cache), Some(store)) = (&self.scope_pages, &self.store) {
            let mut learned = proof_pages
                .into_iter()
                .filter(|(id, _)| wire_page_ids.contains(id))
                .collect::<BTreeMap<_, _>>();
            if let Some(pool) = hints.filter(|_| !learned.is_empty()) {
                reader.ensure_lease().await?;
                learned.retain(|id, bytes| !pool.remember(id, bytes));
            }
            if !learned.is_empty() {
                reader.ensure_lease().await?;
                match (admit_page_learning(reader, learned), directory_miss.take()) {
                    // Preserve root discovery and single-mount learning.
                    // For overlapping subdirectory lookups, hand off the
                    // already charged hints directly instead of synchronously
                    // writing every radix page to disk.
                    (Ok(learned), Some(miss)) if !path.is_empty() && miss.has_waiters() => {
                        miss.share(learned.hints);
                    }
                    (Ok(learned), writer) => {
                        let scope = cache.dir().to_path_buf();
                        let store = store.clone();
                        let publish = async move {
                            let result = super::stage::trace_blocking(
                                "lazy_metadata_page_learning",
                                move || {
                                    // Move the whole owner, not just its pages via
                                    // a Rust 2021 disjoint closure-field capture.
                                    // Keep a racing mount behind the *actual* writer,
                                    // even after the requesting lookup has returned.
                                    let _writer = writer;
                                    let owned_pages = learned;
                                    let _cache_io =
                                        super::cache_retention::io_guard(store.content_dir())?;
                                    let cache = ScopeCache::open(scope)?;
                                    // Wide directories can have many radix pages. Keep
                                    // the admitted payload alive, batch only references.
                                    let mut batch =
                                        Vec::with_capacity(owned_pages.hints.pages.len().min(64));
                                    for (id, bytes) in &owned_pages.hints.pages {
                                        batch.push((
                                            crate::snapshot::frames::parse_digest(id)?,
                                            bytes.as_slice(),
                                        ));
                                        if batch.len() == 64 {
                                            cache.put_verified_pages(&batch)?;
                                            batch.clear();
                                        }
                                    }
                                    cache.put_verified_pages(&batch)?;
                                    Ok::<_, SnapshotError>(())
                                },
                            )
                            .await;
                            // Hints grant no authority or completeness. A capacity
                            // or publication failure cannot invalidate the view.
                            if !matches!(&result, Ok(Ok(()))) {
                                tracing::debug!(?result, "lazy metadata page learning deferred");
                            }
                        };
                        // Never detach proof, lease checks or root discovery. Both
                        // process-wide permits and payload credits were acquired
                        // before scheduling, so there is no unbounded write queue.
                        if self.async_hints && !path.is_empty() {
                            tokio::spawn(publish);
                        } else {
                            publish.await;
                        }
                    }
                    (Err(error), _) => {
                        // Never queue an uncharged large payload behind busy
                        // workers. A later cold lookup may learn these hints.
                        tracing::debug!(?error, "lazy metadata page learning skipped");
                    }
                }
            }
        }

        drop(directory_miss);
        // Local hints retain the same live fixed-view authority as wire pages.
        reader.ensure_lease().await?;
        let mut state = self.state.lock().unwrap();
        if matches!(state.nodes.get(&inode), Some(Node::Dir(d)) if d.loaded) {
            return Ok(());
        }
        if state
            .nodes
            .len()
            .checked_add(all_entries.entries().len())
            .is_none_or(|count| count > self.metadata_limits.max_cached_nodes)
        {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ProofBudgetExceeded,
                "lazy namespace node budget exceeded",
            ));
        }
        Self::apply_page_entries(
            &mut state,
            inode,
            &path,
            &all_entries,
            hints.map(Arc::as_ref),
        )?;
        if let Node::Dir(d) = state.nodes.get_mut(&inode).expect("inode exists") {
            d.children.seal();
            d.loaded = true;
        }
        Ok(())
    }

    fn apply_page_entries(
        state: &mut State,
        parent_inode: Inode,
        parent_path: &str,
        entries: &ProvenDirectoryEntries,
        shared: Option<&SharedObjects>,
    ) -> std::result::Result<(), crate::snapshot::SnapshotError> {
        for (index, e) in entries.entries().iter().enumerate() {
            let name = std::str::from_utf8(&e.name)
                .map_err(|_| {
                    crate::snapshot::SnapshotError::new(
                        crate::snapshot::SnapshotErrorCode::Internal,
                        "non-utf8 entry name in MTP2 page",
                    )
                })?
                .to_string();
            if let Some(existing) = state
                .nodes
                .get(&parent_inode)
                .and_then(|n| match n {
                    Node::Dir(d) => d.children.get(&name),
                    _ => None,
                })
                .cloned()
            {
                let _ = existing;
                continue; // already created (e.g. concurrent load)
            }
            let inode = state.next_inode + 1;
            state.next_inode = inode;
            let node = match e.kind {
                mst2_codec::metapage::EntryKind::Directory => Node::directory(DirNode {
                    path: if parent_path.is_empty() {
                        name.clone()
                    } else {
                        format!("{parent_path}/{name}")
                    },
                    children: FixedDirectoryIndex::default(),
                    parent: parent_inode,
                    loaded: false,
                    page_id: Some(format!(
                        "sha256:{}",
                        crate::snapshot::frames::hex32(&e.child_root)
                    )),
                    membership: Some(entries.directory(index)?),
                }),
                _ => {
                    let mut proven = entries.file(index)?;
                    if let Some(pool) = shared {
                        pool.share_file(&mut proven);
                    }
                    Node::File(FileNode {
                        file: proven.shared_file(),
                        proven: Some(proven),
                        online_file: None,
                    })
                }
            };
            state.nodes.insert(inode, node);
            if let Some(Node::Dir(d)) = state.nodes.get_mut(&parent_inode) {
                d.children.insert(name, inode)?;
            }
        }
        Ok(())
    }

    /// Ensure a directory's children exist before lookup/readdir. No-op for
    /// eager mounts and already-loaded directories.
    async fn ensure_loaded(&self, inode: Inode) -> Result<()> {
        self.check_metadata_lease().map_err(io_err)?;
        let need = {
            let state = self.state.lock().unwrap();
            state.lazy
                && match state.nodes.get(&inode) {
                    Some(Node::Dir(d)) => !d.loaded,
                    _ => false,
                }
        };
        let result = if need {
            self.ensure_dir_loaded(inode).await.map_err(|error| {
                if self.store_reader().is_some() {
                    io_err(error)
                } else {
                    Errno::from(libc::EIO)
                }
            })
        } else {
            if let Some(profile) = &self.read_profile {
                profile.add(Metric::DirectoryLoadSkipped, 1);
            }
            Ok(())
        };
        self.check_metadata_lease().map_err(io_err)?;
        result
    }

    pub(crate) fn build(
        reader: Option<SnapshotReader>,
        store: Option<Arc<DurableStore>>,
        manifest: Vec<SnapshotFile>,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        let mut state = State {
            next_inode: ROOT_INODE,
            nodes: HashMap::new(),
            owned: owned_cache(reader.as_ref(), store.as_ref())?,
            online: None,
            store_small: None,
            store_ranges: None,
            lazy: false,
            namespace_scope: None,
        };
        state.nodes.insert(
            ROOT_INODE,
            Node::directory(DirNode {
                path: String::new(),
                children: FixedDirectoryIndex::default(),
                parent: ROOT_INODE,
                loaded: true,
                page_id: None,
                membership: None,
            }),
        );
        for f in manifest {
            let parts: Vec<&str> = f.rel_path.split('/').filter(|s| !s.is_empty()).collect();
            let mut parent = ROOT_INODE;
            for (depth, part) in parts.iter().enumerate() {
                let is_file = depth + 1 == parts.len();
                parent = ensure_child(
                    &mut state,
                    parent,
                    part,
                    is_file,
                    if is_file { Some(&f) } else { None },
                )?;
            }
        }
        seal_directory_indices(&mut state);
        Ok(Mst2Fuse {
            read_profile: None,
            reader,
            store,
            scope_pages: None,
            async_hints: false,
            shared_objects: None,
            local_cas: None,
            state: state.mounted(),
            metadata_limits: MetadataProofLimits::default(),
            directory_loads: Arc::new(StdMutex::new(HashMap::new())),
        })
    }

    fn build_snapshot_closure(
        reader: Option<SnapshotReader>,
        store: Option<Arc<DurableStore>>,
        closure: &ValidatedSnapshotClosure,
    ) -> std::result::Result<Self, crate::snapshot::SnapshotError> {
        use crate::snapshot::{SnapshotError, SnapshotErrorCode};

        let invalid =
            |message: String| SnapshotError::new(SnapshotErrorCode::IntegrityError, message);
        let (store_small, store_ranges) = stored_caches(reader.as_ref(), store.as_ref())?;
        let mut state = State {
            next_inode: ROOT_INODE,
            nodes: HashMap::new(),
            owned: owned_cache(reader.as_ref(), store.as_ref())?,
            online: None,
            store_small,
            store_ranges,
            lazy: false,
            namespace_scope: Some(closure.descriptor().scope.clone()),
        };
        let mut directories: Vec<_> = closure.directories().iter().collect();
        directories.sort_by(|a, b| a.rel_path.cmp(&b.rel_path));
        let mut directory_inodes: HashMap<&str, u64> = HashMap::new();
        for directory in directories {
            let path = directory.rel_path.as_str();
            if directory_inodes.contains_key(path) {
                return Err(invalid(format!("duplicate snapshot directory {path:?}")));
            }
            let (inode, parent, name) = if path.is_empty() {
                (ROOT_INODE, ROOT_INODE, "")
            } else {
                let (parent_path, name) = path.rsplit_once('/').unwrap_or(("", path));
                let parent = *directory_inodes.get(parent_path).ok_or_else(|| {
                    invalid(format!("snapshot directory parent {parent_path:?} missing"))
                })?;
                state.next_inode += 1;
                (state.next_inode, parent, name)
            };
            state.nodes.insert(
                inode,
                Node::directory(DirNode {
                    path: path.to_string(),
                    children: FixedDirectoryIndex::default(),
                    parent,
                    loaded: true,
                    page_id: Some(directory.directory_root.clone()),
                    membership: None,
                }),
            );
            if !path.is_empty() {
                let Some(Node::Dir(parent_dir)) = state.nodes.get_mut(&parent) else {
                    return Err(invalid(format!("snapshot parent inode {parent} missing")));
                };
                if parent_dir
                    .children
                    .insert(name.to_string(), inode)?
                    .is_some()
                {
                    return Err(invalid(format!("duplicate snapshot entry {path:?}")));
                }
            }
            directory_inodes.insert(path, inode);
        }
        if !directory_inodes.contains_key("") {
            return Err(invalid("snapshot root directory missing".to_string()));
        }
        for file in closure.files() {
            let path = file.rel_path.as_str();
            let (parent_path, name) = path.rsplit_once('/').unwrap_or(("", path));
            let parent = *directory_inodes
                .get(parent_path)
                .ok_or_else(|| invalid(format!("snapshot file parent {parent_path:?} missing")))?;
            let Some(Node::Dir(parent_dir)) = state.nodes.get_mut(&parent) else {
                return Err(invalid(format!("snapshot parent inode {parent} missing")));
            };
            if parent_dir.children.contains_key(name) {
                return Err(invalid(format!("duplicate snapshot entry {path:?}")));
            }
            state.next_inode += 1;
            let inode = state.next_inode;
            parent_dir.children.insert(name.to_string(), inode)?;
            state.nodes.insert(
                inode,
                Node::File(FileNode {
                    file: Arc::new(file.clone()),
                    proven: None,
                    online_file: None,
                }),
            );
        }
        seal_directory_indices(&mut state);
        Ok(Mst2Fuse {
            read_profile: None,
            reader,
            store,
            scope_pages: None,
            async_hints: false,
            shared_objects: None,
            local_cas: None,
            state: state.mounted(),
            metadata_limits: MetadataProofLimits::default(),
            directory_loads: Arc::new(StdMutex::new(HashMap::new())),
        })
    }

    /// The snapshot this mount is pinned to, when resolved from a live view.
    pub fn snapshot_id(&self) -> Option<&str> {
        self.reader.as_ref().map(|r| r.snapshot_id())
    }

    /// One directory listing from `offset` on, in the offset convention both
    /// `readdir` and `readdirplus` use: entry `n` carries the offset of entry
    /// `n + 1`, so the kernel resumes without duplicates.
    fn listing(&self, inode: Inode, offset: i64) -> Result<DirectoryListing> {
        let state = self.state.lock().unwrap();
        let d = match state.nodes.get(&inode) {
            Some(Node::Dir(d)) => d,
            _ => return Err(Errno::from(libc::ENOTDIR)),
        };
        let entries = d.children.snapshot().map_err(io_err)?;
        let next = usize::try_from(offset.max(0)).unwrap_or(usize::MAX);
        Ok(DirectoryListing {
            next: next.min(entries.len() + 2),
            entries,
            inode,
            parent: d.parent,
        })
    }

    fn record_directory_reply(&self, entry: &ListEntry) {
        if let Some(profile) = &self.read_profile {
            profile.add(Metric::DirectoryReplyEntriesBuilt, 1);
            profile.add(Metric::DirectoryReplyNameBytes, entry.name.len() as u64);
        }
    }

    async fn read_local(
        &self,
        scope: &LocalCasScope,
        node: &FileNode,
        offset: u64,
        requested: u64,
    ) -> Result<ReplyData> {
        if node.fs_kind == "symlink" && !(1..=4095).contains(&node.size) {
            return Err(Errno::from(libc::EIO));
        }
        if requested == 0 || offset >= node.size {
            return Ok(ReplyData { data: Bytes::new() });
        }
        let wanted = requested.min(node.size - offset);
        if node.size <= crate::snapshot::OBJECT_CAP {
            return self.read_local_small(scope, node, offset, wanted).await;
        }
        self.read_local_range(scope, node, offset, wanted).await
    }

    async fn read_local_small(
        &self,
        scope: &LocalCasScope,
        node: &FileNode,
        offset: u64,
        wanted: u64,
    ) -> Result<ReplyData> {
        let key = ContentKey::new(&node.content_digest, node.size).map_err(io_err)?;
        let start = usize::try_from(offset).map_err(|_| Errno::from(libc::EIO))?;
        let stop = usize::try_from(offset + wanted).map_err(|_| Errno::from(libc::EIO))?;
        let admission = ReplyAdmission::reserve(&scope.budget)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        let cache_timer = phase(self.read_profile.as_ref(), Phase::CacheGet);
        let cached = self
            .state
            .lock()
            .unwrap()
            .store_small
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .get_profiled(key, self.read_profile.as_deref());
        drop(cache_timer);
        let fill = cached.is_none().then_some(key);
        let (content, admission) = match cached {
            Some(content) => (content, admission),
            None => {
                let store = self
                    .store
                    .as_ref()
                    .ok_or_else(|| Errno::from(libc::EIO))?
                    .clone();
                let digest = node.content_digest.clone();
                let size = node.size;
                let budget = scope.budget.clone();
                let work_profile = self.read_profile.clone();
                let completion = scope
                    .workers
                    .run_local_fuse(
                        scope.access,
                        admission,
                        RequestMeters {
                            kind: "small_whole",
                            wanted: size,
                        },
                        self.read_profile.clone(),
                        move || {
                            WorkResult::local(
                                Self::read_small_cas(
                                    &store,
                                    &digest,
                                    size,
                                    &budget,
                                    work_profile.as_ref(),
                                ),
                                None,
                            )
                        },
                    )
                    .await
                    .map_err(io_err)?;
                // Preserve the existing small/readlink missing-body errno.
                // A local miss is terminal, never an online fallback.
                let owner = completion
                    .result
                    .map_err(io_err)?
                    .ok_or_else(|| Errno::from(libc::ENOENT))?;
                (StoreContent::Cas(owner), completion.admission)
            }
        };
        if content.len() as u64 != node.size
            || (node.fs_kind == "symlink" && content.as_bytes().contains(&0))
        {
            return Err(Errno::from(libc::EIO));
        }
        self.reply_store_small(admission, content, start, stop, fill)
    }

    // Cache lookup already refreshed recency. Transfer that owner directly
    // on a hit, without re-locking the mount, searching the LRU again or
    // restoring an entry that a concurrent pressure sweep discarded.
    fn reply_store_small(
        &self,
        admission: ReplyAdmission,
        content: StoreContent,
        start: usize,
        stop: usize,
        fill: Option<ContentKey>,
    ) -> Result<ReplyData> {
        let Some(key) = fill else {
            let data = admission
                .store_content(content, start, stop)
                .map_err(io_err)?;
            self.check_metadata_lease().map_err(io_err)?;
            return Ok(ReplyData { data });
        };
        let data = admission
            .store_content(content.clone(), start, stop)
            .map_err(io_err)?;
        let _insert_timer = phase(self.read_profile.as_ref(), Phase::CacheInsert);
        let mut state = self.state.lock().unwrap();
        self.check_metadata_lease().map_err(io_err)?;
        state
            .store_small
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .insert_profiled(key, content, self.read_profile.as_deref())
            .map_err(io_err)?;
        Ok(ReplyData { data })
    }

    async fn read_local_range(
        &self,
        scope: &LocalCasScope,
        node: &FileNode,
        offset: u64,
        wanted: u64,
    ) -> Result<ReplyData> {
        let admission = ReplyAdmission::reserve(&scope.budget)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        let store = self
            .store
            .as_ref()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .clone();
        let digest = node.content_digest.clone();
        let size = node.size;
        let budget = scope.budget.clone();
        let work_profile = self.read_profile.clone();
        let completion = scope
            .workers
            .run_local_fuse(
                scope.access,
                admission,
                RequestMeters {
                    kind: "large_range",
                    wanted,
                },
                self.read_profile.clone(),
                move || {
                    let mut meters = LocalCasRangeMeters::default();
                    let _phase = phase(work_profile.as_ref(), Phase::LargeCas);
                    if let Some(profile) = &work_profile {
                        profile.add(Metric::LargeCasCalls, 1);
                    }
                    let result = VerifiedCasRange::read(
                        &store,
                        &digest,
                        size,
                        offset,
                        wanted,
                        &budget,
                        &mut meters,
                    );
                    WorkResult::local(result, Some(meters))
                },
            )
            .await
            .map_err(io_err)?;
        // A declared local large file with missing backing bytes stays EIO.
        let owner = completion
            .result
            .map_err(io_err)?
            .ok_or_else(|| Errno::from(libc::EIO))?;
        if owner.len() as u64 != wanted {
            return Err(Errno::from(libc::EIO));
        }
        Ok(ReplyData {
            data: completion.admission.cas_range(owner).map_err(io_err)?,
        })
    }

    fn owned_reader(&self) -> Option<&SnapshotReader> {
        self.reader
            .as_ref()
            .filter(|reader| self.store.is_none() && reader.capabilities().features.metadata_pages)
    }

    async fn online_node(
        reader: &SnapshotReader,
        node: &FileNode,
    ) -> Result<Arc<OnlineSnapshotFile>> {
        let file = node
            .online_file
            .as_ref()
            .ok_or_else(|| Errno::from(libc::EIO))?;
        let fixed = file.file();
        if fixed.rel_path != node.rel_path
            || fixed.fs_kind != node.fs_kind
            || fixed.size != node.size
            || fixed.content_digest != node.content_digest
        {
            return Err(Errno::from(libc::EIO));
        }
        file.validate(reader).await.map_err(io_err)?;
        Ok(file.clone())
    }

    async fn read_online(
        &self,
        reader: &SnapshotReader,
        inode: Inode,
        node: &FileNode,
        offset: u64,
        requested: u64,
    ) -> Result<ReplyData> {
        let file = Self::online_node(reader, node).await?;
        if node.fs_kind == "symlink" && !(1..=4095).contains(&node.size) {
            return Err(Errno::from(libc::EIO));
        }
        if requested == 0 || offset >= node.size {
            file.validate(reader).await.map_err(io_err)?;
            return Ok(ReplyData { data: Bytes::new() });
        }
        let wanted = requested.min(node.size - offset);
        let admission = ReplyAdmission::new(reader)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        if node.size <= crate::snapshot::OBJECT_CAP {
            return self
                .read_online_small(reader, inode, node, file, offset, wanted, admission)
                .await;
        }
        self.read_online_range(reader, inode, node, file, offset, wanted, admission)
            .await
    }

    #[allow(clippy::too_many_arguments)]
    async fn read_online_small(
        &self,
        reader: &SnapshotReader,
        inode: Inode,
        node: &FileNode,
        file: Arc<OnlineSnapshotFile>,
        offset: u64,
        wanted: u64,
        admission: ReplyAdmission,
    ) -> Result<ReplyData> {
        let (cached, workers, coordinator) = {
            let mut state = self.state.lock().unwrap();
            let cache = state
                .online
                .as_mut()
                .ok_or_else(|| Errno::from(libc::EIO))?;
            (
                cache.contents.get(inode),
                cache.workers.clone(),
                cache.coordinator.clone(),
            )
        };
        let (content, admission) = match cached {
            Some(entry) => (entry.content, admission),
            None => {
                let (local, admission) = match &self.store {
                    Some(store) => {
                        let store = store.clone();
                        let digest = node.content_digest.clone();
                        let size = node.size;
                        let budget = reader.content_scope.clone();
                        let work_profile = self.read_profile.clone();
                        let completion = workers
                            .run_fuse(
                                reader.clone(),
                                admission,
                                RequestMeters {
                                    kind: "small_whole",
                                    wanted: size,
                                },
                                self.read_profile.clone(),
                                move || {
                                    WorkResult::local(
                                        Self::read_small_cas(
                                            &store,
                                            &digest,
                                            size,
                                            &budget,
                                            work_profile.as_ref(),
                                        ),
                                        None,
                                    )
                                },
                            )
                            .await
                            .map_err(io_err)?;
                        (completion.result.map_err(io_err)?, completion.admission)
                    }
                    None => (None, admission),
                };
                file.validate(reader).await.map_err(io_err)?;
                let content = match local {
                    Some(owner) => StoreContent::Cas(owner),
                    None => StoreContent::Wire(
                        coordinator
                            .fetch_owned(
                                file.file().clone(),
                                reader.capabilities().features.objects,
                            )
                            .await
                            .map_err(io_err)?,
                    ),
                };
                (content, admission)
            }
        };
        if content.len() as u64 != node.size
            || (node.fs_kind == "symlink" && content.as_bytes().contains(&0))
        {
            return Err(Errno::from(libc::EIO));
        }
        file.validate(reader).await.map_err(io_err)?;
        let start = usize::try_from(offset).map_err(|_| Errno::from(libc::EIO))?;
        let end = usize::try_from(offset + wanted).map_err(|_| Errno::from(libc::EIO))?;
        let data = admission
            .store_content(content.clone(), start, end)
            .map_err(io_err)?;
        let mut state = self.state.lock().unwrap();
        reader.local_lease_status().map_err(io_err)?;
        state
            .online
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .contents
            .insert(OnlineContentEntry { inode, content });
        Ok(ReplyData { data })
    }

    #[allow(clippy::too_many_arguments)]
    async fn read_online_range(
        &self,
        reader: &SnapshotReader,
        inode: Inode,
        node: &FileNode,
        file: Arc<OnlineSnapshotFile>,
        offset: u64,
        wanted: u64,
        admission: ReplyAdmission,
    ) -> Result<ReplyData> {
        let (cached, workers) = {
            let mut state = self.state.lock().unwrap();
            let cache = state
                .online
                .as_mut()
                .ok_or_else(|| Errno::from(libc::EIO))?;
            (cache.ranges.get(inode), cache.workers.clone())
        };
        if cached
            .as_ref()
            .is_some_and(|entry| !Arc::ptr_eq(&entry.file, &file))
        {
            return Err(Errno::from(libc::EIO));
        }
        // Always try real stored CAS before the path-specific wire handle.
        // The primitive returns None only for a verified true missing object.
        let (local, admission) = match &self.store {
            Some(store) => {
                let store = store.clone();
                let digest = node.content_digest.clone();
                let size = node.size;
                let budget = reader.content_scope.clone();
                let work_profile = self.read_profile.clone();
                let completion = workers
                    .run_fuse(
                        reader.clone(),
                        admission,
                        RequestMeters {
                            kind: "large_range",
                            wanted,
                        },
                        self.read_profile.clone(),
                        move || {
                            let mut meters = LocalCasRangeMeters::default();
                            let _phase = phase(work_profile.as_ref(), Phase::LargeCas);
                            if let Some(profile) = &work_profile {
                                profile.add(Metric::LargeCasCalls, 1);
                            }
                            let result = VerifiedCasRange::read(
                                &store,
                                &digest,
                                size,
                                offset,
                                wanted,
                                &budget,
                                &mut meters,
                            );
                            WorkResult::local(result, Some(meters))
                        },
                    )
                    .await
                    .map_err(io_err)?;
                (completion.result.map_err(io_err)?, completion.admission)
            }
            None => (None, admission),
        };
        file.validate(reader).await.map_err(io_err)?;
        if let Some(owner) = local {
            if owner.len() as u64 != wanted {
                return Err(Errno::from(libc::EIO));
            }
            reader.local_lease_status().map_err(io_err)?;
            return Ok(ReplyData {
                data: admission.cas_range(owner).map_err(io_err)?,
            });
        }
        let range = match cached {
            Some(entry) => entry.range,
            None => Arc::new(
                OwnedChunkedFile::open_online_path(reader, file.clone())
                    .await
                    .map_err(io_err)?,
            ),
        };
        let owner = range
            .read_range_owned(offset, wanted)
            .await
            .map_err(io_err)?;
        if owner.len() as u64 != wanted {
            return Err(Errno::from(libc::EIO));
        }
        file.validate(reader).await.map_err(io_err)?;
        let data = admission.range(owner).map_err(io_err)?;
        let mut state = self.state.lock().unwrap();
        reader.local_lease_status().map_err(io_err)?;
        state
            .online
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .ranges
            .insert(OnlineRangeEntry { inode, file, range });
        Ok(ReplyData { data })
    }

    fn store_reader(&self) -> Option<&SnapshotReader> {
        if self.state.lock().unwrap().store_small.is_some() {
            self.reader.as_ref()
        } else {
            None
        }
    }

    fn store_workers(&self) -> Result<Arc<CasReadScope>> {
        self.state
            .lock()
            .unwrap()
            .store_ranges
            .as_ref()
            .map(|cache| cache.workers.clone())
            .ok_or_else(|| Errno::from(libc::EIO))
    }

    // This observes the current local grant and any latched terminal failure;
    // it is not a fresh remote authorization decision or a metadata fetch.
    fn check_metadata_lease(&self) -> std::result::Result<(), SnapshotError> {
        match self.reader.as_ref() {
            Some(reader) => reader.local_lease_status(),
            None => Ok(()),
        }
    }

    /// Each logical path proves its own fixed membership before sharing bytes.
    /// A CAS miss alone may reach the existing sized, accounted transport.
    async fn read_store_small(
        &self,
        reader: &SnapshotReader,
        node: &FileNode,
        offset: u64,
        requested: u64,
    ) -> Result<ReplyData> {
        let proven = self.proven_node(reader, node, None).await?;
        if requested == 0 || offset >= node.size {
            self.validate_proven(&proven, reader).await?;
            return Ok(ReplyData { data: Bytes::new() });
        }
        let key = ContentKey::new(&node.content_digest, node.size).map_err(io_err)?;
        let end = offset.saturating_add(requested).min(node.size);
        let start = usize::try_from(offset).map_err(|_| Errno::from(libc::EIO))?;
        let stop = usize::try_from(end).map_err(|_| Errno::from(libc::EIO))?;
        let admission = ReplyAdmission::new(reader)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        let cache_timer = phase(self.read_profile.as_ref(), Phase::CacheGet);
        let cached = self
            .state
            .lock()
            .unwrap()
            .store_small
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .get_profiled(key, self.read_profile.as_deref());
        drop(cache_timer);
        let fill = cached.is_none().then_some(key);
        let (content, admission) = match cached {
            Some(content) => (content, admission),
            None => {
                let store = self
                    .store
                    .as_ref()
                    .ok_or_else(|| Errno::from(libc::EIO))?
                    .clone();
                let digest = node.content_digest.clone();
                let size = node.size;
                let budget = reader.content_scope.clone();
                let work_profile = self.read_profile.clone();
                let completion = self
                    .store_workers()?
                    .run_fuse(
                        reader.clone(),
                        admission,
                        RequestMeters {
                            kind: "small_whole",
                            wanted: size,
                        },
                        self.read_profile.clone(),
                        move || {
                            WorkResult::local(
                                Self::read_small_cas(
                                    &store,
                                    &digest,
                                    size,
                                    &budget,
                                    work_profile.as_ref(),
                                ),
                                None,
                            )
                        },
                    )
                    .await
                    .map_err(io_err)?;
                let local = completion.result.map_err(io_err)?;
                // The queue and local read may outlive the original lease.
                self.validate_proven(&proven, reader).await?;
                let content = match local {
                    Some(content) => StoreContent::Cas(content),
                    None => {
                        let shared = self.shared_objects.as_ref().filter(|pool| {
                            node.fs_kind == "regular" && Arc::strong_count(pool) > 1
                        });
                        let body = match shared {
                            Some(pool) => pool.fetch(key, reader, &proven).await,
                            None => {
                                fetch_wire(reader, &proven, reader.capabilities().features.objects)
                                    .await
                            }
                        };
                        StoreContent::Wire(body.map_err(io_err)?)
                    }
                };
                (content, completion.admission)
            }
        };
        if content.len() as u64 != node.size
            || (node.fs_kind == "symlink"
                && (!(1..=4095).contains(&content.len()) || content.as_bytes().contains(&0)))
        {
            return Err(Errno::from(libc::EIO));
        }
        self.validate_proven(&proven, reader).await?;
        self.reply_store_small(admission, content, start, stop, fill)
    }

    /// Every metadata-pages stored read uses actual fixed-root membership.
    /// CAS errors are terminal; only a true missing object permits wire I/O.
    async fn read_store_large(
        &self,
        reader: &SnapshotReader,
        inode: Inode,
        node: &FileNode,
        offset: u64,
        requested: u64,
    ) -> Result<ReplyData> {
        let cached = self
            .state
            .lock()
            .unwrap()
            .store_ranges
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .ranges
            .get(inode);
        let proven = self
            .proven_node(
                reader,
                node,
                cached.as_ref().map(|entry| entry.proven.clone()),
            )
            .await?;
        if requested == 0 || offset >= node.size {
            self.validate_proven(&proven, reader).await?;
            return Ok(ReplyData { data: Bytes::new() });
        }
        let wanted = requested.min(node.size - offset);
        let admission = ReplyAdmission::new(reader)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        let store = self
            .store
            .as_ref()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .clone();
        let digest = node.content_digest.clone();
        let size = node.size;
        let budget = reader.content_scope.clone();
        let work_profile = self.read_profile.clone();
        // Always prefer local CAS, including when a wire handle is cached.
        // Only the primitive's safe-open NotFound permits wire fallback.
        let completion = self
            .store_workers()?
            .run_fuse(
                reader.clone(),
                admission,
                RequestMeters {
                    kind: "large_range",
                    wanted,
                },
                self.read_profile.clone(),
                move || {
                    let mut meters = LocalCasRangeMeters::default();
                    let _phase = phase(work_profile.as_ref(), Phase::LargeCas);
                    if let Some(profile) = &work_profile {
                        profile.add(Metric::LargeCasCalls, 1);
                    }
                    let result = VerifiedCasRange::read(
                        &store,
                        &digest,
                        size,
                        offset,
                        wanted,
                        &budget,
                        &mut meters,
                    );
                    WorkResult::local(result, Some(meters))
                },
            )
            .await
            .map_err(io_err)?;
        let local = completion.result.map_err(io_err)?;
        self.validate_proven(&proven, reader).await?;
        let admission = completion.admission;
        if let Some(owner) = local {
            if owner.len() as u64 != wanted {
                return Err(Errno::from(libc::EIO));
            }
            reader.local_lease_status().map_err(io_err)?;
            return Ok(ReplyData {
                data: admission.cas_range(owner).map_err(io_err)?,
            });
        }
        let range = match cached {
            Some(entry) => entry.range,
            None => Arc::new(
                OwnedChunkedFile::open_proven(reader, proven.clone())
                    .await
                    .map_err(io_err)?,
            ),
        };
        let owner = range
            .read_range_owned(offset, wanted)
            .await
            .map_err(io_err)?;
        if owner.len() as u64 != wanted {
            return Err(Errno::from(libc::EIO));
        }
        self.validate_proven(&proven, reader).await?;
        let data = admission.range(owner).map_err(io_err)?;
        let mut state = self.state.lock().unwrap();
        reader.local_lease_status().map_err(io_err)?;
        state
            .store_ranges
            .as_mut()
            .ok_or_else(|| Errno::from(libc::EIO))?
            .ranges
            .insert(RangeEntry {
                inode,
                proven,
                range,
            });
        Ok(ReplyData { data })
    }

    async fn proven_node(
        &self,
        reader: &SnapshotReader,
        node: &FileNode,
        cached: Option<Arc<ProvenSnapshotFile>>,
    ) -> Result<Arc<ProvenSnapshotFile>> {
        let _phase = phase(self.read_profile.as_ref(), Phase::MembershipAndLease);
        let proven = match cached.or_else(|| node.proven.clone()) {
            Some(proven) => proven,
            None => reader
                .prove_file(&node.rel_path)
                .await
                .map_err(membership_io_err)?,
        };
        self.validate_proven(&proven, reader).await?;
        let file = proven.file();
        if file.rel_path != node.rel_path
            || file.fs_kind != node.fs_kind
            || file.size != node.size
            || file.content_digest != node.content_digest
        {
            return Err(Errno::from(libc::EIO));
        }
        Ok(proven)
    }

    /// Fixed-root authority gates cached content, empty reads and EOF.
    /// Proof, quota and body validation failures are terminal.
    async fn read_owned(
        &self,
        reader: &SnapshotReader,
        inode: Inode,
        node: &FileNode,
        offset: u64,
        size: u64,
    ) -> Result<ReplyData> {
        let (content, range) = {
            let mut state = self.state.lock().unwrap();
            let cache = state.owned.as_mut().ok_or_else(|| Errno::from(libc::EIO))?;
            if node.size <= crate::snapshot::OBJECT_CAP {
                (cache.contents.get(inode), None)
            } else {
                (None, cache.ranges.get(inode))
            }
        };
        let cached = content
            .as_ref()
            .map(|entry| entry.proven.clone())
            .or_else(|| range.as_ref().map(|entry| entry.proven.clone()));
        let proven = self.proven_node(reader, node, cached).await?;
        if node.fs_kind == "symlink" && !(1..=4095).contains(&node.size) {
            return Err(Errno::from(libc::EIO));
        }
        if size == 0 || offset >= node.size {
            return Ok(ReplyData { data: Bytes::new() });
        }
        let end = offset.saturating_add(size).min(node.size);
        let admission = ReplyAdmission::new(reader)
            .map_err(io_err)?
            .with_read_profile(self.read_profile.clone());
        if node.size <= crate::snapshot::OBJECT_CAP {
            let owner = match content {
                Some(entry) => entry.content,
                None => fetch_wire(reader, &proven, reader.capabilities().features.objects)
                    .await
                    .map_err(io_err)?,
            };
            if owner.len() as u64 != node.size
                || (node.fs_kind == "symlink" && owner.as_bytes().contains(&0))
            {
                return Err(Errno::from(libc::EIO));
            }
            self.validate_proven(&proven, reader).await?;
            let data = admission
                .content(owner.clone(), offset as usize, end as usize)
                .map_err(io_err)?;
            let mut state = self.state.lock().unwrap();
            reader.local_lease_status().map_err(io_err)?;
            state.owned.as_mut().unwrap().contents.insert(ContentEntry {
                inode,
                proven,
                content: owner,
            });
            Ok(ReplyData { data })
        } else {
            let chunked = match range {
                Some(entry) => entry.range,
                None => Arc::new(
                    OwnedChunkedFile::open_proven(reader, proven.clone())
                        .await
                        .map_err(io_err)?,
                ),
            };
            let owner = chunked
                .read_range_owned(offset, end - offset)
                .await
                .map_err(io_err)?;
            if owner.len() as u64 != end - offset {
                return Err(Errno::from(libc::EIO));
            }
            self.validate_proven(&proven, reader).await?;
            let data = admission.range(owner).map_err(io_err)?;
            let mut state = self.state.lock().unwrap();
            reader.local_lease_status().map_err(io_err)?;
            state.owned.as_mut().unwrap().ranges.insert(RangeEntry {
                inode,
                proven,
                range: chunked,
            });
            Ok(ReplyData { data })
        }
    }

    pub(crate) fn node(&self, inode: u64) -> Result<Node> {
        let node = self
            .state
            .lock()
            .unwrap()
            .nodes
            .get(&inode)
            .cloned()
            .ok_or_else(|| Errno::from(libc::ENOENT))?;
        if let Some(profile) = &self.read_profile {
            profile.add(
                match &node {
                    Node::Dir(_) => Metric::NodeDirectoryClones,
                    Node::File(_) => Metric::NodeFileClones,
                },
                1,
            );
        }
        Ok(node)
    }

    fn node_attr(&self, inode: u64) -> Result<FileAttr> {
        let state = self.state.lock().unwrap();
        match state.nodes.get(&inode) {
            Some(Node::Dir(_)) => Ok(dir_attr(inode)),
            Some(Node::File(file)) => Ok(file_attr(inode, file)),
            None => Err(Errno::from(libc::ENOENT)),
        }
    }

    pub(crate) fn metadata_attr(&self, inode: u64) -> Result<FileAttr> {
        self.check_metadata_lease().map_err(io_err)?;
        let attr = self.node_attr(inode)?;
        self.check_metadata_lease().map_err(io_err)?;
        Ok(attr)
    }

    /// Query fixed metadata without reading content or following a symlink.
    /// A missing child is proven only after its parent's entire canonical
    /// radix is verified. Legacy file-only manifests cannot prove namespace.
    pub async fn path_state(
        &self,
        rel_path: &str,
    ) -> std::result::Result<SnapshotPathState, SnapshotError> {
        self.check_metadata_lease()?;
        let result = self.recorded_path_state(rel_path).await;
        self.check_metadata_lease()?;
        result
    }

    // Only paused upper-diff inspection may reuse already recorded facts after
    // revocation. Unloaded directory pages still go through load_directory.
    pub(crate) async fn path_state_for_diff(
        &self,
        rel_path: &str,
        pause: &MutationPause,
    ) -> std::result::Result<SnapshotPathState, SnapshotError> {
        Self::check_diff_pause(pause)?;
        let result = self.recorded_path_state(rel_path).await;
        Self::check_diff_pause(pause)?;
        result
    }

    fn check_diff_pause(pause: &MutationPause) -> std::result::Result<(), SnapshotError> {
        pause.ensure_certain().map_err(|error| {
            SnapshotError::new(SnapshotErrorCode::IntegrityError, error.to_string())
        })
    }

    async fn recorded_path_state(
        &self,
        rel_path: &str,
    ) -> std::result::Result<SnapshotPathState, SnapshotError> {
        match self.recorded_path_inode(rel_path).await? {
            Some(inode) => {
                let state = self.state.lock().unwrap();
                let node = state.nodes.get(&inode).ok_or_else(|| {
                    SnapshotError::new(
                        SnapshotErrorCode::IntegrityError,
                        "fixed metadata inode missing",
                    )
                })?;
                Ok(SnapshotPathState::Present(node_identity(node)?))
            }
            None => Ok(SnapshotPathState::AbsentProven),
        }
    }

    /// Complete, ordered immediate children. Logical child directories are
    /// not expanded; opaque upper diff can inspect only metadata it needs.
    pub async fn directory_entries(
        &self,
        rel_path: &str,
    ) -> std::result::Result<Vec<SnapshotDirectoryEntry>, SnapshotError> {
        self.check_metadata_lease()?;
        let result = self.recorded_directory_entries(rel_path).await;
        self.check_metadata_lease()?;
        result
    }

    pub(crate) async fn directory_entries_for_diff(
        &self,
        rel_path: &str,
        pause: &MutationPause,
    ) -> std::result::Result<Vec<SnapshotDirectoryEntry>, SnapshotError> {
        Self::check_diff_pause(pause)?;
        let result = self.recorded_directory_entries(rel_path).await;
        Self::check_diff_pause(pause)?;
        result
    }

    async fn recorded_directory_entries(
        &self,
        rel_path: &str,
    ) -> std::result::Result<Vec<SnapshotDirectoryEntry>, SnapshotError> {
        let inode = self.recorded_path_inode(rel_path).await?.ok_or_else(|| {
            SnapshotError::new(SnapshotErrorCode::PathNotFound, "fixed directory is absent")
        })?;
        self.load_directory(inode).await?;
        let state = self.state.lock().unwrap();
        let directory = match state.nodes.get(&inode) {
            Some(Node::Dir(directory)) => directory,
            Some(Node::File(file)) if file.fs_kind == "symlink" => {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::SymlinkTraversal,
                    "directory query would follow a symlink",
                ));
            }
            _ => {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::NotDirectory,
                    "fixed path is not a directory",
                ));
            }
        };
        let children = directory.children.snapshot()?;
        let mut entries = Vec::with_capacity(children.len());
        for (name, inode) in children.iter() {
            let node = state.nodes.get(inode).ok_or_else(|| {
                SnapshotError::new(
                    SnapshotErrorCode::IntegrityError,
                    "fixed directory child missing",
                )
            })?;
            entries.push(SnapshotDirectoryEntry {
                name: name.clone(),
                identity: node_identity(node)?,
            });
        }
        Ok(entries)
    }

    /// Validate a scope-relative metadata name without fetching its parent.
    /// Derived absence under an upper replacement still obeys these bounds.
    pub fn validate_metadata_path(&self, rel_path: &str) -> std::result::Result<(), SnapshotError> {
        self.metadata_path(rel_path).map(|_| ())
    }

    fn metadata_path(&self, rel_path: &str) -> std::result::Result<String, SnapshotError> {
        let relative = if rel_path.is_empty() {
            "/".to_owned()
        } else if rel_path.starts_with('/') {
            rel_path.to_owned()
        } else {
            format!("/{rel_path}")
        };
        crate::snapshot::auth::validate_scope(&relative)?;
        if let Some(reader) = &self.reader {
            reader
                .authorized_context()
                .validate_relative_path(&relative)?;
            reader.client.validate_path(&relative)?;
        }
        let scope = self
            .state
            .lock()
            .unwrap()
            .namespace_scope
            .clone()
            .ok_or_else(|| {
                SnapshotError::new(
                    SnapshotErrorCode::SnapshotNotReady,
                    "file-only manifest cannot prove fixed namespace",
                )
            })?;
        let full = if scope == "/" {
            relative.clone()
        } else if relative == "/" {
            scope
        } else {
            format!("{scope}{relative}")
        };
        crate::snapshot::auth::validate_scope(&full)?;
        Ok(relative)
    }

    async fn recorded_path_inode(
        &self,
        rel_path: &str,
    ) -> std::result::Result<Option<u64>, SnapshotError> {
        let relative = self.metadata_path(rel_path)?;
        let mut inode = ROOT_INODE;
        if relative == "/" {
            return Ok(Some(inode));
        }
        for name in relative.trim_start_matches('/').split('/') {
            self.load_directory(inode).await?;
            let state = self.state.lock().unwrap();
            match state.nodes.get(&inode) {
                Some(Node::Dir(directory)) => match directory.children.get(name) {
                    Some(child) => inode = *child,
                    None => return Ok(None),
                },
                Some(Node::File(file)) if file.fs_kind == "symlink" => {
                    return Err(SnapshotError::new(
                        SnapshotErrorCode::SymlinkTraversal,
                        "fixed path traverses a symlink",
                    ));
                }
                _ => {
                    return Err(SnapshotError::new(
                        SnapshotErrorCode::NotDirectory,
                        "fixed ancestor is not a directory",
                    ));
                }
            }
        }
        Ok(Some(inode))
    }
}

fn node_identity(node: &Node) -> std::result::Result<SnapshotNodeIdentity, SnapshotError> {
    match node {
        Node::Dir(directory) => Ok(SnapshotNodeIdentity::Directory {
            directory_root: directory.page_id.clone().ok_or_else(|| {
                SnapshotError::new(
                    SnapshotErrorCode::SnapshotNotReady,
                    "directory identity was not proved",
                )
            })?,
        }),
        Node::File(file) => match file.fs_kind.as_str() {
            "regular" => Ok(SnapshotNodeIdentity::Regular {
                size: file.size,
                content_digest: file.content_digest.clone(),
            }),
            "executable" => Ok(SnapshotNodeIdentity::Executable {
                size: file.size,
                content_digest: file.content_digest.clone(),
            }),
            "symlink" => Ok(SnapshotNodeIdentity::Symlink {
                size: file.size,
                content_digest: file.content_digest.clone(),
            }),
            _ => Err(SnapshotError::new(
                SnapshotErrorCode::UnsupportedEntry,
                "unsupported fixed node kind",
            )),
        },
    }
}

type EnsureResult = std::result::Result<u64, crate::snapshot::SnapshotError>;

fn ensure_child(
    state: &mut State,
    parent_inode: u64,
    name: &str,
    is_file: bool,
    file: Option<&SnapshotFile>,
) -> EnsureResult {
    match state.nodes.get(&parent_inode) {
        None => {
            return Err(crate::snapshot::SnapshotError::new(
                crate::snapshot::SnapshotErrorCode::Internal,
                format!("manifest parent inode {parent_inode} missing"),
            ));
        }
        // A manifest where one path is a file and another uses that file as a
        // directory (`a` and `a/b`) is contradictory; that is a server/manifest
        // defect, and panicking the mount thread would take the whole
        // filesystem down. Typed error instead.
        Some(Node::File(_)) => {
            return Err(crate::snapshot::SnapshotError::new(
                crate::snapshot::SnapshotErrorCode::Internal,
                format!("manifest uses file {parent_inode} as a directory (entry {name:?})"),
            ));
        }
        Some(Node::Dir(_)) => {}
    }
    if let Node::Dir(d) = state.nodes.get(&parent_inode).expect("checked above") {
        if let Some(existing) = d.children.get(name) {
            return Ok(*existing);
        }
    }
    let inode = state.next_inode + 1;
    state.next_inode = inode;
    let parent_path = match state.nodes.get(&parent_inode) {
        Some(Node::Dir(d)) => d.path.clone(),
        _ => {
            return Err(crate::snapshot::SnapshotError::new(
                crate::snapshot::SnapshotErrorCode::Internal,
                format!("manifest parent inode {parent_inode} vanished"),
            ));
        }
    };
    let full = if parent_path.is_empty() {
        name.to_string()
    } else {
        format!("{parent_path}/{name}")
    };
    let node = if is_file {
        let f = file.expect("file node needs manifest entry");
        Node::File(FileNode {
            file: Arc::new(SnapshotFile {
                rel_path: full,
                ..f.clone()
            }),
            proven: None,
            online_file: None,
        })
    } else {
        Node::directory(DirNode {
            path: full,
            children: FixedDirectoryIndex::default(),
            parent: parent_inode,
            loaded: true,
            page_id: None,
            membership: None,
        })
    };
    state.nodes.insert(inode, node);
    if let Some(Node::Dir(d)) = state.nodes.get_mut(&parent_inode) {
        d.children.insert(name.to_string(), inode)?;
    }
    Ok(inode)
}

pub(crate) fn dir_attr(inode: u64) -> FileAttr {
    let owner = crate::util::mount_owner::mount_owner();
    make_file_attr(
        inode,
        0,
        0,
        asyncfuse::Timestamp::new(0, 0),
        asyncfuse::Timestamp::new(0, 0),
        asyncfuse::Timestamp::new(0, 0),
        FileType::Directory,
        0o755,
        2,
        owner.uid,
        owner.gid,
        0,
        4096,
    )
}

pub(crate) fn file_attr(inode: u64, f: &FileNode) -> FileAttr {
    let symlink = f.fs_kind == "symlink";
    let owner = crate::util::mount_owner::mount_owner();
    make_file_attr(
        inode,
        // For a symlink this is the target's length, per POSIX.
        f.size,
        f.size.div_ceil(512),
        asyncfuse::Timestamp::new(0, 0),
        asyncfuse::Timestamp::new(0, 0),
        asyncfuse::Timestamp::new(0, 0),
        if symlink {
            FileType::Symlink
        } else {
            FileType::RegularFile
        },
        if symlink {
            0o777
        } else if f.fs_kind == "executable" {
            0o755
        } else {
            0o644
        },
        1,
        owner.uid,
        owner.gid,
        0,
        4096,
    )
}

impl Filesystem for Mst2Fuse {
    async fn init(&self, _req: Request) -> Result<ReplyInit> {
        Ok(ReplyInit {
            max_write: std::num::NonZeroU32::new(128 * 1024).unwrap(),
        })
    }

    async fn destroy(&self, _req: Request) {}

    async fn forget(&self, _req: Request, _inode: Inode, _nlookup: u64) {}

    async fn getattr(
        &self,
        _req: Request,
        inode: Inode,
        _fh: Option<u64>,
        _flags: u32,
    ) -> Result<ReplyAttr> {
        self.check_metadata_lease().map_err(io_err)?;
        let attr = self.node_attr(inode)?;
        self.check_metadata_lease().map_err(io_err)?;
        Ok(ReplyAttr { attr, ttl: TTL })
    }

    async fn lookup(&self, _req: Request, parent: Inode, name: &OsStr) -> Result<ReplyEntry> {
        // FUSE probes `.`/`..` while establishing a mount. These names are
        // structural and do not require proving the directory's children;
        // keeping them metadata-free is what lets deferred lazy admission
        // finish without fetching the root page.
        if name == OsStr::new(".") || name == OsStr::new("..") {
            let inode = if name == OsStr::new(".") {
                parent
            } else {
                self.state
                    .lock()
                    .unwrap()
                    .nodes
                    .get(&parent)
                    .and_then(|node| match node {
                        Node::Dir(directory) => Some(directory.parent),
                        Node::File(_) => None,
                    })
                    .ok_or_else(|| Errno::from(libc::ENOENT))?
            };
            self.check_metadata_lease().map_err(io_err)?;
            let attr = self.node_attr(inode)?;
            self.check_metadata_lease().map_err(io_err)?;
            return Ok(ReplyEntry {
                attr,
                ttl: TTL,
                generation: 0,
            });
        }
        self.ensure_loaded(parent).await?;
        let name = name.to_string_lossy();
        let child = {
            let state = self.state.lock().unwrap();
            match state.nodes.get(&parent) {
                Some(Node::Dir(d)) => d.children.get(name.as_ref()).copied(),
                _ => None,
            }
        };
        self.check_metadata_lease().map_err(io_err)?;
        let inode = child.ok_or_else(|| Errno::from(libc::ENOENT))?;
        let attr = self.node_attr(inode)?;
        self.check_metadata_lease().map_err(io_err)?;
        Ok(ReplyEntry {
            attr,
            ttl: TTL,
            generation: 0,
        })
    }

    async fn readdir<'a>(
        &'a self,
        _req: Request,
        inode: Inode,
        _fh: u64,
        offset: i64,
    ) -> Result<ReplyDirectory<impl futures::Stream<Item = Result<DirectoryEntry>> + Send + 'a>>
    {
        self.ensure_loaded(inode).await?;
        let listing = self.listing(inode, offset)?;
        self.check_metadata_lease().map_err(io_err)?;
        Ok(ReplyDirectory {
            entries: try_unfold(listing, move |mut listing| async move {
                self.check_metadata_lease().map_err(io_err)?;
                let Some(e) = listing.next() else {
                    return Ok(None);
                };
                let kind = e.kind.unwrap_or_else(|| {
                    self.state
                        .lock()
                        .unwrap()
                        .nodes
                        .get(&e.inode)
                        .map(entry_kind)
                        .unwrap_or(FileType::RegularFile)
                });
                self.record_directory_reply(&e);
                Ok(Some((
                    DirectoryEntry {
                        inode: e.inode,
                        kind,
                        name: e.name.into(),
                        offset: e.offset,
                    },
                    listing,
                )))
            }),
        })
    }

    /// The kernel negotiates `READDIRPLUS` whenever it is offered, so this is
    /// the path `ls`/`find` actually take. Leaving it at the trait default
    /// (ENOSYS) makes every directory listing fail with "not implemented".
    async fn readdirplus<'a>(
        &'a self,
        _req: Request,
        inode: Inode,
        _fh: u64,
        offset: u64,
        _lock_owner: u64,
    ) -> Result<
        ReplyDirectoryPlus<impl futures::Stream<Item = Result<DirectoryEntryPlus>> + Send + 'a>,
    > {
        self.ensure_loaded(inode).await?;
        let listing = self.listing(inode, offset as i64)?;
        self.check_metadata_lease().map_err(io_err)?;
        Ok(ReplyDirectoryPlus {
            entries: try_unfold(listing, move |mut listing| async move {
                self.check_metadata_lease().map_err(io_err)?;
                let Some(e) = listing.next() else {
                    return Ok(None);
                };
                let attr = self.node_attr(e.inode)?;
                self.record_directory_reply(&e);
                Ok(Some((
                    DirectoryEntryPlus {
                        inode: e.inode,
                        generation: 0,
                        kind: e.kind.unwrap_or(attr.kind),
                        name: e.name.into(),
                        offset: e.offset,
                        attr,
                        entry_ttl: TTL,
                        attr_ttl: TTL,
                    },
                    listing,
                )))
            }),
        })
    }

    async fn opendir(&self, _req: Request, inode: Inode, _flags: u32) -> Result<ReplyOpen> {
        // Handle needed only so the kernel's directory-open round trip
        // succeeds; the read-only tree needs no per-handle state.
        self.ensure_loaded(inode).await?;
        self.check_metadata_lease().map_err(io_err)?;
        match self.node_attr(inode)?.kind {
            FileType::Directory => Ok(ReplyOpen {
                fh: inode,
                flags: 0,
            }),
            _ => Err(Errno::from(libc::ENOTDIR)),
        }
    }

    async fn releasedir(&self, _req: Request, _inode: Inode, _fh: u64, _flags: u32) -> Result<()> {
        Ok(())
    }

    async fn statfs(&self, _req: Request, _inode: Inode) -> Result<ReplyStatFs> {
        // Read-only view: report the snapshot's shape, not a device's usage.
        self.check_metadata_lease().map_err(io_err)?;
        let files = {
            let state = self.state.lock().unwrap();
            state
                .nodes
                .values()
                .filter(|n| matches!(n, Node::File(_)))
                .count() as u64
        };
        self.check_metadata_lease().map_err(io_err)?;
        Ok(ReplyStatFs {
            blocks: 0,
            bfree: 0,
            bavail: 0,
            files,
            ffree: 0,
            bsize: 4096,
            namelen: 255,
            frsize: 4096,
        })
    }

    async fn open(&self, _req: Request, inode: Inode, flags: u32) -> Result<ReplyOpen> {
        let node = self.node(inode)?;
        if let Some(reader) = self.store_reader() {
            let _phase = phase(self.read_profile.as_ref(), Phase::LeaseBeforeRead);
            reader.ensure_lease().await.map_err(io_err)?;
        }
        if is_symlink(&node) {
            // The kernel resolves symlinks itself; opening the link inode
            // directly (e.g. O_NOFOLLOW) is ELOOP, never "serve target text
            // as file content".
            return Err(Errno::from(libc::ELOOP));
        }
        if flags & libc::O_ACCMODE as u32 != libc::O_RDONLY as u32
            || flags & (libc::O_TRUNC | libc::O_APPEND | libc::O_CREAT | libc::O_EXCL) as u32 != 0
        {
            return Err(Errno::from(libc::EROFS));
        }
        match node {
            Node::File(_) => Ok(ReplyOpen {
                fh: inode,
                flags: 0,
            }),
            Node::Dir(_) => Err(Errno::from(libc::EISDIR)),
        }
    }

    async fn release(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: u64,
        _flags: u32,
        _lock_owner: u64,
        _flush: bool,
    ) -> Result<()> {
        // Handles are inode numbers, with no per-open resources to close.
        // Copy-up releases its lower read handle before opening the upper.
        // Returning the trait default ENOSYS here would escape through OPEN,
        // making the kernel skip later opens, including atomic O_TRUNC.
        Ok(())
    }

    async fn fsync(&self, _req: Request, inode: Inode, _fh: u64, _datasync: bool) -> Result<()> {
        self.node(inode)?;
        Ok(())
    }

    /// Serve `[offset, offset+size)` of a file (spec 07 §6, spec 11 §6:
    /// `open` prepares a handle, `read` starts I/O).
    ///
    /// Verified bytes in memory are sliced. Small files come from verified
    /// local CAS or OBJECT requests. Large local CAS files verify covering chunks after a cold full scan
    /// and hashed with bounded memory, returning the requested range from
    /// those same buffers; large online reads transfer only covering chunks.
    async fn read(
        &self,
        _req: Request,
        inode: Inode,
        fh: u64,
        offset: u64,
        size: u32,
    ) -> Result<ReplyData> {
        let _phase = phase(self.read_profile.as_ref(), Phase::LowerRead);
        let _ = fh;
        let f = match self.node(inode)? {
            Node::File(f) => f,
            Node::Dir(_) => return Err(Errno::from(libc::EISDIR)),
        };
        if let Some(scope) = &self.local_cas {
            return self.read_local(scope, &f, offset, size as u64).await;
        }
        if let Some(reader) = self.owned_reader() {
            return self
                .read_owned(reader, inode, &f, offset, size as u64)
                .await;
        }
        let store_reader = self.store_reader();
        if let Some(reader) = store_reader {
            {
                let _phase = phase(self.read_profile.as_ref(), Phase::LeaseBeforeRead);
                reader.ensure_lease().await.map_err(io_err)?;
            }
            if f.size <= crate::snapshot::OBJECT_CAP {
                return self.read_store_small(reader, &f, offset, size as u64).await;
            }
            return self
                .read_store_large(reader, inode, &f, offset, size as u64)
                .await;
        }
        if let Some(reader) = self.reader.as_ref() {
            return self
                .read_online(reader, inode, &f, offset, size as u64)
                .await;
        }
        Err(Errno::from(libc::EIO))
    }
    /// Return the symlink target recorded in the fixed view. The content is
    /// the target bytes (git symlink blobs have no NUL terminator), verified
    /// against the digest the view advertised.
    async fn readlink(&self, _req: Request, inode: Inode) -> Result<ReplyData> {
        let node = self.node(inode)?;
        let f = match node {
            Node::File(f) if f.fs_kind == "symlink" => f,
            Node::File(_) => return Err(Errno::from(libc::EINVAL)),
            Node::Dir(_) => return Err(Errno::from(libc::EINVAL)),
        };
        if let Some(scope) = &self.local_cas {
            return self.read_local(scope, &f, 0, f.size).await;
        }
        if let Some(reader) = self.owned_reader() {
            return self.read_owned(reader, inode, &f, 0, f.size).await;
        }
        if let Some(reader) = self.store_reader() {
            reader.ensure_lease().await.map_err(io_err)?;
            return self.read_store_small(reader, &f, 0, f.size).await;
        }
        if let Some(reader) = self.reader.as_ref() {
            return self.read_online(reader, inode, &f, 0, f.size).await;
        }
        Err(Errno::from(libc::EIO))
    }
    async fn getlk(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: u64,
        _lock_owner: u64,
        start: u64,
        end: u64,
        _type: u32,
        _pid: u32,
    ) -> Result<ReplyLock> {
        Ok(ReplyLock {
            start,
            end,
            r#type: libc::F_UNLCK as u32,
            pid: 0,
        })
    }

    async fn setlk(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: u64,
        _lock_owner: u64,
        _start: u64,
        _end: u64,
        _type: u32,
        _pid: u32,
        _block: bool,
    ) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    // ---- Read-only layer: deny every mutation with EROFS (spec 12 §7).
    //
    // The snapshot view is immutable; writes belong to the upper layer of the
    // overlay. Answering EROFS (not the trait default ENOSYS) lets the union
    // filesystem and kernel treat this layer as read-only rather than unsupported.

    async fn setattr(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: Option<u64>,
        _set_attr: SetAttr,
    ) -> Result<ReplyAttr> {
        Err(Errno::from(libc::EROFS))
    }

    async fn symlink(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _link: &OsStr,
    ) -> Result<ReplyEntry> {
        Err(Errno::from(libc::EROFS))
    }

    async fn mknod(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _mode: u32,
        _rdev: u32,
    ) -> Result<ReplyEntry> {
        Err(Errno::from(libc::EROFS))
    }

    async fn mkdir(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _mode: u32,
        _umask: u32,
    ) -> Result<ReplyEntry> {
        Err(Errno::from(libc::EROFS))
    }

    async fn link(
        &self,
        _req: Request,
        _inode: Inode,
        _new_parent: Inode,
        _new_name: &OsStr,
    ) -> Result<ReplyEntry> {
        Err(Errno::from(libc::EROFS))
    }

    async fn unlink(&self, _req: Request, _parent: Inode, _name: &OsStr) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    async fn rmdir(&self, _req: Request, _parent: Inode, _name: &OsStr) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    async fn rename(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _new_parent: Inode,
        _new_name: &OsStr,
    ) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    async fn rename2(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _new_parent: Inode,
        _new_name: &OsStr,
        _flags: u32,
    ) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    async fn write(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: u64,
        _offset: u64,
        _data: &[u8],
        _write_flags: u32,
        _flags: u32,
    ) -> Result<ReplyWrite> {
        Err(Errno::from(libc::EROFS))
    }

    async fn create(
        &self,
        _req: Request,
        _parent: Inode,
        _name: &OsStr,
        _mode: u32,
        _flags: u32,
    ) -> Result<ReplyCreated> {
        Err(Errno::from(libc::EROFS))
    }

    async fn fallocate(
        &self,
        _req: Request,
        _inode: Inode,
        _fh: u64,
        _offset: u64,
        _length: u64,
        _mode: u32,
    ) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    #[allow(clippy::too_many_arguments)]
    async fn copy_file_range(
        &self,
        _req: Request,
        _inode: Inode,
        _fh_in: u64,
        _off_in: u64,
        _inode_out: Inode,
        _fh_out: u64,
        _off_out: u64,
        _length: u64,
        _flags: u64,
    ) -> Result<ReplyCopyFileRange> {
        Err(Errno::from(libc::EROFS))
    }

    async fn setxattr(
        &self,
        _req: Request,
        _inode: Inode,
        _name: &OsStr,
        _value: &[u8],
        _flags: u32,
        _position: u32,
    ) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }

    async fn removexattr(&self, _req: Request, _inode: Inode, _name: &OsStr) -> Result<()> {
        Err(Errno::from(libc::EROFS))
    }
}

fn io_err(e: crate::snapshot::SnapshotError) -> Errno {
    use crate::snapshot::SnapshotErrorCode::*;
    let code = match e.code {
        PathNotFound => libc::ENOENT,
        Unauthenticated | ScopeForbidden | LeaseUnknown => libc::EACCES,
        LeaseExpired | SnapshotGone => libc::ESTALE,
        NotDirectory => libc::ENOTDIR,
        MetadataNotReady => libc::EAGAIN,
        DigestMismatch => libc::EIO,
        _ => libc::EIO,
    };
    Errno::from(code)
}

fn membership_io_err(error: FileMembershipError) -> Errno {
    match error {
        FileMembershipError::NotFile { .. } => Errno::from(libc::EIO),
        FileMembershipError::Snapshot(error) => io_err(error),
    }
}

#[cfg(test)]
#[path = "fuse_owned_tests.rs"]
mod owned_tests;

#[cfg(test)]
#[path = "fuse_attribute_tests.rs"]
mod attribute_tests;

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use futures::StreamExt;
    use mst2_codec::{
        descriptor::ServingDescriptor,
        metapage::{page_id, Entry, EntryKind, Page},
    };

    use super::*;

    #[tokio::test]
    async fn late_directory_reader_retains_budget_until_its_last_page_owner_drops() {
        use crate::snapshot::directory_miss::DirectoryMiss;
        let temp = tempfile::tempdir().unwrap();
        let budget = ContentBudget::new(Default::default());
        let key = [9; 32];
        let writer = DirectoryMiss::join(temp.path(), key).await.0.unwrap();
        let hints = AdmittedPages {
            pages: BTreeMap::from([("page".to_string(), vec![42])]),
            _payload: budget.reserve(BudgetClass::Construction, 1).unwrap(),
        };
        writer.share(hints);
        // Subscribe after publication, before the expiry task gets polled.
        let (_, reader) = DirectoryMiss::join(temp.path(), key).await;
        let reader = reader.unwrap();
        assert_eq!(reader.pages["page"], [42]);
        tokio::time::timeout(Duration::from_secs(5), async {
            while Arc::strong_count(&reader) > 1 {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .unwrap();
        assert!(budget.usage().construction_bytes > 0);
        assert!(DirectoryMiss::join(temp.path(), key).await.0.is_some());
        drop(reader);
        assert_eq!(budget.usage().construction_bytes, 0);
    }

    fn insert_page(pages: &mut BTreeMap<String, Vec<u8>>, entries: &[Entry]) -> [u8; 32] {
        let bytes = Page::build(entries).unwrap();
        let id = page_id(&bytes);
        pages.insert(format!("sha256:{}", hex::encode(id)), bytes);
        id
    }

    fn closure_for_pages(
        root: [u8; 32],
        pages: BTreeMap<String, Vec<u8>>,
    ) -> ValidatedSnapshotClosure {
        let descriptor = ServingDescriptor {
            instance_uuid: *uuid::Uuid::parse_str("11111111-2222-4333-8444-555555555555")
                .unwrap()
                .as_bytes(),
            namespace_view_id: [0x22; 32],
            scope: "/project".into(),
            metadata_root: root,
        };
        ValidatedSnapshotClosure::from_canonical_pages(&descriptor.encode().unwrap(), pages)
            .unwrap()
    }

    fn directory_closure() -> ValidatedSnapshotClosure {
        let mut pages = BTreeMap::new();
        let empty = insert_page(&mut pages, &[]);
        let content = |kind, name: &[u8], bytes: &[u8]| {
            Entry::file(
                kind,
                name,
                bytes.len() as u64,
                crate::snapshot::frames::parse_digest(&crate::snapshot::durable::digest_of(bytes))
                    .unwrap(),
            )
        };
        let shared = insert_page(
            &mut pages,
            &[
                content(EntryKind::Executable, b"exec", b"#!/bin/sh\n"),
                content(EntryKind::Symlink, b"link", b"plain"),
                Entry::dir(b"nested", empty),
                content(EntryKind::Regular, b"plain", b"data"),
            ],
        );
        let root = insert_page(
            &mut pages,
            &[
                Entry::dir(b"empty", empty),
                Entry::dir(b"left", shared),
                Entry::dir(b"right", shared),
            ],
        );
        closure_for_pages(root, pages)
    }

    async fn local_content_view(
        body: &[u8],
        kind: &str,
        full: bool,
    ) -> (tempfile::TempDir, Arc<DurableStore>, Mst2Fuse) {
        use crate::snapshot::durable::{digest_of, ViewMeta};

        let temp = tempfile::tempdir().unwrap();
        let store = Arc::new(DurableStore::open(temp.path()).unwrap());
        let digest = digest_of(body);
        let fs = if full {
            let mut pages = BTreeMap::new();
            let empty = insert_page(&mut pages, &[]);
            let kind = match kind {
                "symlink" => EntryKind::Symlink,
                "executable" => EntryKind::Executable,
                _ => EntryKind::Regular,
            };
            let entry = |name: &[u8]| {
                Entry::file(
                    kind,
                    name,
                    body.len() as u64,
                    crate::snapshot::frames::parse_digest(&digest).unwrap(),
                )
            };
            let root = insert_page(
                &mut pages,
                &[entry(b"alias"), Entry::dir(b"empty", empty), entry(b"file")],
            );
            let closure = closure_for_pages(root, pages);
            let view = ViewMeta {
                snapshot_id: closure.snapshot_id().into(),
                namespace_view_id: closure.descriptor().namespace_view_id.clone(),
                scope: closure.descriptor().scope.clone(),
                lease_id: "local-integrity-test".into(),
            };
            store
                .hydrate_snapshot_with(&view, &closure, |_| std::future::ready(Ok(body.to_vec())))
                .await
                .unwrap();
            Mst2Fuse::from_snapshot_store(store.clone()).unwrap()
        } else {
            let manifest = ["alias", "file"].map(|path| SnapshotFile {
                rel_path: path.into(),
                fs_kind: kind.into(),
                size: body.len() as u64,
                content_digest: digest.clone(),
            });
            store
                .hydrate_with(
                    &ViewMeta {
                        snapshot_id: "sha256:local-snapshot".into(),
                        namespace_view_id: "sha256:local-view".into(),
                        scope: "/project".into(),
                        lease_id: "local-integrity-test".into(),
                    },
                    &manifest,
                    |_| std::future::ready(Ok(body.to_vec())),
                )
                .await
                .unwrap();
            Mst2Fuse::from_store(store.clone()).unwrap()
        };
        (temp, store, fs)
    }

    async fn local_inode(fs: &Mst2Fuse, name: &str) -> u64 {
        fs.lookup(Request::default(), ROOT_INODE, OsStr::new(name))
            .await
            .unwrap()
            .attr
            .ino
    }

    fn local_object(store: &DurableStore, body: &[u8]) -> std::path::PathBuf {
        store.content_dir().join(
            crate::snapshot::durable::digest_of(body)
                .strip_prefix("sha256:")
                .unwrap(),
        )
    }

    #[tokio::test]
    #[cfg(target_os = "linux")]
    async fn opted_in_actual_overlay_wrapper_profiles_cas_aliases_without_copying_or_changing_owners(
    ) {
        use libfuse_fs::{
            passthrough::{config::Config as UpperConfig, PassthroughFs},
            unionfs::{config::Config as OverlayConfig, OverlayFs},
            util::whiteout::WhiteoutFormat,
        };

        use crate::util::{fenced_fs::FencedFilesystem, read_profile::Operation};
        let body = vec![0x51; 8192];
        for enabled in [false, true] {
            let (temp, _store, lower) = local_content_view(&body, "regular", true).await;
            let budget = lower.local_cas.as_ref().unwrap().budget.clone();
            let profile = enabled.then(ReadProfile::new);
            let weak_profile = profile.as_ref().map(Arc::downgrade);
            let lower = Arc::new(lower.with_read_profile(profile.clone()));
            let weak_lower = Arc::downgrade(&lower);
            let upper_path = temp.path().join("profile-upper");
            std::fs::create_dir(&upper_path).unwrap();
            let upper = PassthroughFs::<()>::new(UpperConfig {
                root_dir: upper_path,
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
            let fs = FencedFilesystem::with_read_profile(overlay, profile.clone());
            let req = Request::default();
            fs.init(req).await.unwrap();
            let inode = fs
                .lookup(req, 1, OsStr::new("file"))
                .await
                .unwrap()
                .attr
                .ino;
            let alias = fs
                .lookup(req, 1, OsStr::new("alias"))
                .await
                .unwrap()
                .attr
                .ino;
            assert_ne!(inode, alias);
            fs.getattr(req, inode, None, 0).await.unwrap();
            let file = fs.open(req, inode, libc::O_RDONLY as u32).await.unwrap();
            let twin = fs.open(req, alias, libc::O_RDONLY as u32).await.unwrap();
            let first = fs
                .read(req, inode, file.fh, 0, body.len() as u32)
                .await
                .unwrap();
            let second = fs
                .read(req, alias, twin.fh, 0, body.len() as u32)
                .await
                .unwrap();
            assert_eq!(first.data.as_ref(), body);
            assert_eq!(second.data.as_ref(), body);
            assert_eq!(first.data.as_ptr(), second.data.as_ptr());
            fs.release(req, inode, file.fh, 0, 0, false).await.unwrap();
            fs.release(req, alias, twin.fh, 0, 0, false).await.unwrap();
            if let Some(profile) = &profile {
                let snapshot = profile.snapshot();
                assert!(!snapshot.overflow);
                assert_eq!(snapshot.workers_active, 0);
                assert_eq!(snapshot.metric(Metric::SmallCasCalls), 1);
                assert_eq!(
                    snapshot.metric(Metric::SmallCasReadBytes),
                    body.len() as u64
                );
                assert_eq!(
                    snapshot.metric(Metric::SmallCasWholeHashBytes),
                    body.len() as u64
                );
                assert_eq!(
                    snapshot.metric(Metric::SmallCasAppendBytes),
                    body.len() as u64
                );
                assert_eq!(snapshot.metric(Metric::OwnerCacheMiss), 1);
                assert_eq!(snapshot.metric(Metric::OwnerCacheHit), 1);
                assert_eq!(snapshot.phases[Phase::CacheInsert as usize].calls, 1);
                assert_eq!(snapshot.metric(Metric::ReplyOwners), 2);
                assert_eq!(
                    snapshot.metric(Metric::ReplyOwnerBytes),
                    2 * body.len() as u64
                );
                assert_eq!(snapshot.metric(Metric::ReplyPayloadCopyBytes), 0);
                assert_eq!(
                    snapshot.operations[Operation::Read as usize]
                        .times
                        .completed,
                    2
                );
                assert_eq!(
                    snapshot.operations[Operation::Read as usize]
                        .times
                        .returned_bytes,
                    2 * body.len() as u64
                );
                let getattr = snapshot.operations[Operation::Getattr as usize].times;
                assert_eq!(getattr.calls, 1);
                assert_eq!(getattr.completed, 1);
                assert_eq!(getattr.errors, 0);
                assert!(snapshot.operations.iter().all(|op| op.times.active == 0));
                assert!(
                    !snapshot.native_kernel_copy_measured && !snapshot.upper_reply_copy_measured
                );
            }
            let held = first.data.clone().slice(17..31);
            drop(first);
            drop(second);
            drop(fs);
            drop(lower);
            drop(profile);
            // Overlay inode drops schedule lower.forget futures that retain
            // the lower layer. Wait for those owners to retire before checking
            // that profiling did not extend their lifetime.
            tokio::time::timeout(std::time::Duration::from_secs(5), async {
                while weak_lower.strong_count() != 0 {
                    tokio::task::yield_now().await;
                }
            })
            .await
            .unwrap();
            if let Some(profile) = weak_profile {
                assert!(profile.upgrade().is_none());
            }
            assert!(budget.usage().output_bytes > 0);
            assert_eq!(held.as_ref(), &body[17..31]);
            drop(held);
            assert_eq!(budget.usage().output_bytes, 0);
            assert_eq!(budget.usage().construction_bytes, 0);
        }
    }

    #[tokio::test]
    async fn local_constructors_share_actual_small_owners_and_preserve_namespace_contracts() {
        let body = vec![0x51; 8192];
        for full in [false, true] {
            let (_temp, store, fs) = local_content_view(&body, "regular", full).await;
            assert!(fs.reader.is_none());
            let scope = fs.local_cas.as_ref().unwrap();
            assert_eq!(scope.access, LocalCasAccess::CallerEstablished);
            let budget = scope.budget.clone();
            assert!(Arc::ptr_eq(&scope.workers, &budget.cas_workers()));
            let baseline = budget.usage();
            let twin = if full {
                Mst2Fuse::from_snapshot_store(store).unwrap()
            } else {
                Mst2Fuse::from_store(store).unwrap()
            };
            let twin_scope = twin.local_cas.as_ref().unwrap();
            let twin_budget = twin_scope.budget.clone();
            assert!(!Arc::ptr_eq(&budget, &twin_budget));
            assert!(!Arc::ptr_eq(&scope.workers, &twin_scope.workers));
            let twin_baseline = twin_budget.usage();
            let inode = local_inode(&fs, "file").await;
            let alias = local_inode(&fs, "alias").await;
            assert_ne!(inode, alias);
            if full {
                assert_eq!(
                    fs.path_state("empty/missing").await.unwrap(),
                    SnapshotPathState::AbsentProven
                );
            } else {
                assert_eq!(
                    fs.path_state("missing").await.unwrap_err().code,
                    SnapshotErrorCode::SnapshotNotReady
                );
            }
            let reply = fs
                .read(Request::default(), inode, inode, 0, body.len() as u32)
                .await
                .unwrap();
            let alias_reply = fs
                .read(Request::default(), alias, alias, 0, body.len() as u32)
                .await
                .unwrap();
            assert_eq!(reply.data.as_ptr(), alias_reply.data.as_ptr());
            assert_eq!(twin_budget.usage(), twin_baseline);
            let twin_inode = local_inode(&twin, "file").await;
            let twin_reply = twin
                .read(
                    Request::default(),
                    twin_inode,
                    twin_inode,
                    0,
                    body.len() as u32,
                )
                .await
                .unwrap();
            assert_ne!(reply.data.as_ptr(), twin_reply.data.as_ptr());
            assert_eq!(twin_reply.data.as_ref(), body.as_slice());
            drop(twin_reply);
            drop(twin);
            assert_eq!(twin_budget.usage().output_bytes, 0);
            let key = ContentKey::new(&crate::snapshot::durable::digest_of(&body), 8192).unwrap();
            let owner = fs
                .state
                .lock()
                .unwrap()
                .store_small
                .as_mut()
                .unwrap()
                .get(key)
                .unwrap();
            assert_eq!(reply.data.as_ptr(), owner.as_bytes().as_ptr());
            drop(owner);
            let state = fs.state.lock().unwrap();
            assert!(state.owned.is_none() && state.online.is_none());
            assert!(state.store_ranges.is_none());
            drop(state);
            let last = reply.data.clone().slice(17..31);
            drop(reply);
            drop(alias_reply);
            let paid = budget.usage();
            assert!(paid.output_bytes > baseline.output_bytes + body.len());
            assert_eq!(paid.construction_bytes, 0);
            drop(fs);
            assert_eq!(
                budget.usage().output_bytes,
                paid.output_bytes - baseline.output_bytes
            );
            assert_eq!(last.as_ref(), &[0x51; 14]);
            drop(last);
            assert_eq!(budget.usage().output_bytes, 0);
        }
    }

    #[tokio::test]
    async fn local_large_replies_retain_real_output_credit_through_clone_and_mount_drop() {
        let body = vec![0x76; crate::snapshot::OBJECT_CAP as usize + 7];
        for full in [false, true] {
            let (_temp, _store, fs) = local_content_view(&body, "regular", full).await;
            let inode = local_inode(&fs, "file").await;
            let budget = fs.local_cas.as_ref().unwrap().budget.clone();
            let baseline = budget.usage();
            let reply = fs
                .read(Request::default(), inode, inode, 4, 4096)
                .await
                .unwrap();
            let pointer = reply.data.as_ptr();
            let paid = budget.usage();
            assert!(paid.output_bytes > baseline.output_bytes + 4096);
            assert_eq!(paid.construction_bytes, 0);
            let clone = reply.data.clone();
            assert_eq!(clone.as_ptr(), pointer);
            assert_eq!(budget.usage(), paid);
            let last = clone.slice(17..31);
            drop(clone);
            drop(reply);
            drop(fs);
            assert_eq!(last.as_ptr(), pointer.wrapping_add(17));
            assert_eq!(last.as_ref(), &[0x76; 14]);
            assert_eq!(
                budget.usage().output_bytes,
                paid.output_bytes - baseline.output_bytes
            );
            assert_eq!(budget.usage().construction_bytes, 0);
            drop(last);
            assert_eq!(budget.usage().output_bytes, 0);
        }
    }

    #[tokio::test]
    async fn local_cold_damage_and_type_errors_are_terminal_and_refund_admission() {
        for full in [false, true] {
            for size in [17, crate::snapshot::OBJECT_CAP as usize + 7] {
                for fault in ["hash", "short", "long", "directory"] {
                    let body = vec![0x57; size];
                    let (_temp, store, fs) = local_content_view(&body, "regular", full).await;
                    let inode = local_inode(&fs, "file").await;
                    let path = local_object(&store, &body);
                    match fault {
                        "hash" => {
                            let mut damaged = body.clone();
                            *damaged.last_mut().unwrap() ^= 1;
                            std::fs::write(&path, damaged).unwrap();
                        }
                        "short" => std::fs::write(&path, &body[..size - 1]).unwrap(),
                        "long" => {
                            let mut damaged = body.clone();
                            damaged.push(1);
                            std::fs::write(&path, damaged).unwrap();
                        }
                        "directory" => {
                            std::fs::remove_file(&path).unwrap();
                            std::fs::create_dir(&path).unwrap();
                        }
                        _ => unreachable!(),
                    }
                    let budget = fs.local_cas.as_ref().unwrap().budget.clone();
                    let baseline = budget.usage();
                    for _ in 0..2 {
                        let error = fs
                            .read(Request::default(), inode, inode, 0, 13)
                            .await
                            .unwrap_err();
                        assert_eq!(i32::from(error), -libc::EIO, "{full} {size} {fault}");
                        assert_eq!(budget.usage(), baseline);
                    }
                    assert!(fs.reader.is_none());
                    assert!(fs.state.lock().unwrap().online.is_none());
                }
            }
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn local_cas_symlink_open_errors_are_terminal_even_with_matching_targets() {
        use std::os::unix::fs::symlink;

        for full in [false, true] {
            for size in [17, crate::snapshot::OBJECT_CAP as usize + 7] {
                let body = vec![0x63; size];
                let (temp, store, fs) = local_content_view(&body, "regular", full).await;
                let inode = local_inode(&fs, "file").await;
                let path = local_object(&store, &body);
                let target = temp.path().join("matching-target");
                std::fs::write(&target, &body).unwrap();
                std::fs::remove_file(&path).unwrap();
                symlink(&target, &path).unwrap();
                let baseline = fs.local_cas.as_ref().unwrap().budget.usage();
                for _ in 0..2 {
                    assert_eq!(
                        i32::from(
                            fs.read(Request::default(), inode, inode, 0, 13)
                                .await
                                .unwrap_err()
                        ),
                        -libc::EIO
                    );
                    assert_eq!(fs.local_cas.as_ref().unwrap().budget.usage(), baseline);
                }
            }
        }
    }

    #[tokio::test]
    async fn local_misses_keep_small_and_readlink_enoent_large_eio_and_empty_eof() {
        for full in [false, true] {
            for size in [17, crate::snapshot::OBJECT_CAP as usize + 7] {
                let body = vec![0x61; size];
                let (_temp, store, fs) = local_content_view(&body, "regular", full).await;
                let inode = local_inode(&fs, "file").await;
                std::fs::remove_file(local_object(&store, &body)).unwrap();
                let budget = fs.local_cas.as_ref().unwrap().budget.clone();
                let baseline = budget.usage();
                for (offset, wanted) in [(size as u64, 13), (u64::MAX, u32::MAX), (0, 0)] {
                    assert!(fs
                        .read(Request::default(), inode, inode, offset, wanted)
                        .await
                        .unwrap()
                        .data
                        .is_empty());
                }
                for _ in 0..2 {
                    let error = fs
                        .read(Request::default(), inode, inode, 0, 13)
                        .await
                        .unwrap_err();
                    let errno = if size <= crate::snapshot::OBJECT_CAP as usize {
                        libc::ENOENT
                    } else {
                        libc::EIO
                    };
                    assert_eq!(i32::from(error), -errno);
                    assert_eq!(budget.usage(), baseline);
                }
                assert!(fs.reader.is_none());
            }
            let (_temp, store, fs) = local_content_view(b"target", "symlink", full).await;
            let link = local_inode(&fs, "file").await;
            std::fs::remove_file(local_object(&store, b"target")).unwrap();
            let baseline = fs.local_cas.as_ref().unwrap().budget.usage();
            for _ in 0..2 {
                assert_eq!(
                    i32::from(fs.readlink(Request::default(), link).await.unwrap_err()),
                    -libc::ENOENT
                );
                assert_eq!(fs.local_cas.as_ref().unwrap().budget.usage(), baseline);
            }
        }
    }

    #[tokio::test]
    async fn file_only_local_symlinks_use_the_modern_target_profile() {
        for body in [Vec::new(), b"bad\0target".to_vec(), vec![b'x'; 4096]] {
            let (_temp, _store, fs) = local_content_view(&body, "symlink", false).await;
            let inode = local_inode(&fs, "file").await;
            assert_eq!(
                i32::from(
                    fs.open(Request::default(), inode, libc::O_RDONLY as u32)
                        .await
                        .unwrap_err()
                ),
                -libc::ELOOP
            );
            let baseline = fs.local_cas.as_ref().unwrap().budget.usage();
            assert_eq!(
                i32::from(fs.readlink(Request::default(), inode).await.unwrap_err()),
                -libc::EIO
            );
            assert_eq!(fs.local_cas.as_ref().unwrap().budget.usage(), baseline);
        }
    }

    #[tokio::test]
    async fn local_persistent_budget_rejects_before_missing_body_open_then_refunds() {
        let (_temp, store, fs) = local_content_view(b"data", "regular", false).await;
        let inode = local_inode(&fs, "file").await;
        let budget = fs.local_cas.as_ref().unwrap().budget.clone();
        let baseline = budget.usage();
        std::fs::remove_file(local_object(&store, b"data")).unwrap();
        let held = budget
            .reserve(
                crate::snapshot::content::BudgetClass::Output,
                128 * 1024 * 1024 - baseline.output_bytes,
            )
            .unwrap();
        let occupied = budget.usage();
        assert_eq!(
            i32::from(
                fs.read(Request::default(), inode, inode, 0, 4)
                    .await
                    .unwrap_err()
            ),
            -libc::EIO
        );
        assert_eq!(budget.usage(), occupied);
        drop(held);
        assert_eq!(budget.usage(), baseline);
        assert_eq!(
            i32::from(
                fs.read(Request::default(), inode, inode, 0, 4)
                    .await
                    .unwrap_err()
            ),
            -libc::ENOENT
        );
        assert_eq!(budget.usage(), baseline);
    }

    #[tokio::test]
    async fn local_held_small_reply_survives_real_cache_eviction_and_mount_drop() {
        use crate::snapshot::durable::{digest_of, ViewMeta};

        let temp = tempfile::tempdir().unwrap();
        let store = Arc::new(DurableStore::open(temp.path()).unwrap());
        let bodies: Vec<_> = (0..66u8)
            .map(|byte| vec![byte; crate::snapshot::OBJECT_CAP as usize])
            .collect();
        let manifest: Vec<_> = bodies
            .iter()
            .enumerate()
            .map(|(index, body)| SnapshotFile {
                rel_path: format!("file{index:03}"),
                fs_kind: "regular".into(),
                size: body.len() as u64,
                content_digest: digest_of(body),
            })
            .collect();
        store
            .hydrate_with(
                &ViewMeta {
                    snapshot_id: "sha256:local-snapshot".into(),
                    namespace_view_id: "sha256:local-view".into(),
                    scope: "/project".into(),
                    lease_id: "local-integrity-test".into(),
                },
                &manifest,
                |file| {
                    let index = file.rel_path[4..].parse::<usize>().unwrap();
                    std::future::ready(Ok(bodies[index].clone()))
                },
            )
            .await
            .unwrap();
        let fs = Mst2Fuse::from_store(store).unwrap();
        let budget = fs.local_cas.as_ref().unwrap().budget.clone();
        let inode = local_inode(&fs, "file000").await;
        let reply = fs
            .read(Request::default(), inode, inode, 0, 32)
            .await
            .unwrap();
        let last = reply.data.clone().slice(17..31);
        drop(reply);
        for index in 1..66 {
            let inode = local_inode(&fs, &format!("file{index:03}")).await;
            drop(
                fs.read(Request::default(), inode, inode, 0, 32)
                    .await
                    .unwrap(),
            );
        }
        let key = ContentKey::new(&manifest[0].content_digest, manifest[0].size).unwrap();
        assert!(fs
            .state
            .lock()
            .unwrap()
            .store_small
            .as_mut()
            .unwrap()
            .get(key)
            .is_none());
        assert_eq!(last.as_ref(), &[0; 14]);
        drop(fs);
        assert!(budget.usage().output_bytes > crate::snapshot::OBJECT_CAP as usize);
        assert_eq!(budget.usage().construction_bytes, 0);
        drop(last);
        assert_eq!(budget.usage().output_bytes, 0);
    }

    #[tokio::test]
    async fn typed_namespace_rejects_file_only_proofs_and_keeps_empty_directory_identity() {
        let legacy = Mst2Fuse::build(None, None, vec![]).unwrap();
        assert_eq!(
            legacy.path_state("missing").await.unwrap_err().code,
            SnapshotErrorCode::SnapshotNotReady
        );
        assert_eq!(
            legacy.path_state("../escape").await.unwrap_err().code,
            SnapshotErrorCode::ScopeInvalid
        );
        let closure = directory_closure();
        let complete = Mst2Fuse::build_snapshot_closure(None, None, &closure).unwrap();
        assert!(matches!(
            complete.path_state("empty").await.unwrap(),
            SnapshotPathState::Present(SnapshotNodeIdentity::Directory { .. })
        ));
        assert_eq!(
            complete.path_state("empty/missing").await.unwrap(),
            SnapshotPathState::AbsentProven
        );
        assert_eq!(
            complete
                .path_state("left/link/child")
                .await
                .unwrap_err()
                .code,
            SnapshotErrorCode::SymlinkTraversal
        );
        assert_eq!(
            complete
                .path_state("left/plain/child")
                .await
                .unwrap_err()
                .code,
            SnapshotErrorCode::NotDirectory
        );
    }

    async fn directory_names(fs: &Mst2Fuse, inode: u64) -> Vec<String> {
        fs.readdir(Request::default(), inode, inode, 0)
            .await
            .unwrap()
            .entries
            .map(|entry| entry.unwrap().name.to_string_lossy().into_owned())
            .collect()
            .await
    }

    #[tokio::test]
    async fn complete_snapshot_preserves_an_empty_scope_root() {
        let mut pages = BTreeMap::new();
        let root = insert_page(&mut pages, &[]);
        let closure = closure_for_pages(root, pages);
        assert!(closure.files().is_empty());
        let fs = Mst2Fuse::build_snapshot_closure(None, None, &closure).unwrap();
        assert_eq!(directory_names(&fs, ROOT_INODE).await, [".", ".."]);
        let attr = fs
            .getattr(Request::default(), ROOT_INODE, None, 0)
            .await
            .unwrap()
            .attr;
        assert_eq!(attr.kind, FileType::Directory);
        let Node::Dir(directory) = fs.node(ROOT_INODE).unwrap() else {
            panic!("scope root is not a directory");
        };
        assert_eq!(directory.parent, ROOT_INODE);
        assert_eq!(
            directory.page_id.as_deref(),
            Some(closure.descriptor().metadata_root.as_str())
        );
    }

    #[tokio::test]
    async fn complete_snapshot_preserves_empty_directories_and_alias_inodes() {
        let closure = directory_closure();
        let fs = Mst2Fuse::build_snapshot_closure(None, None, &closure).unwrap();
        let req = Request::default();
        assert_eq!(
            directory_names(&fs, ROOT_INODE).await,
            [".", "..", "empty", "left", "right"]
        );
        let empty = fs
            .lookup(req, ROOT_INODE, OsStr::new("empty"))
            .await
            .unwrap();
        assert_eq!(empty.attr.kind, FileType::Directory);
        assert_eq!(directory_names(&fs, empty.attr.ino).await, [".", ".."]);
        let left = fs
            .lookup(req, ROOT_INODE, OsStr::new("left"))
            .await
            .unwrap()
            .attr
            .ino;
        let right = fs
            .lookup(req, ROOT_INODE, OsStr::new("right"))
            .await
            .unwrap()
            .attr
            .ino;
        assert_ne!(left, right);
        let left_nested = fs
            .lookup(req, left, OsStr::new("nested"))
            .await
            .unwrap()
            .attr
            .ino;
        let right_nested = fs
            .lookup(req, right, OsStr::new("nested"))
            .await
            .unwrap()
            .attr
            .ino;
        assert_ne!(left_nested, right_nested);
        for (inode, parent, path) in [
            (left_nested, left, "left/nested"),
            (right_nested, right, "right/nested"),
        ] {
            assert_eq!(directory_names(&fs, inode).await, [".", ".."]);
            let entries = fs
                .readdir(req, inode, inode, 0)
                .await
                .unwrap()
                .entries
                .collect::<Vec<_>>()
                .await;
            assert_eq!(entries[1].as_ref().unwrap().inode, parent);
            let Node::Dir(directory) = fs.node(inode).unwrap() else {
                panic!("nested empty directory became a file");
            };
            assert_eq!(directory.path, path);
            let expected = closure
                .directories()
                .iter()
                .find(|directory| directory.rel_path == path)
                .unwrap();
            assert_eq!(
                directory.page_id.as_deref(),
                Some(expected.directory_root.as_str())
            );
        }
        let left_plain = fs
            .lookup(req, left, OsStr::new("plain"))
            .await
            .unwrap()
            .attr
            .ino;
        let right_plain = fs
            .lookup(req, right, OsStr::new("plain"))
            .await
            .unwrap()
            .attr
            .ino;
        assert_ne!(left_plain, right_plain);
        assert_eq!(
            fs.path_state("left/plain").await.unwrap(),
            SnapshotPathState::Present(SnapshotNodeIdentity::Regular {
                size: 4,
                content_digest: crate::snapshot::durable::digest_of(b"data"),
            })
        );
        assert_eq!(
            fs.path_state("right/plain").await.unwrap(),
            SnapshotPathState::Present(SnapshotNodeIdentity::Regular {
                size: 4,
                content_digest: crate::snapshot::durable::digest_of(b"data"),
            })
        );
    }

    #[tokio::test]
    async fn complete_snapshot_preserves_executable_and_symlink_semantics() {
        let closure = directory_closure();
        let temp = tempfile::tempdir().unwrap();
        let store = Arc::new(DurableStore::open(temp.path()).unwrap());
        let view = crate::snapshot::ViewMeta {
            snapshot_id: closure.snapshot_id().into(),
            namespace_view_id: closure.descriptor().namespace_view_id.clone(),
            scope: closure.descriptor().scope.clone(),
            lease_id: "local-integrity-test".into(),
        };
        store
            .hydrate_snapshot_with(&view, &closure, |file| {
                let body = match file.fs_kind.as_str() {
                    "executable" => b"#!/bin/sh\n".as_slice(),
                    "symlink" => b"plain".as_slice(),
                    _ => b"data".as_slice(),
                };
                std::future::ready(Ok(body.to_vec()))
            })
            .await
            .unwrap();
        let fs = Mst2Fuse::from_snapshot_store(store).unwrap();
        let req = Request::default();
        let left = fs
            .lookup(req, ROOT_INODE, OsStr::new("left"))
            .await
            .unwrap()
            .attr
            .ino;
        for (name, kind, permissions) in [
            ("plain", FileType::RegularFile, 0o644),
            ("exec", FileType::RegularFile, 0o755),
            ("link", FileType::Symlink, 0o777),
        ] {
            let attr = fs.lookup(req, left, OsStr::new(name)).await.unwrap().attr;
            assert_eq!(attr.kind, kind);
            assert_eq!(attr.perm, permissions);
        }
        let link = fs
            .lookup(req, left, OsStr::new("link"))
            .await
            .unwrap()
            .attr
            .ino;
        assert_eq!(
            fs.path_state("left/link").await.unwrap(),
            SnapshotPathState::Present(SnapshotNodeIdentity::Symlink {
                size: 5,
                content_digest: crate::snapshot::durable::digest_of(b"plain"),
            })
        );
        let error = fs.open(req, link, libc::O_RDONLY as u32).await.unwrap_err();
        assert_eq!(i32::from(error), -libc::ELOOP);
        assert_eq!(
            fs.readlink(req, link).await.unwrap().data.as_ref(),
            b"plain"
        );
        let listing = fs
            .readdir(req, left, left, 0)
            .await
            .unwrap()
            .entries
            .collect::<Vec<_>>()
            .await;
        assert_eq!(
            listing.iter().find_map(|entry| {
                let entry = entry.as_ref().unwrap();
                (entry.name.as_os_str() == OsStr::new("link")).then_some(entry.kind)
            }),
            Some(FileType::Symlink)
        );
    }

    fn file_view(size: u64) -> Mst2Fuse {
        Mst2Fuse::build(
            None,
            None,
            vec![SnapshotFile {
                rel_path: "file".into(),
                fs_kind: "regular".into(),
                size,
                content_digest: crate::snapshot::durable::digest_of(b"data"),
            }],
        )
        .unwrap()
    }

    #[tokio::test]
    async fn lower_open_rejects_write_flags_without_fetching_content() {
        let (_temp, store, fs) = local_content_view(b"data", "regular", false).await;
        let budget = fs.local_cas.as_ref().unwrap().budget.clone();
        let baseline = budget.usage();
        // Any accidental body open after construction would now fail.
        std::fs::remove_file(local_object(&store, b"data")).unwrap();
        let req = Request::default();
        let inode = fs
            .lookup(req, ROOT_INODE, OsStr::new("file"))
            .await
            .unwrap()
            .attr
            .ino;
        fs.open(req, inode, libc::O_RDONLY as u32).await.unwrap();
        for flags in [
            libc::O_WRONLY,
            libc::O_RDWR,
            libc::O_TRUNC,
            libc::O_RDONLY | libc::O_APPEND,
            libc::O_RDONLY | libc::O_CREAT,
        ] {
            let error = fs.open(req, inode, flags as u32).await.unwrap_err();
            assert_eq!(i32::from(error), -libc::EROFS, "flags {flags}");
        }
        assert_eq!(budget.usage(), baseline);
        assert!(fs
            .state
            .lock()
            .unwrap()
            .store_small
            .as_mut()
            .unwrap()
            .get(ContentKey::new(&crate::snapshot::durable::digest_of(b"data"), 4).unwrap())
            .is_none());
        fs.fsync(req, inode, inode, false).await.unwrap();
    }

    #[tokio::test]
    async fn lower_attributes_use_exact_blocks_and_fixed_times() {
        for (size, blocks) in [(0, 0), (1, 1), (511, 1), (512, 1), (513, 2)] {
            let fs = file_view(size);
            let entry = fs
                .lookup(Request::default(), ROOT_INODE, OsStr::new("file"))
                .await
                .unwrap();
            assert_eq!(entry.attr.size, size);
            assert_eq!(entry.attr.blocks, blocks);
            assert_eq!(entry.attr.atime, asyncfuse::Timestamp::new(0, 0));
            assert_eq!(entry.attr.mtime, asyncfuse::Timestamp::new(0, 0));
            assert_eq!(entry.attr.ctime, asyncfuse::Timestamp::new(0, 0));
        }
    }

    #[tokio::test]
    async fn local_short_content_is_eio_and_true_eof_is_empty() {
        let (_temp, store, fs) = local_content_view(b"data", "regular", false).await;
        let req = Request::default();
        let inode = fs
            .lookup(req, ROOT_INODE, OsStr::new("file"))
            .await
            .unwrap()
            .attr
            .ino;
        let path = local_object(&store, b"data");
        std::fs::write(&path, b"dat").unwrap();
        let error = fs.read(req, inode, inode, 0, 4).await.unwrap_err();
        assert_eq!(i32::from(error), -libc::EIO);
        for (offset, size) in [(4, 10), (u64::MAX, u32::MAX), (0, 0)] {
            assert!(fs
                .read(req, inode, inode, offset, size)
                .await
                .unwrap()
                .data
                .is_empty());
        }
        std::fs::write(&path, b"data").unwrap();
        assert_eq!(
            fs.read(req, inode, inode, 3, u32::MAX)
                .await
                .unwrap()
                .data
                .as_ref(),
            b"a"
        );
    }

    #[tokio::test]
    async fn local_large_ranges_verify_cold_file_and_warm_covering_chunks() {
        // Invoke filesystem operations directly, without a mount or an
        // offline authorization claim.
        let body = vec![0x51; 2 * 1024 * 1024 + 7];
        let (_temp, store, fs) = local_content_view(&body, "regular", false).await;
        let path = local_object(&store, &body);
        let req = Request::default();
        let inode = fs
            .lookup(req, ROOT_INODE, OsStr::new("file"))
            .await
            .unwrap()
            .attr
            .ino;
        // Cold construction must reject an unread bad tail and expose no
        // fact. Restore the body and retry before exercising warm semantics.
        let mut corrupt = body.clone();
        *corrupt.last_mut().unwrap() ^= 1;
        std::fs::write(&path, &corrupt).unwrap();
        assert_eq!(
            i32::from(fs.read(req, inode, inode, 0, 13).await.unwrap_err()),
            -libc::EIO
        );
        std::fs::write(&path, &body).unwrap();
        assert_eq!(
            fs.read(req, inode, inode, 0, 13)
                .await
                .unwrap()
                .data
                .as_ref(),
            &body[..13]
        );
        std::fs::write(&path, &corrupt).unwrap();
        assert_eq!(
            fs.read(req, inode, inode, 0, 13)
                .await
                .unwrap()
                .data
                .as_ref(),
            &body[..13]
        );
        assert_eq!(
            i32::from(
                fs.read(req, inode, inode, body.len() as u64 - 5, 13)
                    .await
                    .unwrap_err()
            ),
            -libc::EIO
        );
        for corrupt_at in [4, 1024 * 1024 - 1] {
            let mut corrupt = body.clone();
            corrupt[corrupt_at] ^= 1;
            std::fs::write(&path, corrupt).unwrap();
            let error = fs.read(req, inode, inode, 0, 13).await.unwrap_err();
            assert_eq!(i32::from(error), -libc::EIO);
        }
        std::fs::write(&path, &body).unwrap();
        assert_eq!(
            fs.read(req, inode, inode, body.len() as u64 - 5, 13)
                .await
                .unwrap()
                .data
                .as_ref(),
            &body[body.len() - 5..]
        );
    }

    #[test]
    fn unavailable_view_does_not_become_a_negative_path_entry() {
        use crate::snapshot::{SnapshotError, SnapshotErrorCode};
        for (code, errno) in [
            (SnapshotErrorCode::ViewNotFound, libc::EIO),
            (SnapshotErrorCode::SnapshotGone, libc::ESTALE),
            (SnapshotErrorCode::LeaseExpired, libc::ESTALE),
            (SnapshotErrorCode::ScopeForbidden, libc::EACCES),
            (SnapshotErrorCode::Unauthenticated, libc::EACCES),
            (SnapshotErrorCode::LeaseUnknown, libc::EACCES),
        ] {
            assert_eq!(
                i32::from(io_err(SnapshotError::new(code, "unavailable"))),
                -errno
            );
        }
        assert_eq!(
            i32::from(io_err(SnapshotError::new(
                SnapshotErrorCode::PathNotFound,
                "absent"
            ))),
            -libc::ENOENT
        );
    }
}
