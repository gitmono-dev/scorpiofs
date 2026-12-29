use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    fs,
    future::Future,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex as StdMutex,
    },
    time::{Duration, Instant},
};

use tokio::{
    sync::{Mutex, OwnedSemaphorePermit, Semaphore},
    task::JoinHandle,
};
use tracing::Instrument;

use super::{mount::WorkspaceMount, observation::WorkspaceObserver, types::*};
use crate::snapshot::{
    fuse::Mst2Fuse,
    stage::{trace_async, trace_blocking, trace_sync},
    upper_diff::{scan_upper, DiffLimits},
    CacheLimits, CompletionKind, DurableStore, HydrateReport, LocalPinState, MetadataProofLimits,
    Mst2Client, PhaseTimings, SnapshotError, SnapshotErrorCode, SnapshotReader,
};

pub struct WorkspaceConfig {
    pub workspace_root: PathBuf,
    pub cache_root: PathBuf,
    pub max_workspaces: usize,
    pub max_operations: usize,
    pub max_hydrations: usize,
    pub lease_seconds: u64,
    pub metadata_limits: MetadataProofLimits,
    pub diff_limits: DiffLimits,
    pub cache_limits: CacheLimits,
    /// Explicit local diagnostic switch; ordinary serving allocates no profiler.
    pub read_profile: bool,
}

impl WorkspaceConfig {
    pub fn new(workspace_root: PathBuf, cache_root: PathBuf) -> Self {
        Self {
            workspace_root,
            cache_root,
            max_workspaces: 32,
            max_operations: 64,
            max_hydrations: 2,
            lease_seconds: 300,
            metadata_limits: MetadataProofLimits::default(),
            diff_limits: DiffLimits::default(),
            cache_limits: CacheLimits::default(),
            read_profile: false,
        }
    }
}

#[derive(serde::Serialize)]
pub(crate) struct WorkspaceReadProfile {
    pub workspace_id: String,
    pub generation: String,
    pub profile: crate::util::read_profile::ProfileSnapshot,
}

struct Runtime {
    read_profile: Option<Arc<crate::util::read_profile::ReadProfile>>,
    reader: Option<SnapshotReader>,
    store: Option<Arc<DurableStore>>,
    lower: Option<Arc<Mst2Fuse>>,
    mount: Option<WorkspaceMount>,
    mount_state: MountState,
    hydration_state: HydrationState,
    started_at: Instant,
    phase_timings: Arc<StdMutex<PhaseTimings>>,
    hydrate: Option<JoinHandle<Result<HydrateReport, SnapshotError>>>,
    directory_identity: Option<(u64, u64)>,
    upper_identity: Option<(u64, u64)>,
    mountpoint_identity: Option<(u64, u64)>,
    upper_removed: bool,
    mountpoint_removed: bool,
    last_error: Option<String>,
}

impl Default for Runtime {
    fn default() -> Self {
        Self {
            read_profile: None,
            reader: None,
            store: None,
            lower: None,
            mount: None,
            mount_state: MountState::Creating,
            hydration_state: HydrationState::Idle,
            started_at: Instant::now(),
            phase_timings: Arc::new(StdMutex::new(PhaseTimings::new())),
            hydrate: None,
            directory_identity: None,
            upper_identity: None,
            mountpoint_identity: None,
            upper_removed: false,
            mountpoint_removed: false,
            last_error: None,
        }
    }
}

struct Workspace {
    id: String,
    generation: String,
    directory: PathBuf,
    upper: PathBuf,
    mountpoint: PathBuf,
    runtime: Mutex<Runtime>,
    _capacity: OwnedSemaphorePermit,
}

/// Initial policy creation and owner registration use nonblocking filesystem
/// locks. Queue only same-scope bindings in this service; external contention
/// (including collection) still returns the original error.
#[derive(Default)]
struct ScopeBindings(StdMutex<HashMap<PathBuf, std::sync::Weak<Mutex<()>>>>);

impl ScopeBindings {
    async fn acquire(&self, scope: &Path) -> tokio::sync::OwnedMutexGuard<()> {
        let gate = {
            let mut gates = self.0.lock().unwrap();
            // Only active bindings need keys, independent of historical scopes.
            gates.retain(|_, gate| gate.strong_count() != 0);
            if let Some(gate) = gates.get(scope).and_then(std::sync::Weak::upgrade) {
                gate
            } else {
                let gate = Arc::new(Mutex::new(()));
                gates.insert(scope.to_owned(), Arc::downgrade(&gate));
                gate
            }
        };
        gate.lock_owned().await
    }
}

/// Independent v3 ownership; no dictionary, Antares service or in-place
/// refresh is constructed. Different entries have independent lifecycle locks.
pub struct WorkspaceService {
    client: Mst2Client,
    config: WorkspaceConfig,
    entries: StdMutex<HashMap<String, Arc<Workspace>>>,
    scope_bindings: ScopeBindings,
    workspace_capacity: Arc<Semaphore>,
    operations: Arc<Semaphore>,
    hydrations: Arc<Semaphore>,
    shutting_down: AtomicBool,
    cache_worker_started: AtomicBool,
    async_hints: bool,
    observer: Option<Arc<WorkspaceObserver>>,
}

impl WorkspaceService {
    pub fn new(client: Mst2Client, config: WorkspaceConfig) -> Result<Arc<Self>, WorkspaceError> {
        Self::new_with_options(client, config, None, false)
    }

    pub fn new_with_observer(
        client: Mst2Client,
        config: WorkspaceConfig,
        observer: Arc<WorkspaceObserver>,
    ) -> Result<Arc<Self>, WorkspaceError> {
        Self::new_with_options(client, config, Some(observer), false)
    }

