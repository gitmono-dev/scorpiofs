//! Coordinate only in-flight lazy directory misses. The notification carries
//! neither a result nor bytes. Each workspace reopens the hint, rehashes it
//! and proves its own path from its fixed root under its own live lease.

use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    time::Duration,
};

use tokio::sync::watch;

// Bound speculative coordination. Saturation or a slow writer simply falls
// back to the independent fetch path. A stalled mount cannot block another.
const MAX_PENDING: usize = 256;
const MAX_WAIT: Duration = Duration::from_secs(1);

type Key = (PathBuf, [u8; 32]);
type Pending = Mutex<HashMap<Key, watch::Sender<()>>>;

fn pending() -> &'static Pending {
    static MAP: OnceLock<Pending> = OnceLock::new();
    MAP.get_or_init(Default::default)
}

pub(super) struct DirectoryMiss(Key);

impl DirectoryMiss {
    pub(super) async fn join(scope: &Path, digest: [u8; 32]) -> Option<Self> {
        let key = (scope.to_owned(), digest);
        let mut waiter = {
            let mut active = pending().lock().unwrap();
            if let Some(sender) = active.get(&key) {
                sender.subscribe()
            } else {
                if active.len() == MAX_PENDING {
                    return None;
                }
                active.insert(key.clone(), watch::channel(()).0);
                return Some(Self(key));
            }
        };
        // Dropping the sole sender closes the channel even if the owner
        // finished between subscribing and polling. Never inherit its errors.
        let _ = tokio::time::timeout(MAX_WAIT, waiter.changed()).await;
        None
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
        let leader = DirectoryMiss::join(path, [1; 32]).await.unwrap();
        let other = DirectoryMiss::join(&path.join("other"), [1; 32])
            .await
            .unwrap();
        let different = DirectoryMiss::join(path, [2; 32]).await.unwrap();
        let mut first = std::pin::pin!(DirectoryMiss::join(path, [1; 32]));
        let mut second = std::pin::pin!(DirectoryMiss::join(path, [1; 32]));
        assert!(futures::poll!(&mut first).is_pending());
        assert!(futures::poll!(&mut second).is_pending());
        drop(leader);
        assert!(matches!(
            futures::poll!(&mut first),
            std::task::Poll::Ready(None)
        ));
        assert!(matches!(
            futures::poll!(&mut second),
            std::task::Poll::Ready(None)
        ));
        assert!(DirectoryMiss::join(path, [1; 32]).await.is_some());
        drop((other, different));
    }
}
