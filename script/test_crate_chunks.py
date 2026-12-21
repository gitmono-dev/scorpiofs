"""Cold Rust libraries may share immutable data, never writable paths or keys."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import build_action as action
import crate_chunks as chunks
import crate_session as session


@unittest.skipUnless(Path("/dev/shm").is_dir(), "requires Linux tmpfs")
class ChunkTests(unittest.TestCase):
    name = "library.rlib"

    def setUp(self):
        self.cache = self.temp()
        self.hot = self.temp("/dev/shm")
        self.library = random.Random(35).randbytes(6 * chunks.BLOCK + 77)
        self.store = self.new_store()
        self.group = chunks.family(self.store.context, self.name)
        limit = patch.object(chunks, "MIN_FILE", 1)
        limit.start()
        self.addCleanup(limit.stop)

    def temp(self, parent=None):
        t = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def new_store(self, scope="team", platform="pin"):
        return session.CrateStore(self.cache, scope, platform, tmpfs=self.hot)

    def prepare(self, version, payload, store=None, name=None):
        source = self.temp() / "output"
        source.write_bytes(payload)
        current = store or self.store
        path, receipt = current.require(version, name or self.name, lambda: source)
        self.assertEqual(receipt["status"], "executed")
        return path, receipt, current.root / "crates" / receipt["key"]

    def save(self, version, payload, store=None, name=None):
        path, dep, slot = self.prepare(version, payload, store, name)
        (store or self.store).persist(path, dep)
        return slot / chunks.FORMAT

    def cold(self, version):
        store = session.CrateStore(self.cache, "team", "pin")
        path, dep = store.require(version, self.name, lambda: self.fail("rebuilt"))
        self.assertEqual(dep["status"], "restored")
        self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        return path.read_bytes()

    def test_shift_and_recovery_after_history_rotation(self):
        first = self.save(0, self.library)
        versions = []
        for i in range(1, chunks.HISTORY + 3):
            data = self.library[:583] + bytes([i]) * (257 * i) + self.library[583:]
            current = self.save(i, data)
            self.assertLess((current / "data").stat().st_size, 2 * chunks.BLOCK)
            versions.append(current)
        body, _ = json.loads((current / "index").read_bytes())
        self.assertIn(first.parent.name, {row[2] for row in body[-1]})
        for directory in [first, *versions[:-1]]:
            (directory / "index").unlink()
        self.assertEqual(self.cold(i), data)

    def test_simultaneous_distinct_keys_one_copy(self):
        def task(i):
            return self.save(i, self.library, self.new_store())

        with ThreadPoolExecutor(6) as pool:
            dirs = list(pool.map(task, range(6)))
        self.assertEqual(len(set(dirs)), 6)
        self.assertEqual(sum((d / "data").stat().st_size == 64 for d in dirs), 5)
        for i in range(6):
            self.assertEqual(self.cold(i), self.library)

    def test_scope_platform_and_soname_separate_content(self):
        for i, (st, name) in enumerate([(self.store, self.name), (self.new_store("fork"), self.name),
                                        (self.new_store(platform="v2"), self.name),
                                        (self.store, "other.rlib")]):
            folder = self.save(i, self.library, st, name)
            rows = json.loads((folder / "index").read_bytes())[0][-1]
            self.assertEqual({r[2] for r in rows}, {folder.parent.name})

    def test_fsync_failure_and_retry(self):
        path, dep, slot = self.prepare(1, self.library)
        with patch.object(chunks, "_finish", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.store.persist(path, dep)
        self.assertFalse((slot / chunks.FORMAT).exists())
        self.assertEqual(path.read_bytes(), self.library)
        self.store.persist(path, dep)
        self.assertEqual(self.cold(1), self.library)

    def test_corrupt_referenced_pack_cannot_publish(self):
        pack = self.save(0, self.library) / "data"
        other = self.save(1, self.library)
        pack.chmod(0o600)
        with pack.open("r+b") as out:
            out.seek(64)
            out.write(b"bad")
        pack.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "corrupt compressed"):
            self.cold(1)
        self.assertFalse((other.parent / "ready").exists())

    def test_receipt_domain_and_reference_validation(self):
        d = self.save(0, self.library)
        for group, sha in [(self.group, "0" * 64), ("1" * 64, None)]:
            with self.assertRaises(ValueError):
                session.unpack(d.parent, self.name, self.cache / "bad", sha, group=group)
            self.assertFalse((self.cache / "bad").exists())
        index = d / "index"
        body, _ = json.loads(index.read_bytes())
        body[-1][0][2] = "../unsafe"
        index.chmod(0o600)
        index.write_bytes(action.encode([body, action.key(body)]))
        index.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "invalid chunk reference"):
            self.cold(0)
        self.assertFalse((d.parent / "ready").exists())

    def test_legacy_pack_is_not_replaced(self):
        path, dep, slot = self.prepare(0, self.library)
        session.checkpoint(slot, path, dep["sha256"])
        self.store.persist(path, dep)
        self.assertFalse((slot / chunks.FORMAT).exists())
        self.assertTrue((slot / "packed").is_file())
        self.assertEqual(self.cold(0), self.library)

    def test_first_publication_without_history_and_intra_file_reuse(self):
        data = self.library[:chunks.BLOCK] * 6
        d = self.save(0, data)
        self.assertLess((d / "data").stat().st_size, 2 * chunks.BLOCK)
        self.assertEqual(self.cold(0), data)

    def test_lost_recent_does_not_prevent_recovery_or_republication(self):
        self.save(1, self.library)
        recent, = self.cache.glob("*/chunk-pools/*/recent")
        recent.unlink()
        self.assertEqual(self.cold(1), self.library)
        second = self.save(2, self.library)
        self.assertGreater((second / "data").stat().st_size, 64)
        self.assertEqual(self.cold(2), self.library)

    def test_wrong_digest_during_save_or_after_reassembly(self):
        path, dep, slot = self.prepare(1, self.library)
        wrong = "d" * 64
        with self.assertRaisesRegex(ValueError, "changed during chunking"):
            self.store.persist(path, dict(dep, sha256=wrong))
        self.assertFalse((slot / chunks.FORMAT).exists())
        self.store.persist(path, dep)
        index = slot / chunks.FORMAT / "index"
        body, _ = json.loads(index.read_bytes())
        body[4] = action.record(slot.name, wrong, 0o400)
        index.chmod(0o600)
        index.write_bytes(action.encode([body, action.key(body)]))
        index.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "failed verification"):
            self.cold(1)
        self.assertFalse((slot / "ready").exists())

    def test_cross_platform_reference_rejected_even_for_identical_bytes(self):
        other = self.save(0, self.library, self.new_store(platform="other"))
        mine = self.save(1, self.library)
        index = mine / "index"
        body, _ = json.loads(index.read_bytes())
        body[-1] = json.loads((other / "index").read_bytes())[0][-1]
        index.chmod(0o600)
        index.write_bytes(action.encode([body, action.key(body)]))
        index.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "wrong chunk pack domain"):
            self.cold(1)
        self.assertFalse((mine.parent / "ready").exists())
