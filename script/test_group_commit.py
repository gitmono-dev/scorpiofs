"""Cross-process group commit tests, using the same SQLite WAL as previous sessions."""
import errno
import fcntl
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import build_action as action


class Groups(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hot = self.root / "hot"
        self.hot.mkdir(mode=0o700)
        self.src = self.root / "src"
        self.src.write_bytes(b"verified\n\0bytes")
        self.sha = action.digest(self.src)

    def test_eight_writers_one_commit_then_legacy_read(self):
        with action.SmallActions(self.root, hot=self.hot) as leader:
            self.assertTrue(leader.put(action.key("warm"), self.src, self.sha, 0o644))
            self.assertEqual(leader.commit_rows, 1)
            self.assertEqual(leader.connect().execute("PRAGMA wal_autocheckpoint").fetchone(), (4096,))
        queue, = self.hot.iterdir()
        child = """
from pathlib import Path
import sys, build_action as a
r = Path(sys.argv[1])
with a.SmallActions(r, hot=r / 'hot') as s:
    s.put(a.key(sys.argv[2]), r / 'src', a.digest(r / 'src'), 0o755)
    print(s.commit_rows)
"""
        writers = []
        lock = os.open(queue, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for i in range(8):
                proc = subprocess.Popen(
                    [sys.executable, "-B", "-c", child, self.root, str(i)],
                    cwd=Path(__file__).parent, stdout=subprocess.PIPE, text=True)
                writers.append(proc)
                self.addCleanup(self.stop, proc)
            end = time.monotonic() + 15
            while len(list(queue.glob("*.ready"))) != 8 and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(len(list(queue.glob("*.ready"))), 8)
            with action.SmallActions(self.root) as old:
                self.assertIsNone(old.read(action.key("0"), self.root / "out"))
        finally:
            os.close(lock)
        sizes = [int(p.communicate(timeout=30)[0]) for p in writers]
        self.assertEqual(sorted(sizes), [0] * 7 + [8])
        self.assertFalse(list(queue.iterdir()))
        with action.SmallActions(self.root) as old:
            for i in range(8):
                self.assertEqual(old.read(action.key(str(i)), self.root / "out"), self.sha)
                self.assertEqual((self.root / "out").read_bytes(), self.src.read_bytes())
                self.assertEqual((self.root / "out").stat().st_mode & 0o777, 0o755)

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    def test_stale_corrupt_and_separate_scope(self):
        key = action.key("dead")
        with action.SmallActions(self.root, hot=self.hot) as s:
            s.put(action.key("warm"), self.src, self.sha, 0o644)
            queue, = self.hot.iterdir()
            stale = queue / (key + ".tmp1234.ready")
            stale.write_bytes(action.encode(action.record(key, self.sha, 0o644))
                              + b"\n" + self.src.read_bytes())
            bad = queue / (action.key("bad") + ".tmp4321.ready")
            with bad.open("wb") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                f.write(stale.read_bytes() + b"corruption")
                f.flush()
                s.put(action.key("real"), self.src, self.sha, 0o644)
                self.assertEqual(s.commit_rows, 1)
                self.assertIsNone(s.read(action.key("bad"), self.root / "bad"))
            self.assertFalse(stale.exists())
            self.assertIsNone(s.read(key, self.root / "dest"))
            other = action.private(self.root / "peer", True)
            with action.SmallActions(other, hot=self.hot) as peer:
                self.assertIsNone(peer.read(action.key("real"), self.root / "dest"))
                peer.put(key, self.src, self.sha, 0o755)
            self.assertEqual(len(list(self.hot.iterdir())), 2)
            self.assertIsNone(s.read(key, self.root / "dest"))

    def test_failed_commit_is_atomic_and_recoverable(self):
        key = action.key("new")
        with action.SmallActions(self.root, hot=self.hot) as s:
            s.put(action.key("old"), self.src, self.sha, 0o644)
            with self.assertRaises(sqlite3.IntegrityError):
                s._commit([(key, b"first", b"data"), (key, b"second", b"data")])
            self.assertIsNone(s.read(key, self.root / "missing"))
            with patch.object(s, "_commit", side_effect=sqlite3.OperationalError("disk full")):
                with self.assertRaises(sqlite3.OperationalError):
                    s.put(key, self.src, self.sha, 0o644)
            self.assertFalse(list(self.hot.rglob("*.ready")))
            self.assertIsNone(s.read(key, self.root / "missing"))
            s.put(key, self.src, self.sha, 0o644)
            self.assertEqual(s.read(key, self.root / "out"), self.sha)

    def test_exit_after_commit_before_notification(self):
        child = """
from pathlib import Path
import sys, os, build_action as a
r=Path(sys.argv[1])
class Stopped(a.SmallActions):
    def _commit(self, rows):
        super()._commit(rows)
        os._exit(42)
with Stopped(r, hot=r/'hot') as s:
    s.put(a.key('first'), r/'src', a.digest(r/'src'), 0o644)
"""
        result = subprocess.run([sys.executable, "-B", "-c", child, self.root],
                                cwd=Path(__file__).parent, timeout=15)
        self.assertEqual(result.returncode, 42)
        self.assertEqual(len(list(self.hot.rglob("*.ready"))), 1)
        with action.SmallActions(self.root, hot=self.hot) as cache:
            self.assertEqual(cache.read(action.key("first"), self.root / "out"), self.sha)
            cache.put(action.key("next"), self.src, self.sha, 0o644)
            self.assertEqual(cache.commit_rows, 1)
            self.assertFalse(list(self.hot.rglob("*.ready")))
            self.assertEqual(cache.connect().execute("SELECT count(*) FROM outputs").fetchone(), (2,))

    def test_invalid_identity_never_becomes_a_path(self):
        with action.SmallActions(self.root, hot=self.hot) as s:
            with self.assertRaises(ValueError):
                s.put("../unsafe", self.src, self.sha, 0o644)
            self.assertFalse(list(self.hot.iterdir()))

    def test_tmpfs_full_falls_back_to_direct_wal(self):
        with action.SmallActions(self.root, hot=self.hot) as s:
            s.connect()
            with patch.object(tempfile, "NamedTemporaryFile",
                              side_effect=OSError(errno.ENOSPC, "tmpfs full")):
                s.put(action.key("disk"), self.src, self.sha, 0o755)
            self.assertEqual(s.commit_rows, 1)
            self.assertEqual(s.read(action.key("disk"), self.root / "out"), self.sha)
