"""Hot library admission, per-key persistence and recovery from an empty pool."""
from concurrent.futures import ThreadPoolExecutor
import errno
import gzip
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import build_action
import crate_session
from crate_session import CrateStore


@unittest.skipUnless(Path("/dev/shm").is_dir(), "requires Linux tmpfs")
class HotTests(unittest.TestCase):
    def setUp(self):
        self.root = self.temp()
        self.cache = self.root / "cache"
        self.cache.mkdir(mode=0o700)
        self.hot = self.temp("/dev/shm")
        self.src = self.root / "lib"
        self.src.write_bytes(b"unchanged data" * 8000)

    def temp(self, parent=None):
        t = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(t.cleanup)
        return Path(t.name)

    def store(self, hot=None, scope="team", platform="tools"):
        return CrateStore(self.cache, scope, platform, tmpfs=hot or self.hot)

    def test_one_producer_one_checkpoint_and_new_mount(self):
        producers = []
        args = ({"v": 1}, "lib.rlib", lambda: producers.append(1) or self.src)
        stores = [self.store() for _ in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            outputs = list(pool.map(lambda st: st.require(*args), stores))
            self.assertEqual(len({path for path, _ in outputs}), 1)
            path, dep = outputs[0]
            self.assertTrue(path.is_relative_to(self.hot))
            self.assertFalse(path.samefile(self.src))
            self.assertEqual(path.stat().st_mode & 0o777, 0o400)
            with patch("crate_session.gzip.GzipFile", wraps=gzip.GzipFile) as files:
                list(pool.map(lambda st: st.persist(path, dep), stores))
                self.assertEqual(sum(c.kwargs.get("mode") == "wb" for c in files.call_args_list), 1)
        packed, = self.cache.glob("*/crates/*/packed")
        self.assertLess(packed.stat().st_size, self.src.stat().st_size)
        fresh, event = self.store(self.temp("/dev/shm")).require(*args)
        self.assertEqual(event["status"], "restored")
        self.assertEqual(event["sha256"], dep["sha256"])
        self.assertFalse(fresh.samefile(path))
        self.assertEqual(fresh.read_bytes(), self.src.read_bytes())
        regular = CrateStore(self.cache, "team", "tools")
        cold, info = regular.require(*args)
        self.assertEqual(info["status"], "restored")
        self.assertTrue(cold.is_relative_to(self.cache))
        self.assertEqual(len(producers), 1)
        self.assertEqual(self.store(scope="fork").require(*args)[1]["status"], "executed")
        self.assertEqual(self.store(platform="other").require(*args)[1]["status"], "executed")
        self.assertEqual(len(producers), 3)

    def test_failed_checkpoint_retry_and_bad_archive(self):
        store = self.store()
        path, dep = store.require(1, "lib.rlib", lambda: self.src)
        with patch("crate_session.os.fsync", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                store.persist(path, dep)
        self.assertFalse(list(self.cache.glob("*/crates/*/packed")))
        self.assertEqual(path.read_bytes(), self.src.read_bytes())
        store.persist(path, dep)
        packed, = self.cache.glob("*/crates/*/packed")
        packed.chmod(0o600)
        packed.write_bytes(packed.read_bytes()[:-1])
        packed.chmod(0o400)
        fresh = self.store(self.temp("/dev/shm"))
        with self.assertRaises((OSError, ValueError, EOFError)):
            fresh.require(1, "lib.rlib", lambda: self.fail("unexpected producer"))
        self.assertFalse(list(fresh.hot.glob("*/ready")))
        self.assertFalse(list(self.cache.glob("*/crates/*/ready")))

    def test_wrong_receipt_never_restores(self):
        store = self.store()
        path, dep = store.require(1, "lib.rlib", lambda: self.src)
        store.persist(path, dep)
        slot = store.root / "crates" / dep["key"]
        for name, sha in [("other.rlib", dep["sha256"]), ("lib.rlib", "0" * 64)]:
            with self.assertRaises(ValueError):
                crate_session.unpack(slot, name, self.root / "rejected", sha)
        self.assertFalse((self.root / "rejected").exists())

    def test_full_pool_uses_original_on_disk_once(self):
        store = self.store()
        build = []
        original = shutil.copyfile

        def fail_hot(src, dest):
            if dest.is_relative_to(self.hot):
                dest.write_bytes(b"partial")
                raise OSError(errno.ENOSPC, "full")
            return original(src, dest)

        with patch("crate_session.shutil.copyfile", side_effect=fail_hot):
            path, receipt = store.require(5, "lib.rlib", lambda: build.append(1) or self.src)
        store.persist(path, receipt)
        self.assertTrue(path.is_relative_to(self.cache))
        self.assertEqual(build_action.digest(path), receipt["sha256"])
        self.assertEqual(len(build), 1)
        self.assertFalse(list(self.hot.rglob("ready")))
        self.assertFalse(list(self.cache.rglob("packed")))

    def test_reject_disk_and_public_storage(self):
        with self.assertRaisesRegex(ValueError, "bounded tmpfs"):
            self.store(self.temp())
        self.hot.chmod(0o755)
        with self.assertRaises(ValueError):
            self.store()
