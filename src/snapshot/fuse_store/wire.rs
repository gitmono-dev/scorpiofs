//! Keep in-flight FUSE OBJECT responses from exhausting the construction
//! budget needed by other reads, including the next local CAS probe.
use std::{
    sync::{Arc, OnceLock},
    time::{Duration, Instant},
};

use tokio::sync::{Semaphore, SemaphorePermit};

use crate::snapshot::{
    content::PROCESS_CONSTRUCTION_BYTES, ProvenSnapshotFile, SnapshotError, SnapshotErrorCode,
    SnapshotReader, VerifiedContent, OBJECT_CAP,
};

const LOCAL_WAITERS: usize = 1024;
const PROCESS_WAITERS: usize = 2048;
const MAX_WAIT: Duration = Duration::from_secs(2);
const KIB: usize = 1024;

pub(crate) struct WireGate {
    waiters: Semaphore,
    credits: Semaphore,
    limit: u32,
}

fn rejected(reason: &'static str) -> SnapshotError {
    tracing::debug!(target: "scorpiofs::workspace::performance", reason, "small FUSE wire admission rejected");
    SnapshotError::new(
        SnapshotErrorCode::LimitExceeded,
        "small FUSE wire admission limit reached",
    )
}

impl WireGate {
    #[cfg(test)]
    pub(in crate::snapshot) fn hold_all_for_test(&self) -> SemaphorePermit<'_> {
        self.credits.try_acquire_many(self.limit).unwrap()
    }

    pub(crate) fn local(bytes: usize) -> Self {
        Self::new(bytes, LOCAL_WAITERS)
    }

    fn new(bytes: usize, waiters: usize) -> Self {
        // Schedule up to half of this scope's construction budget. This
        // does not issue byte permits. The transport still pays every
        // allocation independently, including late HTTP/retry owners.
        let limit = (bytes / KIB / 2).max(1);
        Self {
            waiters: Semaphore::new(waiters),
            credits: Semaphore::new(limit),
            limit: limit as u32,
        }
    }

    async fn admit<'a>(
        &'a self,
        process: &'a Self,
        size: u64,
        max_wait: Duration,
    ) -> Result<(SemaphorePermit<'a>, SemaphorePermit<'a>), SnapshotError> {
        if size > OBJECT_CAP {
            return Err(rejected("size"));
        }
        // Estimate a wire frame, decompression and decoded payload, plus
        // fixed overhead for request, headers, tables and small controls.
        // Small custom policies can always attempt one normal paid read.
        let weight = 128 + (4 * size as u32).div_ceil(KIB as u32);
        let local_cost = weight.min(self.limit);
        let process_cost = weight.min(process.limit);
        if let Ok(local) = self.credits.try_acquire_many(local_cost) {
            if let Ok(global) = process.credits.try_acquire_many(process_cost) {
                return Ok((local, global));
            }
        }
        let _local = self
            .waiters
            .try_acquire()
            .map_err(|_| rejected("local_waiters"))?;
        let _global = process
            .waiters
            .try_acquire()
            .map_err(|_| rejected("process_waiters"))?;
        let started = Instant::now();
        // Always wait locally first. Cancellation/timeout drops a partial
        // pair and both tickets, without starting a request or spawning work.
        let pair = tokio::time::timeout(max_wait, async {
            let local = self
                .credits
                .acquire_many(local_cost)
                .await
                .map_err(|_| rejected("closed"))?;
            let global = process
                .credits
                .acquire_many(process_cost)
                .await
                .map_err(|_| rejected("closed"))?;
            Ok::<_, SnapshotError>((local, global))
        })
        .await
        .map_err(|_| rejected("timeout"))??;
        tracing::debug!(target: "scorpiofs::workspace::performance",
            wire_wait_us = started.elapsed().as_micros() as u64,
            "small FUSE wire admission waited");
        Ok(pair)
    }
}

// This gate applies only to FUSE small-body wire requests. Verified CAS
// hits do not queue behind the network. The reader
// still checks its own token and current lease after any wait.
pub(crate) async fn fetch_wire(
    reader: &SnapshotReader,
    proven: &ProvenSnapshotFile,
    frames: bool,
) -> Result<Arc<VerifiedContent>, SnapshotError> {
    static PROCESS: OnceLock<WireGate> = OnceLock::new();
    let process =
        PROCESS.get_or_init(|| WireGate::new(PROCESS_CONSTRUCTION_BYTES, PROCESS_WAITERS));
    let _permit = reader
        .content_scope
        .wire_gate()
        .admit(process, proven.file().size, MAX_WAIT)
        .await?;
    reader.read_proven_content(proven, frames).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn wire_gate_weights_and_waiters_are_bounded_across_readers() {
        let local = WireGate::new(512 * KIB, 1);
        let peer = WireGate::new(512 * KIB, 1);
        let process = WireGate::new(512 * KIB, 1);
        let tiny = local.admit(&process, 0, MAX_WAIT).await.unwrap();
        assert_eq!(local.credits.available_permits(), 128);
        let small = local.admit(&process, 0, MAX_WAIT).await.unwrap();
        assert_eq!(process.credits.available_permits(), 0);
        let mut pending = Box::pin(peer.admit(&process, OBJECT_CAP, MAX_WAIT));
        assert!(futures::poll!(pending.as_mut()).is_pending());
        assert_eq!(peer.credits.available_permits(), 0);
        // Local waiting ticket is already held, as is the only process
        // ticket. Neither failure can forget a partially acquired permit.
        for gate in [&peer, &local] {
            assert_eq!(
                gate.admit(&process, 1, MAX_WAIT).await.unwrap_err().code,
                SnapshotErrorCode::LimitExceeded
            );
        }
        drop(pending);
        assert_eq!(peer.credits.available_permits(), 256);
        assert_eq!(local.waiters.available_permits(), 1);
        assert_eq!(process.waiters.available_permits(), 1);
        drop((tiny, small));
        let large = peer.admit(&process, OBJECT_CAP, MAX_WAIT).await.unwrap();
        assert_eq!(process.credits.available_permits(), 0);
        drop(large);
        assert_eq!(process.credits.available_permits(), 256);
    }

    #[tokio::test]
    async fn wire_gate_timeout_and_oversize_release_all_partial_permits() {
        let local = WireGate::new(512 * KIB, 1);
        let process = WireGate::new(512 * KIB, 1);
        let block = process.credits.try_acquire_many(256).unwrap();
        for size in [1, OBJECT_CAP + 1, u64::MAX] {
            assert_eq!(
                local
                    .admit(&process, size, Duration::from_millis(1))
                    .await
                    .unwrap_err()
                    .code,
                SnapshotErrorCode::LimitExceeded
            );
            assert_eq!(local.credits.available_permits(), 256);
            assert_eq!(local.waiters.available_permits(), 1);
            assert_eq!(process.waiters.available_permits(), 1);
        }
        drop(block);
        assert_eq!(process.credits.available_permits(), 256);
    }
}
