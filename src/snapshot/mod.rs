//! MST/2 fixed-view snapshot client (spec 03/04).
//!
//! - [`client::Mst2Client`] is the thin HTTP transport.
//! - [`reader::SnapshotReader`] resolves a view, walks verified directory
//!   pages and reads digest-verified file content.
//! - [`durable::DurableStore`] hydrates a view into a local verified CAS with
//!   resume, a completeness marker and a pin.

pub mod auth;
pub mod cache_retention;
pub mod capabilities;
mod cas_content;
mod cas_index;
mod cas_range;
mod cas_worker;
mod chunk_wire;
pub mod client;
pub mod closure;
mod content;
mod content_profile;
mod content_reclaim;
pub mod coordinator;
pub mod delta;
mod descriptor_wire;
mod directory;
mod directory_miss;
pub mod durable;
pub mod error_wire;
mod fixed_directory_index;
pub mod frames;
pub mod fuse;
mod fuse_owned;
mod fuse_store;
pub mod incremental;
pub mod layer;
mod lease_wire;
mod lookup;
mod online_file;
mod owned_range;
mod owned_reader;
mod owned_transport;
mod page_pack;
mod path_state;
mod proven_file;
pub mod reader;
mod resolve_receipt;
mod resolve_wire;
mod secure_fs;
pub(crate) mod stage;
pub mod types;
pub mod upper_diff;
pub mod workspace_pins;

pub use auth::{AuthorizedSnapshotContext, CacheDomain};
pub use cache_retention::{CacheCollectionReport, CacheLimits};
pub use client::Mst2Client;
pub use closure::{SnapshotClosureMeters, SnapshotDirectory, ValidatedSnapshotClosure};
#[cfg(test)]
pub(crate) use content::{ContentBudget, PROCESS_CONSTRUCTION_BYTES};
pub use content::{ContentBudgetLimits, ContentBudgetUsage, VerifiedContent, VerifiedContentBatch};
pub use content_profile::OBJECT_CAP;
pub use coordinator::{FetchCoordinator, FetchCoordinatorCounts, FetchCoordinatorLimits};
pub use durable::{CompletionKind, DurableStore, HydrateReport, LocalCasRangeMeters, ViewMeta};
pub use frames::LeaseReleaseOutcome;
pub use incremental::{ClosureRecord, IncrementalSync, PhaseTimings, ScopeCache, SyncMeters};
pub use owned_range::{OwnedChunkedFile, VerifiedRange};
pub use path_state::{
    MetadataProofLimits, SnapshotDirectoryEntry, SnapshotNodeIdentity, SnapshotNodeKind,
    SnapshotPathState,
};
pub use proven_file::{FileMembershipError, ProvenSnapshotFile};
pub use reader::{SnapshotFile, SnapshotReader};
pub use resolve_receipt::ResolveTraceReceipt;
pub use types::{
    Capabilities, Descriptor, DirEntry, DirectoryResponse, LookupResult, OfflineGrant,
    ResolveDelivery, ResolveRequest, ResolveTarget, SnapshotError, SnapshotErrorCode,
};
pub use workspace_pins::{LocalPinState, ReleaseLocalPinReceipt, WorkspaceBinding};
