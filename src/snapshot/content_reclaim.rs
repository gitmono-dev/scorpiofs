//! Pressure relief for *optional* read caches. The hard byte limit and the
//! lifetime of every issued payload stay under ContentBudget's semaphores.
//! Weak references never keep views, source data, or a lease alive.

use std::{
    collections::VecDeque,
    sync::{Arc, Mutex, Weak},
};

use tokio::sync::Semaphore;

pub(super) trait Discardable: Send + Sync {
    /// Drop cache references only. Never block waiting for another reader.
    fn discard_idle(&self);
}

const MAX_TRACKED: usize = 256;

#[derive(Default)]
pub(super) struct Reclaimer {
    entries: Mutex<VecDeque<Weak<dyn Discardable>>>,
}

impl Reclaimer {
    pub(super) fn track<T: Discardable + 'static>(&self, value: &Arc<T>) {
        let handle: Arc<dyn Discardable> = value.clone();
        let mut entries = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        entries.retain(|w| w.strong_count() != 0);
        if entries.len() == MAX_TRACKED {
            entries.pop_front();
        }
        entries.push_back(Arc::downgrade(&handle));
    }

    /// One bounded round-robin sweep. A competing request may consume
    /// released credits, so the caller must still acquire real permits.
    pub(super) fn make_room(&self, quota: &Semaphore, wanted: usize) {
        let n = self.entries.lock().unwrap_or_else(|e| e.into_inner()).len();
        for _ in 0..n {
            if quota.available_permits() >= wanted {
                break;
            }
            let cache = {
                let mut entries = self.entries.lock().unwrap_or_else(|e| e.into_inner());
                let Some(entry) = entries.pop_front() else {
                    break;
                };
                let Some(cache) = entry.upgrade() else {
                    continue;
                };
                entries.push_back(entry);
                cache
            };
            // Never hold the registry across a view lock or the last drop.
            cache.discard_idle();
        }
    }
}

#[cfg(test)]
mod tests {
    use tokio::sync::OwnedSemaphorePermit;

    use super::*;

    #[derive(Default)]
    struct Dummy(Mutex<Option<Arc<OwnedSemaphorePermit>>>);

    impl Discardable for Dummy {
        fn discard_idle(&self) {
            if let Ok(mut idle) = self.0.try_lock() {
                idle.take();
            }
        }
    }

    #[test]
    fn held_replies_and_busy_views_are_not_revoked() {
        let reclaimer = Reclaimer::default();
        let quota = Arc::new(Semaphore::new(3));
        let views: Vec<_> = (0..3)
            .map(|_| {
                let entry = Arc::new(Dummy(Mutex::new(Some(Arc::new(
                    quota.clone().try_acquire_owned().unwrap(),
                )))));
                reclaimer.track(&entry);
                entry
            })
            .collect();
        let held = views[0].0.lock().unwrap().as_ref().unwrap().clone();
        let guard = views[1].0.lock().unwrap();
        assert_eq!(quota.available_permits(), 0);
        reclaimer.make_room(&quota, 2);
        assert_eq!(quota.available_permits(), 1);
        assert!(guard.is_some());
        assert!(views[0].0.lock().unwrap().is_none());
        drop(guard);
        drop(held);
        assert_eq!(quota.available_permits(), 2);
        reclaimer.make_room(&quota, 2);
        assert!(views[1].0.lock().unwrap().is_some());
        drop(views);
        reclaimer.make_room(&quota, 4);
        assert!(reclaimer.entries.lock().unwrap().is_empty());
        assert_eq!(quota.available_permits(), 3);
    }

    #[test]
    fn registry_never_owns_payloads_or_grows_with_dead_mounts() {
        let reclaimer = Reclaimer::default();
        let entries: Vec<_> = (0..MAX_TRACKED + 20)
            .map(|_| Arc::new(Dummy::default()))
            .collect();
        for x in &entries {
            reclaimer.track(x);
            assert_eq!(Arc::strong_count(x), 1);
        }
        assert_eq!(reclaimer.entries.lock().unwrap().len(), MAX_TRACKED);
        drop(entries);
        let one = Arc::new(Dummy::default());
        reclaimer.track(&one);
        assert_eq!(reclaimer.entries.lock().unwrap().len(), 1);
    }
}