    pub(crate) fn new_with_options(
        client: Mst2Client,
        mut config: WorkspaceConfig,
        observer: Option<Arc<WorkspaceObserver>>,
        async_hints: bool,
    ) -> Result<Arc<Self>, WorkspaceError> {
        if config.max_workspaces == 0
            || config.max_operations == 0
            || config.max_hydrations == 0
            || config.max_workspaces > 4096
            || config.max_operations > 65536
            || config.max_hydrations > 4096
            || config.lease_seconds == 0
        {
            return Err(WorkspaceError::new(
                "INVALID_CONFIG",
                "workspace capacities must be positive",
            ));
        }
        config.workspace_root = prepare_root(&config.workspace_root)?;
        config.cache_root = prepare_root(&config.cache_root)?;
        Ok(Arc::new(Self {
            scope_bindings: ScopeBindings::default(),
            workspace_capacity: Arc::new(Semaphore::new(config.max_workspaces)),
            operations: Arc::new(Semaphore::new(config.max_operations)),
            hydrations: Arc::new(Semaphore::new(config.max_hydrations)),
            client,
            config,
            entries: StdMutex::new(HashMap::new()),
            shutting_down: AtomicBool::new(false),
            cache_worker_started: AtomicBool::new(false),
            async_hints,
            observer,
        }))
    }

