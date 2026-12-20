"""Check idle eviction, namespace isolation and reactivation failure handling."""
from argparse import Namespace
from contextlib import ExitStack
import errno
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import idle_layers
import layer_archive
import private_layers as layers


@unittest.skipUnless(Path("/dev/shm").is_dir(), "requires Linux tmpfs")
class IdleLayers(unittest.TestCase):
    def setUp(self):
        self.disk = self.tmp()
        self.root = self.tmp("/dev/shm")
        self.base = self.disk / "base"
        self.base.mkdir()
        self.store = self.disk / "cold"
        self.store.mkdir(mode=0o700)
        self.pool = self.tmp(self.root)
        self.args = Namespace(private_layers=self.pool, workspace_id=["fork-A"],
                              layer_profile="test", metacopy=False, layer_store=self.store,
                              incremental_dir=["debug/incremental"])

    def tmp(self, parent=None):
        t = TemporaryDirectory(dir=parent)
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def lease(self, scope="A"):
        self.work = self.tmp(self.root)
        return layers.lease(self.args, self.work, self.base, [scope, "digest"])

    def inc(self, i=0):
        return self.work / str(i) / "out/debug/incremental"

    def seed(self):
        with self.lease():
            for index, name in enumerate(self.args.workspace_id):
                inc = self.inc(index)
                inc.mkdir(parents=True)
                (inc / "graph").write_text(name)
                (inc / "alias").hardlink_to(inc / "graph")
                os.utime(inc / "graph", ns=(111, 123456789))
        for ready in self.pool.glob("*/ready"):
            os.utime(ready, (10, 10))

    def sweep(self):
        return idle_layers.sweep(self.pool, self.store, 120)

    def test_idle_subset_active_lock_and_reordering(self):
        self.args.workspace_id.append("fork-B")
        self.seed()
        a, b = sorted(self.pool.glob("*/ready"))
        os.utime(a, None)
        with ExitStack() as stack:
            layers.lock_dir(stack, b.parent)
            self.assertEqual(self.sweep()["busy"], 1)
            self.assertTrue(b.is_dir())
        self.assertEqual(self.sweep()["spilled"], 1)
        self.assertFalse(b.exists())
        self.assertTrue(a.exists())
        self.args.workspace_id.reverse()
        with self.lease() as m:
            self.assertEqual((m["restored"], m["disk_restored"]), (2, 1))
            for index, name in enumerate(self.args.workspace_id):
                graph = self.inc(index) / "graph"
                self.assertEqual(graph.read_text(), name)
                self.assertTrue(graph.samefile(self.inc(index) / "alias"))
                self.assertEqual(graph.stat().st_mtime_ns, 123456789)
        self.assertEqual(len(list(self.pool.glob("*/ready"))), 2)
        self.assertFalse(list(self.store.glob("*/archive")))
        self.assertEqual(self.sweep()["spilled"], 0)

    def test_new_pool_failed_consumer_then_retry_and_scope(self):
        self.seed()
        self.assertEqual(self.sweep()["spilled"], 1)
        self.pool = self.args.private_layers = self.tmp(self.root)
        with self.lease("B") as other:
            self.assertEqual(other["restored"], 0)
        with self.assertRaisesRegex(RuntimeError, "stopped"), self.lease():
            (self.inc() / "graph").write_text("uncommitted")
            raise RuntimeError("stopped")
        with self.lease() as m:
            self.assertEqual(m["disk_restored"], 1)
            self.assertEqual((self.inc() / "graph").read_text(), "fork-A")
        with self.lease() as m:
            self.assertEqual((m["restored"], m["disk_restored"]), (1, 0))

    def test_invalid_archive_not_mounted(self):
        self.seed()
        self.sweep()
        archive, = self.store.glob("*/archive")
        archive.write_bytes(archive.read_bytes()[:-1])
        with self.assertRaisesRegex(ValueError, "checksum"), self.lease():
            self.fail("partial layer mounted")
        self.assertFalse(self.inc().exists())
        self.assertTrue(archive.exists())

    def test_failed_spill_and_restore_preserve_last_good_copy(self):
        self.seed()
        full = OSError(errno.ENOSPC, "no space")
        with patch.object(layer_archive.os, "fsync", side_effect=full):
            self.assertEqual(len(self.sweep()["errors"]), 1)
        self.assertFalse(list(self.store.glob("*/archive")))
        self.assertEqual(self.sweep()["spilled"], 1)
        with patch.object(layer_archive, "unpack", side_effect=full):
            with self.assertRaises(OSError), self.lease():
                self.fail("partial restore")
        self.assertTrue(list(self.store.glob("*/archive")))
        with self.lease() as m:
            self.assertEqual(m["disk_restored"], 1)

    def test_opaque_and_whiteout(self):
        with self.lease():
            inc = self.inc()
            inc.mkdir(parents=True)
            os.setxattr(inc, "user.overlay.opaque", b"y")
            os.mknod(inc / "deleted", stat.S_IFCHR, 0)
            (inc / "deleted-again").hardlink_to(inc / "deleted")
        ready, = self.pool.glob("*/ready")
        os.utime(ready, (10, 10))
        self.assertEqual(self.sweep()["spilled"], 1)
        with self.lease():
            inc = self.inc()
            self.assertEqual(os.getxattr(inc, "user.overlay.opaque"), b"y")
            self.assertTrue((inc / "deleted").is_char_device())
            self.assertEqual((inc / "deleted").stat().st_rdev, 0)
            self.assertTrue((inc / "deleted").samefile(inc / "deleted-again"))

    def test_wrong_store_and_changed_metadata(self):
        self.seed()
        other = self.tmp(self.disk)
        self.assertEqual(idle_layers.sweep(self.pool, other, 120)["spilled"], 0)
        ready, = self.pool.glob("*/ready")
        os.setxattr(ready / "data/debug/incremental", "user.overlay.opaque", b"y")
        self.assertIn("seal mismatch", str(self.sweep()["errors"]))
        self.assertTrue(ready.exists())
        with self.assertRaisesRegex(ValueError, "local"):
            layers.store_id(self.pool, self.tmp(self.root))

    def test_unsafe_archive_paths_rejected(self):
        import io
        data = io.BytesIO(b'["file","../escaped",0,0,0]\nnull\n')
        with self.assertRaisesRegex(ValueError, "unsafe"):
            layer_archive.unpack(data, self.pool)
        self.assertFalse((self.root / "escaped").exists())

    def test_sparse_dep_graph(self):
        with self.lease():
            self.inc().mkdir(parents=True)
            graph = self.inc() / "dep-graph.bin"
            with graph.open("wb") as f:
                f.write(b"prefix")
                f.seek(3 << 20)
                f.write(b"graph")
                f.truncate(5 << 20)
            blocks = graph.stat().st_blocks
        ready, = self.pool.glob("*/ready")
        os.utime(ready, (10, 10))
        self.assertEqual(self.sweep()["spilled"], 1)
        with self.lease():
            graph = self.inc() / "dep-graph.bin"
            self.assertEqual(graph.stat().st_size, 5 << 20)
            self.assertEqual(graph.stat().st_blocks, blocks)
            self.assertLess(blocks * 512, 5 << 20)
            self.assertEqual(graph.read_bytes()[3 << 20:][:5], b"graph")

    def test_adaptive_skips_young_and_locked_then_stops_at_low(self):
        from test_memory_pressure import policy
        self.args.workspace_id = ["a", "b", "c", "d"]
        self.seed()
        young, locked, oldest, newer = sorted(self.pool.glob("*/ready"))
        os.utime(young, None)
        os.utime(locked, (1, 1))
        os.utime(oldest, (2, 2))
        os.utime(newer, (3, 3))
        pressure = policy()
        with ExitStack() as stack:
            layers.lock_dir(stack, locked.parent)
            samples = [dict(pool=85), dict(pool=61), dict(pool=52)]
            with patch("memory_pressure.sample", side_effect=samples):
                report = idle_layers.sweep(self.pool, self.store, 60, pressure=pressure)
        self.assertEqual((report["spilled"], report["busy"]), (1, 1))
        self.assertFalse(report["pressure"])
        self.assertFalse(oldest.exists())
        self.assertTrue(young.exists() and locked.exists() and newer.exists())
        with patch("memory_pressure.sample", return_value=dict(pool=95)):
            idle_layers.sweep(self.pool, self.store, 60, pressure=pressure)
        self.assertTrue(young.exists())

    def test_no_pressure_and_max_idle_with_paced_archive(self):
        from test_memory_pressure import policy
        from write_budget import WriteBudget
        self.seed()
        pressure = policy()
        with patch("memory_pressure.sample", return_value=dict(host=32, pool=15)):
            self.assertEqual(idle_layers.sweep(self.pool, self.store, 60,
                                               pressure=pressure)["spilled"], 0)
            result = idle_layers.sweep(self.pool, self.store, 60, pressure=pressure,
                                       max_idle=120, budget=WriteBudget(2))
        self.assertEqual(result["written_bytes"], result["archived_bytes"] + 32)
        self.assertEqual(result["spilled"], 1)
        with self.lease() as m:
            self.assertEqual(m["disk_restored"], 1)
            self.assertEqual((self.inc() / "graph").read_text(), "fork-A")
