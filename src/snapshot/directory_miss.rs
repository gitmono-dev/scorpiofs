//! Coordinate only in-flight lazy directory misses. A hint can carry immutable
//! page bytes to overlapping lookups, never a decoded directory or a lease. Each
//! workspace rehashes its own pages and proves its path from its fixed root.

use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, OnceLock},
    time::Duration,
};

use tokio::sync::watch;

use super::fuse::AdmittedPages;

// Bound speculative coordination. Saturation or a slow writer simply falls
// back to the independent fetch path. A stalled mount cannot block another.
const MAX_PENDING: usize = 256;
const MAX_WAIT: Duration = Duration::from_secs(1);
// Peer FUSE queues reach the same directory slightly apart. Keep a successful
// handoff briefly discoverable without delaying the requesting thread. Both
// the global flight limit and the original payload credits remain in force.
pub(super) const HANDOFF: Duration = Duration::from_millis(50);

type Key = (PathBuf, [u8; 32]);
type Hints = Option<Arc<AdmittedPages>>;
type Pending = Mutex<HashMap<Key, watch::Sender<Hints>>>;

fn pending() -> &'static Pending {
    static MAP: OnceLock<Pending> = OnceLock::new();
    MAP.get_or_init(Default::default)
}

pub(super) struct DirectoryMiss(Key);

impl DirectoryMiss {
    pub(super) async fn join(scope: &Path, digest: [u8; 32]) -> (Option<Self>, Hints) {
        let key = (scope.to_owned(), digest);
        let mut waiter = {
            let mut active = pending().lock().unwrap();
            if let Some(sender) = active.get(&key) {
                sender.subscribe()
            } else {
                if active.len() == MAX_PENDING {
                    return (None, None);
                }
                active.insert(key.clone(), watch::channel(None).0);
                return (Some(Self(key)), None);
            }
        };
        // Dropping the sole sender closes the channel even if the owner
        // finished between subscribing and polling. Never inherit its errors.
        let hints = match tokio::time::timeout(MAX_WAIT, waiter.wait_for(Option::is_some)).await {
            Ok(Ok(hints)) => hints.clone(),
            _ => None,
        };
        (None, hints)
    }

    pub(super) fn has_waiters(&self) -> bool {
        pending().lock().unwrap()[&self.0].receiver_count() != 0
    }

    pub(super) fn share(self, pages: AdmittedPages) {
        pending().lock().unwrap()[&self.0].send_replace(Some(Arc::new(pages)));
        let expires = tokio::time::Instant::now() + HANDOFF;
        // The guard removes the entry on expiry or runtime cancellation.
        tokio::spawn(async move {
            tokio::time::sleep_until(expires).await;
            drop(self);
        });
    }
}

impl Drop for DirectoryMiss {
    fn drop(&mut self) {
        pending().lock().unwrap().remove(&self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn scope_and_digest_separate_flights_and_drop_wakes_all() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path();
        let leader = DirectoryMiss::join(path, [1; 32]).await.0.unwrap();
        let other = DirectoryMiss::join(&path.join("other"), [1; 32])
            .await
            .0
            .unwrap();
        let different = DirectoryMiss::join(path, [2; 32]).await.0.unwrap();
        let mut first = std::pin::pin!(DirectoryMiss::join(path, [1; 32]));
        let mut second = std::pin::pin!(DirectoryMiss::join(path, [1; 32]));
        assert!(futures::poll!(&mut first).is_pending());
        assert!(futures::poll!(&mut second).is_pending());
        assert!(leader.has_waiters());
        assert!(!other.has_waiters());
        drop(leader);
        assert!(matches!(
            futures::poll!(&mut first),
            std::task::Poll::Ready((None, None))
        ));
        assert!(matches!(
            futures::poll!(&mut second),
            std::task::Poll::Ready((None, None))
        ));
        assert!(DirectoryMiss::join(path, [1; 32]).await.0.is_some());
        drop((other, different));
    }
}