    fn start_cache_worker(self: &Arc<Self>) {
        if self.cache_worker_started.swap(true, Ordering::AcqRel) {
            return;
        }
        let service = Arc::downgrade(self);
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(Duration::from_secs(30));
            interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            let mut last_scope = None::<PathBuf>;
            let mut owners = BTreeMap::<PathBuf, String>::new();
            loop {
                interval.tick().await;
                let Some(service) = service.upgrade() else {
                    break;
                };
                if service.shutting_down.load(Ordering::Acquire) {
                    break;
                }
                let Ok(permit) = service.operations.clone().try_acquire_owned() else {
                    continue;
                };
                let entries = service.cache_entries();
                let mut scopes = BTreeSet::new();
                for entry in entries {
                    let Ok(runtime) = entry.runtime.try_lock() else {
                        continue;
                    };
                    if let Some(store) = &runtime.store {
                        if let Some(scope) = store.content_dir().parent() {
                            scopes.insert(scope.to_path_buf());
                        }
                    }
                }
                owners.retain(|scope, _| scopes.contains(scope));
                let next = scopes
                    .iter()
                    .find(|scope| last_scope.as_ref().is_none_or(|last| *scope > last))
                    .or_else(|| scopes.first())
                    .cloned();
                if let Some(scope) = next {
                    let next_owner = service
                        .maintain_cache_scope(&scope, owners.get(&scope).map(String::as_str))
                        .await;
                    if let Some(owner) = next_owner {
                        owners.insert(scope.clone(), owner);
                    }
                    last_scope = Some(scope);
                }
                // Shutdown joins this actual maintenance, including promotion
                // and collector blocking jobs, through the operation permit.
                drop(permit);
            }
        });
    }

    fn cache_entries(&self) -> Vec<Arc<Workspace>> {
        let mut entries: Vec<_> = self.entries.lock().unwrap().values().cloned().collect();
        entries.sort_unstable_by(|a, b| a.id.cmp(&b.id));
        entries
    }

    /// One scope and at most eight owner promotions per invocation. Busy and
    /// unknown owners remain protected by the collector, and the background
    /// cursor revisits them without holding another workspace's runtime lock.
    async fn maintain_cache_scope(&self, scope: &Path, after: Option<&str>) -> Option<String> {
        match super::cache::pressure(scope.to_path_buf()).await {
            Ok(true) => {}
            Ok(false) | Err(_) => return None,
        }
        let entries = self.cache_entries();
        let start = after.map_or(0, |last| {
            entries.partition_point(|entry| entry.id.as_str() <= last)
        });
        let mut visited = 0usize;
        let mut last = None;
        for entry in entries[start..].iter().chain(entries[..start].iter()) {
            if visited == 8 {
                break;
            }
            let Ok(runtime) = entry.runtime.try_lock() else {
                continue;
            };
            let (Some(store), Some(reader)) = (&runtime.store, &runtime.reader) else {
                continue;
            };
            if store.content_dir().parent() != Some(scope) || runtime.upper_removed {
                continue;
            }
            visited += 1;
            last = Some(entry.id.clone());
            if let Err(error) =
                super::cache::promote(store.clone(), reader, self.config.cache_limits).await
            {
                tracing::debug!(target: "scorpiofs::workspace::performance", code = ?error.code,
                    "cache root promotion deferred; owner remains protected");
            }
        }
        match super::cache::collect(scope.to_path_buf()).await {
            Ok(report) => tracing::debug!(target: "scorpiofs::workspace::performance",
                scanned_entries = report.scanned_entries, deleted_entries = report.deleted_entries,
                deleted_bytes = report.deleted_bytes, "bounded cache collection completed"),
            Err(error) => {
                tracing::debug!(target: "scorpiofs::workspace::performance", code = ?error.code,
                "cache collection deferred without retiring owners")
            }
        }
        last
    }

    pub(crate) async fn read_profile(
        &self,
        id: &str,
    ) -> Result<WorkspaceReadProfile, WorkspaceError> {
        if !self.config.read_profile {
            return Err(WorkspaceError::new(
                "WORKSPACE_NOT_FOUND",
                "read profiling is disabled",
            ));
        }
        let workspace = self.find(id)?;
        let runtime = workspace.runtime.lock().await;
        let profile = runtime.read_profile.as_ref().ok_or_else(|| {
            WorkspaceError::new("WORKSPACE_NOT_READY", "read profiler is not initialized")
        })?;
        Ok(WorkspaceReadProfile {
            workspace_id: workspace.id.clone(),
            generation: workspace.generation.clone(),
            profile: profile.snapshot(),
        })
    }

    fn find(&self, id: &str) -> Result<Arc<Workspace>, WorkspaceError> {
        self.entries
            .lock()
            .unwrap()
            .get(id)
            .cloned()
            .ok_or_else(|| WorkspaceError::new("WORKSPACE_NOT_FOUND", "unknown workspace"))
    }

    async fn owned<T, F>(&self, future: F) -> Result<T, WorkspaceError>
    where
        T: Send + 'static,
        F: Future<Output = Result<T, WorkspaceError>> + Send + 'static,
    {
        let permit = self.operations.clone().try_acquire_owned().map_err(|_| {
            WorkspaceError::new("WORKSPACE_BUSY", "workspace operation capacity exhausted")
        })?;
        if self.shutting_down.load(Ordering::Acquire) {
            return Err(WorkspaceError::new(
                "WORKSPACE_BUSY",
                "workspace service is shutting down",
            ));
        }
        // Control operations finish under an owned, bounded task when their
        // HTTP caller disappears. Native read/write hot paths remain inline.
        tokio::spawn(async move {
            let _permit = permit;
            future.await
        })
        .await
        .map_err(|_| {
            WorkspaceError::new(
                "WORKSPACE_UNKNOWN",
                "workspace operation terminated unexpectedly",
            )
        })?
    }

    pub async fn create(
        self: &Arc<Self>,
        request: CreateWorkspace,
    ) -> Result<WorkspaceStatus, WorkspaceError> {
        if self.shutting_down.load(Ordering::Acquire) {
            return Err(WorkspaceError::new(
                "WORKSPACE_BUSY",
                "workspace service is shutting down",
            ));
        }
        self.start_cache_worker();
        let capacity = self
            .workspace_capacity
            .clone()
            .try_acquire_owned()
            .map_err(|_| WorkspaceError::new("WORKSPACE_BUSY", "workspace capacity exhausted"))?;
        let service = self.clone();
        self.owned(async move {
            let id = uuid::Uuid::new_v4().to_string();
            let directory = service.config.workspace_root.join(&id);
            let workspace = Arc::new(Workspace {
                id: id.clone(),
                generation: uuid::Uuid::new_v4().to_string(),
                upper: directory.join("upper"),
                mountpoint: directory.join("mount"),
                directory,
                runtime: Mutex::new(Runtime::default()),
                _capacity: capacity,
            });
            service
                .entries
                .lock()
                .unwrap()
                .insert(id, workspace.clone());
            let mut runtime = workspace.runtime.lock().await;
            runtime.read_profile = service
                .config
                .read_profile
                .then(crate::util::read_profile::ReadProfile::new);
            let result = service.prepare(&workspace, &mut runtime, &request).await;
            if let Err(error) = result {
                runtime.mount_state = MountState::Failed;
                runtime.phase_timings.lock().unwrap().mark_verify_failed();
                runtime.last_error = Some(error.to_string());
                // Retain every partial native/cache owner for observable retry.
                return Err(WorkspaceError::new(
                    error.code,
                    format!("workspace {}: {}", workspace.id, error.message),
                ));
            }
            service.observe(&workspace, &mut runtime, false).await
        })
        .await
    }

    async fn prepare(
        &self,
        workspace: &Workspace,
        runtime: &mut Runtime,
        request: &CreateWorkspace,
    ) -> Result<(), WorkspaceError> {
        let span = tracing::debug_span!(
            target: "scorpiofs::workspace::performance",
            "workspace_operation",
            workspace_id = %workspace.id,
            generation = %workspace.generation,
            operation = "prepare"
        );
        self.prepare_inner(workspace, runtime, request)
            .instrument(span)
            .await
    }

    async fn prepare_inner(
        &self,
        workspace: &Workspace,
        runtime: &mut Runtime,
        request: &CreateWorkspace,
    ) -> Result<(), WorkspaceError> {
        let full_permit = if matches!(request.delivery, WorkspaceDelivery::Full) {
            Some(self.hydrations.clone().try_acquire_owned().map_err(|_| {
                WorkspaceError::new("WORKSPACE_BUSY", "hydration capacity exhausted")
            })?)
        } else {
            None
        };
        let resolve_request = request.resolve_request(self.config.lease_seconds);
        let (reader, receipt) = if let Some(observer) = &self.observer {
            let logical_id = observer.logical_id(&workspace.id);
            let (reader, receipt) = trace_async(
                "resolve",
                SnapshotReader::resolve_request_observed(
                    self.client.clone(),
                    &resolve_request,
                    &logical_id,
                ),
            )
            .await?;
            (reader, Some(receipt))
        } else {
            (
                trace_async(
                    "resolve",
                    SnapshotReader::resolve_request(self.client.clone(), &resolve_request),
                )
                .await?,
                None,
            )
        };
        runtime.reader = Some(reader.clone());
        let scope = reader
            .authorized_context()
            .scope_cache_dir(&self.config.cache_root);
        self.maintain_cache_scope(&scope, None).await;
        let cache_root = self.config.cache_root.clone();
        let cache_limits = self.config.cache_limits;
        let id = workspace.id.clone();
        let fixed = reader.clone();
        let binding = self.scope_bindings.acquire(&scope).await;
        let store = Arc::new(
            trace_blocking("store_bind", move || {
                // Keep the guard in the actual IO job if its waiter is cancelled.
                let _binding = binding;
                trace_sync("store_bind_work", || {
                    let mut store = DurableStore::open_for_workspace_with_cache_limits(
                        cache_root, &id, &fixed, cache_limits,
                    )?;
                    if tracing::enabled!(target: "scorpiofs::workspace::performance", tracing::Level::DEBUG) {
                        store.enable_verification_meters();
                    }
                    Ok::<_, SnapshotError>(store)
                })
            })
            .await
            .map_err(|_| WorkspaceError::new("WORKSPACE_UNKNOWN", "cache binding task failed"))??,
        );
        runtime.store = Some(store.clone());
        if let (Some(observer), Some(receipt)) = (&self.observer, &receipt) {
            observer.record_binding(
                &workspace.id,
                &workspace.generation,
                &reader,
                receipt,
                &store,
                &self.config.cache_root,
            );
        }
        // Lazy admission binds only the immutable metadata root identity.
        // Full delivery keeps the eager root proof so hydration failures are
        // reported by create; lazy mounts prove a directory on first access.
        let lower = Arc::new(
            (if matches!(request.delivery, WorkspaceDelivery::Lazy) {
                trace_async(
                    "root_metadata_bind",
                    Mst2Fuse::from_reader_lazy_deferred(
                        reader,
                        Some(store),
                        self.config.metadata_limits,
                    ),
                )
                .await?
                .with_async_hints(self.async_hints)
            } else {
                trace_async(
                    "root_metadata_proof",
                    Mst2Fuse::from_reader_lazy_with_limits(
                        reader,
                        Some(store),
                        self.config.metadata_limits,
                    ),
                )
                .await?
            })
            .with_read_profile(runtime.read_profile.clone()),
        );
        runtime.lower = Some(lower.clone());
        trace_sync("private_paths_prepare", || {
            use std::os::unix::fs::DirBuilderExt;
            fs::DirBuilder::new()
                .mode(0o700)
                .create(&workspace.directory)?;
            runtime.directory_identity = Some(directory_identity(&workspace.directory)?);
            initialize_workspace_directory(&workspace.directory, 0o700)?;
            // The scaffold has the fixed lower's synthesized root mode/owner.
            // Do not derive it from umask: a later root chmod/chown is a real edit.
            fs::DirBuilder::new().mode(0o700).create(&workspace.upper)?;
            runtime.upper_identity = Some(directory_identity(&workspace.upper)?);
            initialize_workspace_directory(&workspace.upper, 0o755)?;
            fs::DirBuilder::new()
                .mode(0o700)
                .create(&workspace.mountpoint)?;
            runtime.mountpoint_identity = Some(directory_identity(&workspace.mountpoint)?);
            initialize_workspace_directory(&workspace.mountpoint, 0o755)?;
            check_private_paths(workspace, runtime)?;
            check_retired_mountpoint(workspace, runtime)?;
            Ok::<_, WorkspaceError>(())
        })?;
        runtime.mount = Some(
            trace_async(
                "native_mount_prepare",
                WorkspaceMount::new(lower, &workspace.upper, workspace.mountpoint.clone()),
            )
            .await?,
        );
        check_private_paths(workspace, runtime)?;
        check_retired_mountpoint(workspace, runtime)?;
        trace_async(
            "native_mount_ready",
            runtime.mount.as_mut().unwrap().mount(),
        )
        .await?;
        check_private_paths(workspace, runtime)?;
        runtime.mount_state = MountState::Mounted;
        {
            let elapsed_ms = runtime
                .started_at
                .elapsed()
                .as_millis()
                .min(u64::MAX as u128) as u64;
            let mut timings = runtime.phase_timings.lock().unwrap();
            timings.record_mount(elapsed_ms);
            timings.record_first_useful(elapsed_ms);
            tracing::debug!(
                target: "scorpiofs::workspace::performance",
                phase_timings = ?*timings,
                "workspace mount phase timings"
            );
        }
        if let Some(permit) = full_permit {
            spawn_hydrate(workspace, runtime, permit);
        }
        Ok(())
    }

    fn start_hydrate_locked(
        &self,
        workspace: &Workspace,
        runtime: &mut Runtime,
    ) -> Result<(), WorkspaceError> {
        if runtime.hydrate.is_some() {
            return Ok(());
        }
        if runtime.mount_state != MountState::Mounted {
            return Err(WorkspaceError::new(
                "WORKSPACE_NOT_READY",
                "workspace is not mounted",
            ));
        }
        let permit =
            self.hydrations.clone().try_acquire_owned().map_err(|_| {
                WorkspaceError::new("WORKSPACE_BUSY", "hydration capacity exhausted")
            })?;
        spawn_hydrate(workspace, runtime, permit);
        Ok(())
    }

    pub async fn start_hydrate(
        self: &Arc<Self>,
        id: &str,
    ) -> Result<WorkspaceStatus, WorkspaceError> {
        let workspace = self.find(id)?;
        let service = self.clone();
        self.owned(async move {
            let mut runtime = workspace.runtime.lock().await;
            reconcile_hydrate(&mut runtime, false).await;
            service.start_hydrate_locked(&workspace, &mut runtime)?;
            service.observe(&workspace, &mut runtime, false).await
        })
        .await
    }

    pub async fn cancel_hydrate(
        self: &Arc<Self>,
        id: &str,
    ) -> Result<WorkspaceStatus, WorkspaceError> {
        let workspace = self.find(id)?;
        let service = self.clone();
        self.owned(async move {
            let mut runtime = workspace.runtime.lock().await;
            reconcile_hydrate(&mut runtime, true).await;
            service.observe(&workspace, &mut runtime, false).await
        })
        .await
    }

    pub async fn release_local_pin(
        self: &Arc<Self>,
        id: &str,
    ) -> Result<crate::snapshot::ReleaseLocalPinReceipt, WorkspaceError> {
        let workspace = self.find(id)?;
        let span = tracing::debug_span!(
            target: "scorpiofs::workspace::performance",
            "workspace_operation",
            workspace_id = %workspace.id,
            generation = %workspace.generation,
            operation = "release_local_pin"
        );
        self.owned(
            async move {
                let mut runtime = workspace.runtime.lock().await;
                reconcile_hydrate(&mut runtime, true).await;
                let store = runtime
                    .store
                    .as_ref()
                    .ok_or_else(|| {
                        WorkspaceError::new("WORKSPACE_NOT_READY", "workspace has no fixed store")
                    })?
                    .clone();
                let result = trace_blocking("local_pin_release", move || {
                    let result = trace_sync("local_pin_release_work", || store.release_local_pin());
                    store.trace_verification_meters("release_local_pin");
                    result
                })
                .await
                .map_err(|_| {
                    WorkspaceError::new("WORKSPACE_UNKNOWN", "pin revocation task failed")
                })??;
                runtime.hydration_state = HydrationState::Idle;
                Ok(result)
            }
            .instrument(span),
        )
        .await
    }

    pub async fn status(self: &Arc<Self>, id: &str) -> Result<WorkspaceStatus, WorkspaceError> {
        let workspace = self.find(id)?;
        let service = self.clone();
        self.owned(async move {
            let mut runtime = workspace.runtime.lock().await;
            service.observe(&workspace, &mut runtime, true).await
        })
        .await
    }

    pub async fn list(self: &Arc<Self>) -> Result<Vec<WorkspaceStatus>, WorkspaceError> {
        let entries: Vec<_> = self.entries.lock().unwrap().values().cloned().collect();
        let service = self.clone();
        self.owned(async move {
            let mut result = Vec::with_capacity(entries.len());
            for workspace in entries {
                let mut runtime = workspace.runtime.lock().await;
                // Listing does not block native writes for a full upper scan.
                result.push(service.observe(&workspace, &mut runtime, false).await?);
            }
            Ok(result)
        })
        .await
    }

    async fn observe(
        &self,
        workspace: &Workspace,
        runtime: &mut Runtime,
        scan: bool,
    ) -> Result<WorkspaceStatus, WorkspaceError> {
        let span = tracing::debug_span!(
            target: "scorpiofs::workspace::performance",
            "workspace_operation",
            workspace_id = %workspace.id,
            generation = %workspace.generation,
            operation = "observe"
        );
        self.observe_inner(workspace, runtime, scan)
            .instrument(span)
            .await
    }

    async fn observe_inner(
        &self,
        workspace: &Workspace,
        runtime: &mut Runtime,
        scan: bool,
    ) -> Result<WorkspaceStatus, WorkspaceError> {
        reconcile_hydrate(runtime, false).await;
        if runtime.mount_state == MountState::Mounted {
            let ready = match &runtime.mount {
                Some(mount) => trace_async("native_readiness_check", mount.is_ready()).await,
                None => Ok(false),
            };
            if !matches!(ready, Ok(true)) {
                runtime.mount_state = MountState::Failed;
                runtime.last_error = Some(match ready {
                    Err(error) => error.to_string(),
                    _ => "workspace native mount is no longer ready".into(),
                });
            }
        }
        let local_pin_state = if runtime.hydrate.is_some() {
            // The admitted task may still be acquiring its publication lock.
            // An observation must not take that lock first and fail hydration.
            // Audit the durable guarantee only after joining the owned task.
            PinState::Unknown
        } else if let Some(store) = &runtime.store {
            let store = store.clone();
            match trace_blocking("local_pin_audit", move || {
                let result = trace_sync("local_pin_audit_work", || store.local_pin_state());
                store.trace_verification_meters("observation");
                result
            })
            .await
            {
                Ok(Ok(LocalPinState::Complete(CompletionKind::FullSnapshot))) => {
                    PinState::CompleteSnapshot
                }
                Ok(Ok(LocalPinState::Complete(CompletionKind::FileClosure))) => {
                    PinState::FileClosureOnly
                }
                Ok(Ok(LocalPinState::Incomplete)) => PinState::Incomplete,
                Ok(Ok(LocalPinState::Revoking { .. })) => PinState::Revoking,
                Ok(Ok(LocalPinState::Revoked { .. })) => PinState::Released,
                _ => PinState::Unknown,
            }
        } else {
            PinState::Unknown
        };
        // A task's success alone is not the current durable guarantee: release,
        // damaged markers or a busy audit can invalidate the local observation.
        if runtime.hydration_state == HydrationState::Complete
            && local_pin_state != PinState::CompleteSnapshot
        {
            runtime.hydration_state = HydrationState::Idle;
        }
        // Hydration owns the lower snapshot and may materialize many files at
        // once. A status poll during that task must not repeatedly walk the
        // entire private upper; the durable pin result remains Unknown until
        // reconcile_hydrate joins the task, after which the next status does a
        // complete dirty scan. This keeps polling overhead out of the update
        // latency while preserving the final dirty-state proof.
        let dirty_state = if scan && runtime.hydrate.is_none() {
            match trace_async("upper_scan", self.dirty(workspace, runtime)).await {
                Ok(state) => state,
                Err(error) => {
                    runtime.last_error = Some(error.to_string());
                    DirtyState::Unknown
                }
            }
        } else {
            DirtyState::Unknown
        };
        let lease_state = match runtime
            .reader
            .as_ref()
            .map(SnapshotReader::local_lease_status)
        {
            None => LeaseState::NotResolved,
            Some(Ok(())) => LeaseState::GrantedLocally,
            Some(Err(error)) if error.code == SnapshotErrorCode::LeaseExpired => {
                LeaseState::Expired
            }
            Some(Err(_)) => LeaseState::Failed,
        };
        Ok(WorkspaceStatus {
            workspace_id: workspace.id.clone(),
            generation: workspace.generation.clone(),
            snapshot_id: runtime.reader.as_ref().map(|r| r.snapshot_id().into()),
            mountpoint: workspace.mountpoint.display().to_string(),
            mount_state: runtime.mount_state,
            metadata_ready: runtime.mount_state == MountState::Mounted,
            hydration_state: runtime.hydration_state,
            dirty_state,
            lease_state,
            local_pin_state,
            last_error: runtime.last_error.clone(),
        })
    }

    async fn dirty(
        &self,
        workspace: &Workspace,
        runtime: &Runtime,
    ) -> Result<DirtyState, WorkspaceError> {
        check_private_paths(workspace, runtime)?;
        let state = self.dirty_inner(workspace, runtime).await?;
        check_private_paths(workspace, runtime)?;
        Ok(state)
    }

    async fn dirty_inner(
        &self,
        workspace: &Workspace,
        runtime: &Runtime,
    ) -> Result<DirtyState, WorkspaceError> {
        if runtime.upper_removed {
            return match fs::symlink_metadata(&workspace.upper) {
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(DirtyState::Clean),
                _ => Err(WorkspaceError::new(
                    "WORKSPACE_UNKNOWN",
                    "removed private upper reappeared",
                )),
            };
        }
        if let (Some(lower), Some(mount)) = (&runtime.lower, &runtime.mount) {
            let pause = mount.fence().pause().await?;
            let diff = scan_upper(lower, &workspace.upper, &pause, self.config.diff_limits).await?;
            pause.ensure_certain()?;
            return Ok(if diff.is_clean() {
                DirtyState::Clean
            } else {
                DirtyState::Dirty
            });
        }
        // No native overlay was exposed on a failed preparation. A host-side
        // edit still counts: use the same bounded scan, including root owner,
        // mode and xattrs. The empty fence has no native writers to retire.
        match fs::symlink_metadata(&workspace.upper) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(DirtyState::Clean),
            Ok(meta) if meta.is_dir() && !meta.file_type().is_symlink() => {
                let Some(lower) = &runtime.lower else {
                    return Ok(DirtyState::Unknown);
                };
                let fence = crate::util::mutation_fence::MutationFence::new(1);
                let pause = fence.pause().await?;
                let diff =
                    scan_upper(lower, &workspace.upper, &pause, self.config.diff_limits).await?;
                pause.ensure_certain()?;
                Ok(if diff.is_clean() {
                    DirtyState::Clean
                } else {
                    DirtyState::Dirty
                })
            }
            _ => Ok(DirtyState::Unknown),
        }
    }

    pub async fn destroy(
        self: &Arc<Self>,
        id: &str,
        policy: DestroyWorkspace,
    ) -> Result<(), WorkspaceError> {
        let workspace = self.find(id)?;
        let service = self.clone();
        self.owned(async move {
            let mut runtime = workspace.runtime.lock().await;
            check_private_paths(&workspace, &runtime)?;
            if let (Some(lower), Some(mount)) = (&runtime.lower, &runtime.mount) {
                let mut pause = mount.fence().pause().await?;
                if runtime.upper_removed {
                    refuse_dirty(service.dirty_removed_upper(&workspace)?, policy)?;
                } else {
                    let diff =
                        scan_upper(lower, &workspace.upper, &pause, service.config.diff_limits)
                            .await?;
                    check_private_paths(&workspace, &runtime)?;
                    refuse_dirty(
                        if diff.is_clean() {
                            DirtyState::Clean
                        } else {
                            DirtyState::Dirty
                        },
                        policy,
                    )?;
                }
                pause.seal()?;
            } else {
                refuse_dirty(service.dirty(&workspace, &runtime).await?, policy)?;
            }
            reconcile_hydrate(&mut runtime, true).await;
            runtime.mount_state = MountState::Retiring;
            if let Some(mount) = &mut runtime.mount {
                if let Err(error) = mount.unmount().await {
                    runtime.last_error = Some(error.to_string());
                    return Err(error.into());
                }
            }
            runtime.mount_state = MountState::Unmounted;
            // Final check follows native owner retirement and explicit recovery.
            // A late dirty result preserves upper and owner for explicit discard.
            refuse_dirty(service.dirty(&workspace, &runtime).await?, policy)?;
            check_retired_mountpoint(&workspace, &runtime)?;
            if let Some(store) = &runtime.store {
                // `reconcile_hydrate(..., true)` aborts the async hydration task,
                // which may still have an in-flight `spawn_blocking` call releasing
                // `TRANSACTION_LOCK`. Wait briefly for that transaction guard to drop
                // before failing pin revocation with `SnapshotNotReady`.
                let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
                loop {
                    let store = store.clone();
                    match tokio::task::spawn_blocking(move || store.release_local_pin())
                        .await
                        .map_err(|_| {
                            WorkspaceError::new("WORKSPACE_UNKNOWN", "pin revocation task failed")
                        })? {
                        Ok(_) => break,
                        Err(error)
                            if error.code == SnapshotErrorCode::SnapshotNotReady
                                && tokio::time::Instant::now() < deadline =>
                        {
                            tokio::time::sleep(Duration::from_millis(20)).await;
                        }
                        Err(error) => return Err(error.into()),
                    }
                }
            }
            check_private_paths(&workspace, &runtime)?;
            check_retired_mountpoint(&workspace, &runtime)?;
            if let Some(identity) = runtime.directory_identity {
                if directory_identity(&workspace.directory)? != identity {
                    return Err(WorkspaceError::new(
                        "WORKSPACE_UNKNOWN",
                        "private workspace directory was replaced",
                    ));
                }
                // remove_dir_all never follows upper symlinks. The mount has
                // retired and the scan has accounted for every upper entry.
                remove_if_present(&workspace.upper, true)?;
                runtime.upper_removed = true;
                remove_if_present(&workspace.mountpoint, false)?;
                runtime.mountpoint_removed = true;
            } else {
                // Preparation can bind a store before creating private paths.
                // The binding checks prove all three paths remain absent;
                // such an owner still needs explicit cache-use retirement.
                if runtime.mount.is_some() {
                    return Err(WorkspaceError::new(
                        "WORKSPACE_UNKNOWN",
                        "native owner has no private directory binding",
                    ));
                }
                runtime.upper_removed = true;
                runtime.mountpoint_removed = true;
            }
            check_private_paths(&workspace, &runtime)?;
            check_retired_mountpoint(&workspace, &runtime)?;
            // Neither release nor shutdown retires CACHE_USE. Native IO is
            // joined above, and the upper is removed or proved never created.
            if let Some(store) = &runtime.store {
                let store = store.clone();
                trace_blocking("cache_use_retire", move || store.retire_cache_use())
                    .await
                    .map_err(|_| {
                        WorkspaceError::new("WORKSPACE_UNKNOWN", "cache use retirement task failed")
                    })??;
            }
            if runtime.directory_identity.is_some() {
                fs::remove_dir(&workspace.directory)?;
            }
            service.entries.lock().unwrap().remove(&workspace.id);
            Ok(())
        })
        .await
    }

    /// Shutdown retires mounts and hydration but preserves dirty uppers and
    /// durable pins. It neither discards edits nor silently revokes completion.
    pub async fn shutdown_cleanup(&self) -> Result<(), WorkspaceError> {
        self.shutting_down.store(true, Ordering::Release);
        // Existing detached control operations retain their permits. Join that
        // ownership before taking the entry snapshot, including a canceled
        // create whose native handle has not yet been recorded.
        let _drain = self
            .operations
            .clone()
            .acquire_many_owned(self.config.max_operations as u32)
            .await
            .map_err(|_| {
                WorkspaceError::new("WORKSPACE_UNKNOWN", "control operation drain failed")
            })?;
        let entries: Vec<_> = self.entries.lock().unwrap().values().cloned().collect();
        use futures::StreamExt;
        let mut pending = futures::stream::FuturesUnordered::new();
        for workspace in entries {
            pending.push(async move {
                let mut runtime = workspace.runtime.lock().await;
                reconcile_hydrate(&mut runtime, true).await;
                check_private_paths(&workspace, &runtime)?;
                if let Some(mount) = &mut runtime.mount {
                    match mount.unmount().await {
                        Ok(()) => runtime.mount_state = MountState::Unmounted,
                        Err(error) => {
                            runtime.last_error = Some(error.to_string());
                            return Err(WorkspaceError::from(error));
                        }
                    }
                }
                Ok(())
            });
        }
        let mut failure = None;
        while let Some(result) = pending.next().await {
            if let Err(error) = result {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }

    fn dirty_removed_upper(&self, workspace: &Workspace) -> Result<DirtyState, WorkspaceError> {
        match fs::symlink_metadata(&workspace.upper) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(DirtyState::Clean),
            _ => Err(WorkspaceError::new(
                "WORKSPACE_UNKNOWN",
                "removed private upper reappeared",
            )),
        }
    }
}

