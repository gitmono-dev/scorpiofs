"""Linux-only checks for the explicit CASFS public library path."""
from pathlib import Path
import errno
import hashlib
import os
import random
import tempfile
import unittest
from unittest.mock import patch

import crate_chunks as chunks
import crate_session as session


class RangeTests(unittest.TestCase):
    def temp(self, directory=None):
        t = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def setUp(self):
        self.root = self.temp()
        self.data = random.Random(35).randbytes(6 * chunks.BLOCK + 83)
        self.source = self.root / "library"
        self.source.write_bytes(self.data)
        self.tmp = self.temp("/dev/shm")
        self.store = session.CrateStore(self.root, "team", "host", tmpfs=self.tmp)
        self.name = "driver.rlib"
        self.group = chunks.family(self.store.context, self.name)
        size = patch.object(chunks, "MIN_FILE", 1)
        size.start()
        self.addCleanup(size.stop)

    def checkpoint(self, n):
        source, rec = self.store.require(n, self.name, lambda: self.source)
        self.store.persist(source, rec)
        return source, rec

    def test_explicit_separate_mount(self):
        for hot, mount in [(None, self.tmp), (self.tmp, self.tmp),
                           (self.tmp, self.root), (self.tmp, self.temp())]:
            with self.assertRaises(ValueError):
                session.CrateStore(self.root, "team", "host", tmpfs=hot, casfs=mount)

    def test_alias_digest_and_permissions(self):
        self.assertEqual(session.mapped_sha(self.source), hashlib.sha256(self.data).hexdigest())
        self.source.write_bytes(b"")
        self.assertEqual(session.mapped_sha(self.source), hashlib.sha256(b"").hexdigest())
        with patch("os.getxattr", return_value=b"x" * 40), self.assertRaises(ValueError):
            session.casfs_export(self.source, self.root / "bad", "a" * 64)
        self.assertFalse((self.root / "bad").exists())

    def prepare(self):
        self.changed = self.data[:700] + b"!" * 199 + self.data[700:]
        self.source.write_bytes(self.changed)
        _, self.rec = self.checkpoint(0)
        self.source.write_bytes(self.data)
        self.donor, _ = self.checkpoint(1)
        self.slot = self.store.root / "crates" / self.rec["key"]

    def restore(self, name):
        dest = self.root / name
        session.unpack(self.slot, self.name, dest, self.rec["sha256"], group=self.group,
                       live=self.store.live)
        self.assertEqual(dest.read_bytes(), self.changed)

    def test_shifted_range_partial_send(self):
        self.prepare()
        calls = []
        real = os.sendfile

        def short(out, src, off, n):
            count = real(out, src, off, min(n, 10003))
            calls.append(count)
            return count

        with patch("os.sendfile", short):
            self.restore("short")
        self.assertGreater(sum(calls), chunks.BLOCK * 4)

    def test_no_splice_or_no_donor(self):
        self.prepare()
        with patch("os.sendfile", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")) as fn:
            self.restore("fallback")
            self.assertTrue(fn.called)
        self.donor.unlink()
        with patch("os.sendfile", side_effect=AssertionError("no donor")):
            self.restore("absent")

    def test_partial_error_fails_closed(self):
        self.prepare()
        with patch("os.sendfile", side_effect=[1, OSError(errno.EIO, "failed")]):
            with self.assertRaises(OSError):
                self.restore("partial")
        self.assertFalse((self.slot / "ready").exists())

    def test_invalid_range_never_publishes(self):
        self.prepare()
        self.donor.chmod(0o600)
        self.donor.write_bytes(bytes(len(self.data)))
        self.donor.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "failed verification"):
            session.publish(self.slot, self.slot, self.name, None, None,
                            group=self.group, live=self.store.live)
        self.assertFalse((self.slot / "ready").exists())

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_CASFS"), "provide a private CASFS scratch")
    def test_native_snapshot_copy_on_write_and_cold_restore(self):
        base = Path(os.environ["SCORPIO_TEST_CASFS"])
        one, two = (session.CrateStore(self.root, "team", "host", tmpfs=self.tmp,
                                        casfs=self.temp(base)) for _ in range(2))
        self.store = one
        first, rec = self.checkpoint(1)
        oid = hashlib.sha1(b"blob %d\0" % len(self.data) + self.data).hexdigest()
        self.assertEqual(os.getxattr(first, "casfs.hash").decode(), oid)
        fresh, event = two.require(1, self.name, lambda: self.fail("unexpected rebuild"))
        self.assertEqual(event["status"], "restored")
        self.assertEqual(event["sha256"], rec["sha256"])
        self.assertNotEqual(first.stat().st_ino, fresh.stat().st_ino)
        fresh.chmod(0o600)
        fresh.write_bytes(b"private")
        self.assertEqual(first.read_bytes(), self.data)
