"""Managed hot-crate reader, writer and recovery contracts on Linux."""
from concurrent.futures import Future
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import crate_chunks as chunks
from crate_session import CrateStore
from rustc_batch import Checkpoints


@unittest.skipUnless(Path("/dev/shm").is_dir(), "requires Linux tmpfs")
class LeaseTests(unittest.TestCase):
    name = "libshared.rlib"

    def setUp(self):
        dirs = ExitStack()
        self.addCleanup(dirs.close)
        self.cache = Path(dirs.enter_context(tempfile.TemporaryDirectory()))
        self.hot = Path(dirs.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm")))
        self.source = self.cache / "compiled"
        self.source.write_bytes(b"hello" * 8192)

    def store(self, keep=0, scope="team"):
        return CrateStore(self.cache, scope, "host", tmpfs=self.hot, hot_keep=keep)

    def save(self, store, rev=1):
        path, dep = store.require(rev, self.name, lambda: self.source)
        store.persist(path, dep)
        return path, dep

    def test_retire_after_last_borrow_and_restore_in_same_store(self):
        first, second = self.store(), self.store()
        with first.batch():
            path, dep = self.save(first)
            with second.batch():
                other, info = second.require(1, self.name, self.fail)
                self.assertEqual(other, path)
                self.assertEqual(info["status"], "hit")
                self.assertEqual(info["key"], dep["key"])
            self.assertEqual(path.read_bytes(), self.source.read_bytes())
            self.assertEqual(second.pool.trim(), 0)
        self.assertFalse(path.exists())
        with first.batch():
            restored, info = first.require(1, self.name, self.fail)
            self.assertEqual(info["status"], "restored")
            self.assertEqual(restored.read_bytes(), self.source.read_bytes())
            first.persist(restored, info)
        self.assertFalse(restored.exists())

    def test_lease_lives_through_child_and_expires_on_process_exit(self):
        store = self.store()
        with store.batch():
            path, dep = self.save(store)
            reader = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 "import sys; sys.stdin.read(); print(open(sys.argv[1], 'rb').read(5))", str(path)],
                pass_fds=store.reader_fds(dep["key"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertTrue(path.exists())
            self.assertEqual(store.pool.trim(), 0)
        finally:
            stdout, _ = reader.communicate(timeout=10)
        self.assertEqual(stdout, b"b'hello'\n")
        self.assertEqual(store.pool.trim(), self.source.stat().st_size)
        self.assertFalse(path.exists())

    def test_retention_is_local_and_preserves_legacy_and_unrelated_data(self):
        old = self.store(None)
        original, _ = self.save(old, 0)
        other = self.store(5, "other")
        with other.batch():
            private, _ = self.save(other)
        store = self.store(1)
        with store.batch():
            a, _ = self.save(store, 1)
            b, _ = self.save(store, 2)
            os.utime(a.parent.parent, (1, 1))
            unrelated = store.live / "unrelated"
            unrelated.write_text("preserve")
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())
        self.assertTrue(original.exists())
        self.assertTrue(private.exists())
        self.assertEqual(unrelated.read_text(), "preserve")
        self.assertEqual(self.store().pool.trim(), self.source.stat().st_size)
        self.assertTrue(original.exists())

    def test_failed_checkpoint_never_authorizes_retirement(self):
        store = self.store()
        with store.batch():
            path, dep = store.require(1, self.name, lambda: self.source)
            with patch("crate_session.checkpoint", side_effect=OSError("full")):
                with self.assertRaisesRegex(OSError, "full"):
                    store.persist(path, dep)
        self.assertTrue(path.exists())
        with store.batch():
            self.assertEqual(store.require(1, self.name, self.fail)[1]["status"], "hit")
            store.persist(path, dep)
        self.assertFalse(path.exists())

    def test_changed_checkpoint_or_unexpected_file_prevents_retirement(self):
        store = self.store()
        with store.batch():
            a, dep = self.save(store)
            b, _ = self.save(store, 2)
            (b.parent / "stranger").symlink_to(self.source)
            packed = store.root / "crates" / dep["key"] / "packed"
            packed.rename(packed.with_name("quarantined"))
            packed.symlink_to(self.source)
        self.assertTrue(a.exists())
        self.assertTrue(b.exists())
        self.assertTrue(self.source.exists())

    def test_referenced_chunk_pack_is_required(self):
        store = self.store(2)
        with patch.object(chunks, "MIN_FILE", 1), store.batch():
            a, dep = self.save(store, 1)
            b, _ = self.save(store, 2)
        data = store.root / "crates" / dep["key"] / chunks.FORMAT / "data"
        data.rename(data.with_name("quarantined"))
        self.assertEqual(self.store().pool.trim(), 0)
        self.assertTrue(a.exists())
        self.assertTrue(b.exists())

    def test_trim_between_edits_waits_for_queued_writes_and_preserves_current(self):
        store = self.store()
        worker = Mock()
        old, current = Future(), Future()
        worker.submit.side_effect = [old, current]
        with store.batch():
            queue = Checkpoints(store, worker)
            # Both copies are eligible from another participant's perspective.
            a, first = self.save(store)
            b, second = self.save(store, 2)
            queue.schedule(a, first)
            queue.schedule(a, first)
            queue.schedule(b, second)
            self.assertEqual(worker.submit.call_count, 2)
            current.set_result(None)
            queue.after_edit(second["key"])
            self.assertEqual(self.store().pool.trim(), 0)
            self.assertTrue(a.exists())
            old.set_result(None)
            queue.after_edit(second["key"])
            self.assertFalse(a.exists())
            self.assertTrue(b.exists())
            self.assertEqual(store.require(2, self.name, self.fail)[1]["status"], "resident")
            queue.finish()
        self.assertFalse(b.exists())

    def test_revisit_retired_key_restores_and_requeues(self):
        from concurrent.futures import ThreadPoolExecutor

        store = self.store()
        with store.batch(), ThreadPoolExecutor(1) as worker:
            queue = Checkpoints(store, worker)
            for rev, expected in [(1, "executed"), (2, "executed"), (1, "restored")]:
                path, dep = store.require(rev, self.name, lambda: self.source)
                self.assertEqual(dep["status"], expected)
                queue.schedule(path, dep)
                queue.finish()
                queue.after_edit(dep["key"])
                self.assertTrue(path.exists())
                self.assertEqual(len(list(store.live.glob("*/ready"))), 1)
        self.assertFalse(list(store.live.glob("*/ready")))

    def test_invalid_lifecycle(self):
        with self.assertRaises(ValueError):
            self.store(-1)
        with self.assertRaises(ValueError):
            CrateStore(self.cache, "team", "host", hot_keep=1)
        with self.assertRaises(ValueError):
            CrateStore(self.cache, "team", "host", tmpfs=self.hot, casfs=self.hot, hot_keep=1)
        store = self.store()
        with self.assertRaisesRegex(RuntimeError, "batch lease"):
            store.require(1, self.name, self.fail)
        with store.batch():
            with self.assertRaisesRegex(RuntimeError, "nested"):
                with store.batch():
                    self.fail()