fn spawn_hydrate(workspace: &Workspace, runtime: &mut Runtime, permit: OwnedSemaphorePermit) {
    let reader = runtime.reader.as_ref().unwrap().clone();
    let store = runtime.store.as_ref().unwrap().clone();
    let started_at = runtime.started_at;
    let phase_timings = Arc::clone(&runtime.phase_timings);
    runtime.hydration_state = HydrationState::Running;
    let span = tracing::debug_span!(
        target: "scorpiofs::workspace::performance",
        "workspace_operation",
        workspace_id = %workspace.id,
        generation = %workspace.generation,
        snapshot_id = %reader.snapshot_id(),
        operation = "hydrate"
    );
    runtime.hydrate = Some(tokio::spawn(
        async move {
            let _permit = permit;
            super::hydrate::hydrate_workspace_with_timings(
                &store,
                &reader,
                started_at,
                phase_timings,
            )
            .await
        }
        .instrument(span),
    ));
}

async fn reconcile_hydrate(runtime: &mut Runtime, cancel: bool) {
    let Some(task) = &mut runtime.hydrate else {
        return;
    };
    if cancel {
        task.abort();
    }
    if !cancel && !task.is_finished() {
        return;
    }
    runtime.hydration_state = match task.await {
        Ok(Ok(report))
            if report.complete && report.completion_kind == CompletionKind::FullSnapshot =>
        {
            let elapsed_ms = runtime
                .started_at
                .elapsed()
                .as_millis()
                .min(u64::MAX as u128) as u64;
            runtime
                .phase_timings
                .lock()
                .unwrap()
                .record_durable_complete(elapsed_ms);
            HydrationState::Complete
        }
        Ok(Ok(_)) => {
            runtime.phase_timings.lock().unwrap().mark_verify_failed();
            HydrationState::Idle
        }
        Ok(Err(error)) => {
            runtime.phase_timings.lock().unwrap().mark_verify_failed();
            let stage =
                crate::snapshot::durable::hydration_error_label(&error).unwrap_or("hydration_task");
            // Keep the stable snapshot code for automation while exposing only
            // the bounded phase label. The underlying message may contain a
            // path, digest, or remote response and must not cross the status
            // boundary.
            runtime.last_error = Some(format!("{:?}: {stage}", error.code));
            HydrationState::Failed
        }
        Err(error) if error.is_cancelled() => {
            runtime.phase_timings.lock().unwrap().mark_verify_failed();
            HydrationState::Cancelled
        }
        Err(_error) => {
            runtime.phase_timings.lock().unwrap().mark_verify_failed();
            runtime.last_error = Some("Internal: hydration_task".to_owned());
            HydrationState::Failed
        }
    };
    tracing::debug!(
        target: "scorpiofs::workspace::performance",
        phase_timings = ?*runtime.phase_timings.lock().unwrap(),
        "workspace hydration reconciled"
    );
    runtime.hydrate = None;
}

