//! A bounded, volatile pack of raw MTP2 page hints for simultaneous
//! best-effort lazy mounts. No inode, decoded directory, proof or lease
//! is exported. The shared object pool already partitions snapshot, domain
//! and scope directory. A successful lookup still needs the full verifier.

use std::{
    mem::size_of,
    sync::{Mutex, OnceLock},
};

use mst2_codec::metapage::{page_id, PAGE_MAX_BYTES};

use crate::snapshot::content::{AccountedBuffer, BudgetClass, ContentBudget};

const MAX_BYTES: usize = 8 * 1024 * 1024;
const WAYS: usize = 4;
const SETS: usize = 8192;

#[derive(Default, Clone, Copy)]
struct Slot {
    digest: [u8; 32],
    start: u64,
    len: u32,
}

struct Pages {
    slots: Vec<Slot>,
    payload: AccountedBuffer,
    cursor: u64,
}

impl Pages {
    fn new(budget: &ContentBudget, bytes: usize) -> Option<Self> {
        let count = WAYS * SETS;
        // The vector's actual allocation is charged to the same reservation
        // as its payload. Drop it before returning that reservation.
        let mut payload = AccountedBuffer::new(
            budget,
            BudgetClass::Output,
            bytes,
            count * size_of::<Slot>() + size_of::<Self>(),
        )
        .ok()?;
        let mut slots = Vec::new();
        slots.try_reserve_exact(count).ok()?;
        if slots.capacity() != count || bytes == 0 {
            return None;
        }
        slots.resize(count, Slot::default());
        payload.initialize();
        Some(Self {
            slots,
            payload,
            cursor: 0,
        })
    }

    fn first(digest: &[u8; 32]) -> usize {
        usize::from(u16::from_le_bytes([digest[0], digest[1]])) % SETS * WAYS
    }

    fn find(&self, digest: &[u8; 32]) -> Option<&[u8]> {
        let i = Self::first(digest);
        let capacity = self.payload.len() as u64;
        let floor = self.cursor.saturating_sub(capacity);
        let hit = self.slots[i..i + WAYS]
            .iter()
            .find(|s| s.len != 0 && s.start >= floor && &s.digest == digest)?;
        let start = (hit.start % capacity) as usize;
        self.payload.as_bytes().get(start..start + hit.len as usize)
    }

    fn put(&mut self, digest: [u8; 32], bytes: &[u8]) -> bool {
        if bytes.is_empty()
            || bytes.len() > PAGE_MAX_BYTES
            || bytes.len() > self.payload.len()
            || page_id(bytes) != digest
        {
            return false;
        }
        if let Some(resident) = self.find(&digest) {
            return resident == bytes;
        }
        let capacity = self.payload.len() as u64;
        let left = capacity - self.cursor % capacity;
        // A page never straddles the wrap point. Absolute positions make
        // overwritten slots unusable without retaining per-page owners.
        let skip = if bytes.len() as u64 > left { left } else { 0 };
        let Some(start) = self.cursor.checked_add(skip) else {
            return false;
        };
        let Some(end) = start.checked_add(bytes.len() as u64) else {
            return false;
        };
        if self
            .payload
            .write_at((start % capacity) as usize, bytes)
            .is_err()
        {
            return false;
        }
        let i = Self::first(&digest);
        let target = self.slots[i..i + WAYS]
            .iter_mut()
            .min_by_key(|s| (s.len != 0, s.start))
            .expect("nonempty set");
        *target = Slot {
            digest,
            start,
            len: bytes.len() as u32,
        };
        self.cursor = end;
        true
    }
}

#[derive(Default)]
pub(super) struct PageHints(OnceLock<Option<Mutex<Pages>>>);

impl PageHints {
    pub(super) fn remember(&self, budget: &ContentBudget, digest: [u8; 32], bytes: &[u8]) -> bool {
        let Some(pack) = self
            .0
            .get_or_init(|| Pages::new(budget, MAX_BYTES).map(Mutex::new))
        else {
            return false;
        };
        pack.lock().is_ok_and(|mut pages| pages.put(digest, bytes))
    }

    pub(super) fn get(&self, digest: &[u8; 32]) -> Option<Vec<u8>> {
        let bytes = self.0.get()?.as_ref()?.lock().ok()?.find(digest)?.to_vec();
        (page_id(&bytes) == *digest).then_some(bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::snapshot::ContentBudgetLimits;

    #[test]
    fn ring_wrap_invalidates_whole_pages_and_preserves_charges() {
        let budget = ContentBudget::new(ContentBudgetLimits::default());
        let mut pages = Pages::new(&budget, 15).unwrap();
        let charged = budget.usage().output_bytes;
        let (a, b, c) = (
            b"abcdef".as_slice(),
            b"1234567".as_slice(),
            b"XYZ".as_slice(),
        );
        assert!(!pages.put(page_id(a), b));
        assert!(pages.put(page_id(a), a));
        assert!(pages.put(page_id(b), b));
        assert_eq!(pages.find(&page_id(a)), Some(a));
        assert!(pages.put(page_id(c), c));
        assert_eq!(pages.find(&page_id(a)), None);
        assert_eq!(pages.find(&page_id(b)), Some(b));
        assert_eq!(pages.find(&page_id(c)), Some(c));
        for i in 1..=1024u32 {
            let bytes = i.to_le_bytes();
            assert!(pages.put(page_id(&bytes), &bytes));
            assert_eq!(pages.find(&page_id(&bytes)), Some(bytes.as_slice()));
        }
        assert_eq!(budget.usage().output_bytes, charged);
        drop(pages);
        assert_eq!(budget.usage().output_bytes, 0);
    }

    #[test]
    fn hints_fail_closed_on_pressure_or_corruption() {
        let small = ContentBudget::new(ContentBudgetLimits::new(1024, 1024).unwrap());
        let body = b"hint";
        let id = page_id(body);
        let skipped = PageHints::default();
        assert!(!skipped.remember(&small, id, body));
        assert_eq!(small.usage().output_bytes, 0);
        assert_eq!(skipped.get(&id), None);
        let budget = ContentBudget::new(ContentBudgetLimits::default());
        let hints = PageHints::default();
        assert!(hints.remember(&budget, id, body));
        assert_eq!(hints.get(&id).as_deref(), Some(body.as_slice()));
        hints
            .0
            .get()
            .unwrap()
            .as_ref()
            .unwrap()
            .lock()
            .unwrap()
            .payload
            .write_at(0, b"X")
            .unwrap();
        assert!(hints.get(&id).is_none());
        assert!(!hints.remember(&budget, id, body));
        drop(hints);
        assert_eq!(budget.usage().output_bytes, 0);
    }
}
