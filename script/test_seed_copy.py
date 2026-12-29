"""Integrity and copy-cost checks for the opt-in low-I/O seed path."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from build_view import seal
from update_worktrees import copy_seed


class SeedCopyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "seed"
        self.dest = Path(tmp.name) / "work"
        self.source.mkdir()
        self.file = self.source / "app"
        self.file.write_bytes(b"seed")

    def copy(self):
        expected = seal(self.source, "app", jobs=2)
        copied = copy_seed(self.source, self.dest, "app", expected)
        self.assertEqual(seal(self.dest, "app"), expected)
        return copied

    def test_aliases_modes_xattrs_sparse_and_independence(self):
        sub = self.source / "dir"
        sub.mkdir()
        other = sub / "other"
        other.hardlink_to(self.file)
        self.file.chmod(0o755)
        os.utime(self.file, ns=(1600000000123456792,) * 2)
        os.setxattr(self.file, "user.note", b"test")
        (sub / "empty").touch()
        with (sub / "hole").open("wb") as fp:
            fp.write(b"abc")
            fp.truncate(8 << 20)
        sub.chmod(0o555)
        import build_view
        with patch.object(build_view, "_stream_digest", wraps=build_view._stream_digest) as stream:
            self.assertEqual(self.copy(), (8 << 20) + 4)
            self.assertEqual(stream.call_count, 3)
        new = self.dest / "app"
        self.assertTrue(new.samefile(self.dest / "dir/other"))
        self.assertFalse(new.samefile(self.file))
        self.assertEqual(os.getxattr(new, "user.note"), b"test")
        self.assertLess((self.dest / "dir/hole").stat().st_blocks * 512, 4 << 20)
        new.write_bytes(b"edit")
        self.assertEqual(other.read_bytes(), b"seed")

    def test_same_length_same_mtime_change_rejected(self):
        expected = seal(self.source, "app")
        before = self.file.stat()
        self.file.write_bytes(b"evil")
        os.utime(self.file, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaises(ValueError):
            copy_seed(self.source, self.dest, "app", expected)

    def test_invalid_seed_entries(self):
        expected = seal(self.source, "app")
        for i, make in enumerate((lambda p: p.symlink_to("app"), os.mkfifo,
                                  lambda p: os.setxattr(self.file, "user.overlay.foo", b"x"))):
            bad = self.source / "bad"
            make(bad)
            with self.assertRaises(ValueError):
                copy_seed(self.source, self.dest.with_name(str(i)), "app", expected)
            bad.unlink(missing_ok=True)
        os.removexattr(self.file, "user.overlay.foo")
        (self.source.parent / "alias").hardlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "hard link"):
            copy_seed(self.source, self.dest, "app", expected)

    def test_reject_overlay_root_and_symlinked_root(self):
        expected = seal(self.source, "app")
        link = self.dest.parent / "link"
        link.symlink_to(self.source)
        with self.assertRaises(ValueError):
            copy_seed(link, self.dest, "app", expected)
        os.setxattr(self.source, "user.overlay.opaque", b"y")
        with self.assertRaisesRegex(ValueError, "overlay metadata"):
            copy_seed(self.source, self.dest, "app", expected)
        self.assertFalse(self.dest.exists())

    def test_existing_destination_is_not_overwritten(self):
        self.dest.mkdir()
        (self.dest / "app").write_bytes(b"mine")
        with self.assertRaises(FileExistsError):
            self.copy()
        self.assertEqual((self.dest / "app").read_bytes(), b"mine")


    def test_copy_benchmark_alternates_and_cleans_up(self):
        from bench_seed_copy import measure
        expected = seal(self.source, "app")
        self.dest.mkdir(mode=0o700)
        results = measure(self.source, "app", expected, self.dest, 2, 1)
        self.assertEqual([r["method"] for r in results["rows"]],
                         ["cp", "stream", "stream", "cp"])
        for row in results["rows"]:
            self.assertGreater(row["allocated"], 0)
            self.assertGreater(row["rchar"], 0)
        with self.assertRaisesRegex(ValueError, "untrusted"):
            measure(self.source, "app", "0" * 64, self.dest, 1, 2)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(seal(self.source, "app"), expected)

    def test_copy_error_aborts_before_verification_succeeds(self):
        expected = seal(self.source, "app")
        with patch("build_view._stream_digest", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                copy_seed(self.source, self.dest, "app", expected)
        self.assertEqual(seal(self.source, "app"), expected)
