"""Private incremental state must belong to exactly one verified workspace."""
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import private_layers as layers


class LayerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.base = self.root / "base"
        self.base.mkdir()
        self.cache = self.root / "private"
        self.cache.mkdir(mode=0o700)
        self.args = Namespace(private_layers=self.cache, workspace_id=["fork-A"],
                              layer_profile="recipe", incremental_dir=["debug/incremental"],
                              metacopy=False)

    def lease(self, number, scope="project-A"):
        work = self.root / str(number)
        work.mkdir()
        return layers.lease(self.args, work, self.base, [scope, "sealed"])

    def populate(self):
        with self.lease(1) as stats:
            upper = self.root / "1/0/out/debug"
            inc = upper / "incremental"
            inc.mkdir(parents=True)
            (inc / "graph").write_bytes(b"contents")
            (inc / "alias").hardlink_to(inc / "graph")
            (upper / "stale-binary").touch()
        self.assertEqual(stats["saved"], 1)
        return next(self.cache.glob("*/ready/data/debug/incremental"))

    def test_other_scope_is_cold_and_leases_are_exclusive(self):
        self.populate()
        with self.lease(2, "project-B") as cold:
            self.assertEqual(cold["restored"], 0)
        with self.lease(3) as hot:
            self.assertEqual(hot["restored"], 1)
            path = self.root / "3/0/out/debug"
            self.assertFalse((path / "stale-binary").exists())
            self.assertTrue((path / "incremental/graph").samefile(path / "incremental/alias"))
            with self.assertRaises(BlockingIOError), self.lease(4):
                self.fail("concurrent consumer admitted")

    def test_tamper_before_restore(self):
        inc = self.populate()
        (inc / "graph").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "seal mismatch"), self.lease(2):
            self.fail("corrupt graph restored")

    def test_no_outside_alias(self):
        inc = self.populate()
        (self.root / "alias").hardlink_to(inc / "graph")
        with self.assertRaisesRegex(ValueError, "external data link"), self.lease(2):
            self.fail("externally writable graph restored")

    def test_no_symlink_in_path_or_delta(self):
        with self.assertRaisesRegex(ValueError, "invalid incremental directory"), self.lease(1):
            upper = self.root / "1/0/out"
            upper.mkdir(parents=True)
            (upper / "debug").symlink_to(self.base)
        with self.assertRaisesRegex(ValueError, "unsupported incremental entry"), self.lease(2):
            inc = self.root / "2/0/out/debug/incremental"
            inc.mkdir(parents=True)
            (inc / "graph").symlink_to(self.base)
        self.assertFalse(list(self.cache.glob("*/ready")))