fn refuse_dirty(state: DirtyState, policy: DestroyWorkspace) -> Result<(), WorkspaceError> {
    match state {
        DirtyState::Clean => Ok(()),
        DirtyState::Dirty if policy.discard_dirty => Ok(()),
        DirtyState::Dirty => Err(WorkspaceError::new(
            "WORKSPACE_DIRTY",
            "explicit discard_dirty is required",
        )),
        DirtyState::Unknown => Err(WorkspaceError::new(
            "WORKSPACE_UNKNOWN",
            "upper or native ownership could not be proved",
        )),
    }
}

fn prepare_root(path: &Path) -> Result<PathBuf, WorkspaceError> {
    fs::create_dir_all(path)?;
    directory_identity(path)?;
    Ok(fs::canonicalize(path)?)
}

fn initialize_workspace_directory(path: &Path, mode: libc::mode_t) -> Result<(), WorkspaceError> {
    use std::os::{fd::AsRawFd, unix::fs::OpenOptionsExt};

    // The directory is already privately created and its parent's identity
    // recorded, so even an initialization failure can be cleaned up on retry.
    let directory = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)?;
    let owner = crate::util::mount_owner::mount_owner();
    let meta = directory.metadata()?;
    use std::os::unix::fs::MetadataExt;
    if (meta.uid(), meta.gid()) != (owner.uid, owner.gid)
        && unsafe { libc::fchown(directory.as_raw_fd(), owner.uid, owner.gid) } != 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    if unsafe { libc::fchmod(directory.as_raw_fd(), mode) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(())
}

