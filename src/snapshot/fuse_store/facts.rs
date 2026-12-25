//! Intern immutable file descriptions only after each lazy view has derived
//! its own file from its own authenticated directory. No Arc to a proof,
//! lease or inode is ever placed in this table.

use std::{
    collections::hash_map::RandomState,
    hash::BuildHasher,
    mem::size_of,
    sync::{Arc, Mutex, OnceLock, Weak},
};

use crate::snapshot::{
    content::{BudgetClass, ContentBudget, Reservation},
    SnapshotFile,
};

const WAYS: usize = 4;
const SETS: usize = 32768;
type Set = Mutex<[Weak<SnapshotFile>; WAYS]>;

struct Slots {
    index: Vec<Set>,
    hash: RandomState,
    _table: Reservation,
}

impl Slots {
    fn new(budget: &ContentBudget) -> Option<Self> {
        // A Weak cannot retain the text or any live value, but the Arc's
        // allocation can remain until the Weak is replaced. Budget even the
        // worst case of one distinct retired allocation per slot.
        let retired = size_of::<SnapshotFile>() + 2 * size_of::<usize>();
        let table = budget
            .reserve(
                BudgetClass::Output,
                SETS * (size_of::<Set>() + WAYS * retired) + size_of::<Self>(),
            )
            .ok()?;
        let mut index = Vec::new();
        index.try_reserve_exact(SETS).ok()?;
        if index.capacity() != SETS {
            return None;
        }
        index.resize_with(SETS, || Mutex::new(std::array::from_fn(|_| Weak::new())));
        Some(Self {
            index,
            hash: RandomState::new(),
            _table: table,
        })
    }

    fn peer(&self, file: &Arc<SnapshotFile>) -> Option<Arc<SnapshotFile>> {
        let i = self.hash.hash_one(&file.rel_path) as usize % SETS;
        let mut group = self.index[i].lock().ok()?;
        let mut vacant = None;
        for (slot, entry) in group.iter().enumerate() {
            match entry.upgrade() {
                Some(existing) if &existing == file => return Some(existing),
                Some(_) => (),
                None => vacant = Some(slot),
            }
        }
        if let Some(i) = vacant {
            group[i] = Arc::downgrade(file);
        }
        None
    }
}

#[derive(Default)]
pub(super) struct Facts(OnceLock<Option<Slots>>);
impl Facts {
    pub(super) fn peer(
        &self,
        budget: &ContentBudget,
        file: &Arc<SnapshotFile>,
    ) -> Option<Arc<SnapshotFile>> {
        self.0
            .get_or_init(|| Slots::new(budget))
            .as_ref()?
            .peer(file)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::snapshot::ContentBudgetLimits;

    #[test]
    fn live_facts_require_all_fields_and_never_retain_their_owner() {
        let facts = Facts::default();
        let budget = ContentBudget::new(ContentBudgetLimits::default());
        let one = Arc::new(SnapshotFile {
            rel_path: "src/lib.rs".into(),
            fs_kind: "regular".into(),
            size: 42,
            content_digest: format!("sha256:{}", "00".repeat(32)),
        });
        assert!(facts.peer(&budget, &one).is_none());
        let charge = budget.usage().output_bytes;
        assert!(charge > 0 && charge < 16 * 1024 * 1024);
        let other = Arc::new(one.as_ref().clone());
        assert!(Arc::ptr_eq(&facts.peer(&budget, &other).unwrap(), &one));
        for field in 0..4 {
            let mut updated = other.as_ref().clone();
            match field {
                0 => updated.fs_kind = "executable".into(),
                1 => updated.size += 1,
                2 => updated.rel_path.push('s'),
                _ => updated.content_digest = format!("sha256:{}", "01".repeat(32)),
            }
            assert!(facts.peer(&budget, &Arc::new(updated)).is_none());
        }
        assert_eq!(budget.usage().output_bytes, charge);
        assert_eq!(Arc::strong_count(&one), 1);
        drop(one);
        assert!(facts.peer(&budget, &other).is_none());
        drop(facts);
        assert_eq!(budget.usage().output_bytes, 0);
        let small = ContentBudget::new(ContentBudgetLimits::new(1024, 1024).unwrap());
        assert!(Facts::default().peer(&small, &other).is_none());
        assert_eq!(small.usage().output_bytes, 0);
    }
}
