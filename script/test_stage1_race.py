"""Output confinement for Buck's stable artifact symlinks."""

import os
from pathlib import Path
import tempfile
import unittest

from probe_stage1_race import private_output


class OutputPaths(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.cell = self.root / "buck-out" / "probe-a"
        self.cell.mkdir(parents=True)
        self.real = self.cell / "gen" / "main"
        self.real.parent.mkdir()
        self.real.write_bytes(b"data")

    def test_accepts_direct_and_internal_links(self):
        os.link(self.real, self.cell / "stash-copy")
        stable = self.cell / "stable"
        stable.symlink_to("gen", target_is_directory=True)
        self.assertEqual(private_output(stable / "main", self.cell), self.real)
        self.assertEqual(private_output(self.real, self.cell), self.real)

    def test_rejects_other_isolation_and_shared_inode(self):
        other = self.cell.parent / "probe-b"
        other.mkdir()
        foreign = other / "main"
        foreign.write_bytes(b"data")
        link = self.cell / "escape"
        link.symlink_to(foreign)
        for path in (link, foreign, self.cell / ".." / "probe-a" / "gen" / "main"):
            with self.assertRaises(ValueError):
                private_output(path, self.cell)
        (self.cell / "soft").symlink_to(self.real)
        os.link(self.real, other / "alias")
        with self.assertRaises(ValueError):
            private_output(self.real, self.cell)

    def test_rejects_aliased_output_root(self):
        alias = self.root / "other"
        alias.symlink_to(self.cell, target_is_directory=True)
        with self.assertRaises(ValueError):
            private_output(alias / "gen" / "main", alias)