fn check_private_paths(workspace: &Workspace, runtime: &Runtime) -> Result<(), WorkspaceError> {
    check_directory_binding(&workspace.directory, runtime.directory_identity, false)?;
    check_directory_binding(
        &workspace.upper,
        runtime.upper_identity,
        runtime.upper_removed,
    )
}

fn check_retired_mountpoint(
    workspace: &Workspace,
    runtime: &Runtime,
) -> Result<(), WorkspaceError> {
    // The mounted filesystem has its own root identity. Only compare the
    // original plain directory after all native capabilities have retired.
    check_directory_binding(
        &workspace.mountpoint,
        runtime.mountpoint_identity,
        runtime.mountpoint_removed,
    )
}

fn check_directory_binding(
    path: &Path,
    expected: Option<(u64, u64)>,
    removed: bool,
) -> Result<(), WorkspaceError> {
    match fs::symlink_metadata(path) {
        Err(error)
            if error.kind() == std::io::ErrorKind::NotFound && (removed || expected.is_none()) =>
        {
            Ok(())
        }
        Ok(meta)
            if !removed
                && expected.is_some()
                && meta.is_dir()
                && !meta.file_type().is_symlink() =>
        {
            use std::os::unix::fs::MetadataExt;
            if Some((meta.dev(), meta.ino())) == expected {
                return Ok(());
            }
            Err(WorkspaceError::new(
                "WORKSPACE_UNKNOWN",
                "private directory was replaced",
            ))
        }
        _ => Err(WorkspaceError::new(
            "WORKSPACE_UNKNOWN",
            "private directory ownership could not be proved",
        )),
    }
}

