"""Verify that the extent experiment measures the intended backing files."""
import hashlib
import mmap
from pathlib import Path
import sys
import tempfile
import unittest

from bench_crate_pages import BLOCK, compare


@unittest.skipUnless(sys.platform == "linux" and Path("/proc/self/smaps").exists(),
                     "requires Linux per-mapping accounting")
class CratePageTests(unittest.TestCase):
    def test_reordered_extent_and_partial_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            a, b = scratch / "version A", scratch / "version B"
            x, y = b"x" * BLOCK, b"y" * BLOCK
            a.write_bytes(x + y + b"first")
            b.write_bytes(y + x + b"second")
            result = compare([a, b], scratch)
            self.assertEqual(result["digests"], [
                hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b)])
            self.assertEqual(result["unique_pages"], 4)
            self.assertEqual(result["bytes"], 2 * (BLOCK + mmap.PAGESIZE))
            self.assertEqual(result["direct_kib"]["Rss"], result["mapped_kib"]["Rss"])
            self.assertLess(result["mapped_kib"]["Pss"], result["direct_kib"]["Pss"])
            self.assertEqual(set(scratch.iterdir()), {a, b})

    def test_reject_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            empty = scratch / "empty"
            empty.touch()
            for files in ([], [empty], [empty] * 17):
                with self.assertRaises(ValueError):
                    compare(files, scratch)
            self.assertEqual(list(scratch.iterdir()), [empty])
