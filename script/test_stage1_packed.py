"""Exercise cold reconstruction independently of Buck2's local materializer."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import os
import sys

import build_action as ac
import stage1_packed as packed


@unittest.skipUnless(sys.platform == "linux" and packed.ZSTD.is_file(), "requires Linux + zstd")
class DriverWindow(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.window = self.root / "resident"
        self.window.mkdir(mode=0o700)
        self.plan = dict(
            cache=str(self.root),
            platform="stage1",
            scope="test",
            root="source",
            zstd_sha256=ac.digest(packed.ZSTD.resolve()),
        )
        self.name = "libdriver.so"
        self.payload = (b"ordinary rust symbols\0" + bytes(range(256))) * 8201
        self.source = self.root / self.name
        self.source.write_bytes(self.payload)
        self.pack = self.root / (self.name + ".zst")
        self.dep = packed.pack(
            self.source,
            self.pack,
            dict(
                name=self.name,
                key="source",
                context=packed.context(self.plan),
                size=len(self.payload),
                sha256=ac.digest(self.source),
            ),
        )
        self.source.unlink()
        self.raw = self.window / self.name

    def test_cold_and_hot_without_source(self):
        packed.validate(self.plan, self.pack, self.dep)
        actual = packed.prepare(self.window, self.pack, self.dep)
        self.assertEqual(actual, self.raw)
        self.assertEqual(actual.read_bytes(), self.payload)
        stat = actual.stat()
        self.assertEqual(stat.st_mode & 0o777, 0o444)
        self.assertEqual(
            packed.prepare(self.window, self.pack, self.dep).stat().st_ino, stat.st_ino
        )
        actual.unlink()
        self.assertEqual(
            packed.prepare(self.window, self.pack, self.dep).read_bytes(), self.payload
        )

    def test_bad_working_copy_recovers_from_archive(self):
        self.raw.write_bytes(b"x" * len(self.payload))
        self.raw.chmod(0o444)
        with self.raw.open("rb") as earlier:
            self.assertEqual(
                packed.prepare(self.window, self.pack, self.dep).read_bytes(), self.payload
            )
            self.assertEqual(earlier.read(1), b"x")

    def test_damage_never_replaces_prior_generation(self):
        self.raw.write_bytes(b"old")
        self.raw.chmod(0o444)
        for changes in [
            dict(sha256="0" * 64),
            dict(size=1),
            dict(size=packed.MAX_FILE + 1),
            dict(packed_sha256="0" * 64),
        ]:
            with self.assertRaises(ValueError):
                packed.prepare(self.window, self.pack, dict(self.dep, **changes))
            self.assertEqual(self.raw.read_bytes(), b"old")
            self.assertEqual(list(self.window.iterdir()), [self.raw])
        self.pack.chmod(0o600)
        with self.pack.open("r+b") as fp:
            fp.truncate(self.dep["packed_size"] - 3)
        with self.assertRaisesRegex(ValueError, "invalid cold driver"):
            packed.prepare(self.window, self.pack, self.dep)
        self.assertEqual(self.raw.read_bytes(), b"old")

    def test_refuse_foreign_inputs(self):
        for changes in [
            dict(scope="peer"),
            dict(root="other"),
            dict(platform="other"),
            dict(zstd_sha256="bogus"),
        ]:
            with self.assertRaises(ValueError):
                packed.validate(dict(self.plan, **changes), self.pack, self.dep)
        for changes in [dict(name="../libdriver.so"), dict(encoding="old"), dict(packed_size=0)]:
            with self.assertRaises(ValueError):
                packed.validate(self.plan, self.pack, dict(self.dep, **changes))

    def test_no_replace_unmanaged_slot_or_ordinary_folder(self):
        self.raw.symlink_to(self.pack)
        with self.assertRaises(ValueError):
            packed.prepare(self.window, self.pack, self.dep)
        self.raw.unlink()
        os.link(self.pack, self.raw)
        with self.assertRaises(ValueError):
            packed.prepare(self.window, self.pack, self.dep)
        with self.assertRaises(ValueError), packed.lease(self.plan, self.name):
            pass


if __name__ == "__main__":
    unittest.main()