fn directory_identity(path: &Path) -> Result<(u64, u64), WorkspaceError> {
    use std::os::unix::fs::MetadataExt;
    let meta = fs::symlink_metadata(path)?;
    if !meta.is_dir() || meta.file_type().is_symlink() {
        return Err(WorkspaceError::new(
            "WORKSPACE_UNKNOWN",
            "workspace directory is not a real directory",
        ));
    }
    Ok((meta.dev(), meta.ino()))
}

fn remove_if_present(path: &Path, recursive: bool) -> Result<(), WorkspaceError> {
    let result = if recursive {
        fs::remove_dir_all(path)
    } else {
        fs::remove_dir(path)
    };
    match result {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.into()),
    }
}

#[cfg(test)]
mod binding_tests {
    use super::*;

    #[tokio::test]
    async fn same_scope_bindings_queue_but_unrelated_scopes_and_cancelled_waiters_do_not_block() {
        let bindings = ScopeBindings::default();
        let a = Path::new("scope-a");
        let b = Path::new("scope-b");
        let owner = bindings.acquire(a).await;
        {
            let mut aborted = std::pin::pin!(bindings.acquire(a));
            assert!(futures::poll!(&mut aborted).is_pending());
        }
        let mut next = std::pin::pin!(bindings.acquire(a));
        assert!(futures::poll!(&mut next).is_pending());
        assert!(futures::poll!(std::pin::pin!(bindings.acquire(b))).is_ready());
        drop(owner);
        assert!(futures::poll!(&mut next).is_ready());
        let _next_scope = bindings.acquire(b).await;
        assert_eq!(bindings.0.lock().unwrap().len(), 1);
    }
}
