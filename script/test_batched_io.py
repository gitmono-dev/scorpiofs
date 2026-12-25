"""Regression tests for scoped seeds, adaptive checkpoints and batched writes."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build_action as action
from casfs_seeds import projection_hash
import crate_session as crates
import stage_hot_view as hot
from write_budget import ArchiveWriter, WriteBudget


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)


class Seeds(Fixture):
    def setUp(self):
        super().setUp()
        self.src, self.out, self.seeds = (self.base / n for n in ("src", "out", "seeds"))
        for path in (self.src, self.out, self.seeds):
            path.mkdir(mode=0o700)
        (self.src / "lib").mkdir()
        self.names = ["lib.rs", "lib/x", "lib0", "lib/ü"]
        for name in self.names:
            (self.src / name).write_bytes(name.encode())
        (self.src / "lib/x").chmod(0o755)
        self.git("init", "-q", "--object-format=sha1")
        self.git("add", ".")
        self.selected = self.git("write-tree")
        (self.src / "extra").write_bytes(b"outside projection")
        self.git("add", "extra")
        self.tree = self.git("write-tree").decode()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.src, *args]).strip()

    def stage(self, **kwargs):
        args = dict(scope="project", seeds=self.seeds, forks=2)
        args.update(kwargs)
        return hot.stage(self.src, self.src, self.tree, self.names, self.out, **args)

    def test_git_subset_and_mode_order(self):
        _, rows = hot.inventory(self.src, self.tree)
        self.assertEqual(projection_hash(self.names, rows), self.selected)
        self.assertNotEqual(self.selected.decode(), self.tree)

    def test_initial_publish_then_fork_without_source_reads(self):
        # Emulate only the CASFS syscalls. The command line smoke test uses
        # an actual mount and exercises the kernel's tree encoding.
        def fork(view, attr, key):
            self.assertEqual((attr, key), ("casfs.hash", self.selected))
            pin, = self.seeds.glob("*/ready/tree")
            shutil.copytree(pin, view, dirs_exist_ok=True)

        original = subprocess.check_output

        def call(args, **kw):
            return b"casfs\n" if args[0] == "findmnt" else original(args, **kw)

        with (patch.object(subprocess, "check_output", side_effect=call),
              patch.object(os, "getxattr", return_value=self.selected) as get,
              patch.object(os, "setxattr", side_effect=fork)):
            first = self.stage()
            self.assertEqual(first["casfs_seed"], "published")
            shutil.rmtree(first["root"])
            with patch.object(hot, "_read_at", side_effect=AssertionError("source read")):
                hit = self.stage()
                self.assertEqual(hit["casfs_seed"], "hit")
                self.assertEqual(len(hit["views"]), 2)
                one, two = map(Path, hit["views"])
                (one / "lib/x").write_bytes(b"new")
                self.assertEqual((two / "lib/x").read_bytes(), b"lib/x")
                self.assertFalse((two / "extra").exists())
                with self.assertRaises(ValueError):
                    self.stage(budget=1)
                get.return_value = b"0" * 40
                with self.assertRaises(ValueError):
                    self.stage()
                get.return_value = self.selected
                idx, = self.seeds.glob("*/ready/index")
                idx.write_bytes(b"[]")
                with self.assertRaises(ValueError):
                    self.stage()
            (self.src / "lib/x").write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "differs from Git"):
                self.stage(scope="separate")
            self.assertEqual(list(self.out.iterdir()), [Path(hit["root"])])

    def test_require_casfs_and_scope(self):
        for args in (dict(scope=None), dict(forks=0), dict()):
            with self.assertRaises(ValueError):
                self.stage(**args)


class Checkpoints(Fixture):
    def test_store_high_entropy_and_parallel_compress(self):
        for n, data, level in [(1, os.urandom(1 << 20), 0), (2, b"test" * (5 << 20), 1)]:
            slot = self.base / action.key(n)
            slot.mkdir()
            src = self.base / f"lib{n}.rlib"
            src.write_bytes(data)
            src.chmod(0o400)
            sha = action.digest(src)
            self.assertEqual(crates.compression_level(src, len(data)), level)
            crates.checkpoint(slot, src, sha)
            packed = slot / "packed"
            self.assertLess(packed.stat().st_size, len(data) * (1.01 if not level else 0.1))
            dst = self.base / f"res-{n}"
            self.assertEqual(crates.unpack(slot, src.name, dst, sha), sha)
            self.assertEqual(dst.read_bytes(), data)
            self.assertTrue(gzip.decompress(packed.read_bytes()).endswith(data))

    def test_system_and_fallback_members_interoperate(self):
        data = b"example\0payload" * 8800 + bytes(range(256)) * 17
        with patch("ctypes.CDLL", side_effect=OSError("missing library")):
            fallback = crates.member_encoder(1)
        with patch("ctypes.CDLL", return_value=object()):
            missing_symbol = crates.member_encoder(1)
        encoded = crates.member_encoder(1)(data)
        self.assertEqual(gzip.decompress(encoded + fallback(data) + missing_symbol(data)), data * 3)

    def test_parallel_checkpoint_with_no_system_encoder(self):
        slot = self.base / action.key("legacy")
        slot.mkdir()
        path = self.base / "libexample.so"
        path.write_bytes(b"data" * (4 << 20))
        path.chmod(0o400)
        sha = action.digest(path)
        with patch("ctypes.CDLL", side_effect=OSError("not installed")):
            crates.checkpoint(slot, path, sha)
        self.assertEqual(crates.unpack(slot, path.name, self.base / "restored", sha), sha)

    def test_small_writes_coalesce_and_charges_cover_tail(self):
        class Recording(io.BytesIO):
            def __init__(self):
                super().__init__()
                self.calls = []

            def write(self, data):
                self.calls.append(len(data))
                return super().write(data)

        target = Recording()
        budget = WriteBudget(200)
        stream = ArchiveWriter(target, budget)
        data = b"x" * 101
        for _ in range(2000):
            stream.write(data)
        stream.flush()
        self.assertEqual(target.getvalue(), data * 2000)
        self.assertEqual(budget.written, len(data) * 2000)
        self.assertEqual(target.calls, [65536] * 3 + [5392])


class SmallActions(Fixture):
    def test_scoped_concurrent_packs_and_verification(self):
        src = self.base / "src"
        src.write_bytes(b"x" * 8192)
        sha = action.digest(src)

        def write(n):
            with action.SmallActions(self.base) as small:
                self.assertTrue(small.put(action.key(n), src, sha, 0o755))

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(write, range(32)))
        dest = self.base / "dest"
        with action.SmallActions(self.base) as small:
            self.assertEqual(small.read(action.key(2), dest), sha)
            dest.write_bytes(b"private")
            self.assertEqual(small.read(action.key(2), dest), sha)
            self.assertEqual(dest.read_bytes(), src.read_bytes())
            self.assertEqual(dest.stat().st_mode & 0o777, 0o755)
            db = small.connect()
            with db:
                db.execute("UPDATE outputs SET data=x'00'")
            with self.assertRaises(ValueError):
                small.read(action.key(2), dest)
            self.assertEqual(dest.read_bytes(), src.read_bytes())
        peer = self.base / "other"
        peer.mkdir(mode=0o700)
        with action.SmallActions(peer) as small:
            self.assertIsNone(small.read(action.key(2), dest))

    def test_same_cold_key_across_processes(self):
        program = """
from pathlib import Path
import sys, time
import build_action as a

root = Path(sys.argv[1])
dest = root / sys.argv[2]
source = root / "source"

def compute():
    with (root / "produced").open("xb") as f:
        f.write(b"once")
    time.sleep(0.25)
    return source, a.digest(source), 0o755

with a.SmallActions(root) as cache:
    status, *_ = a.adaptive(root, a.key(1), a.key("plan"), dest, compute, small=cache)
    print(status)
"""
        (self.base / "source").write_bytes(b"isolated")
        procs = [subprocess.Popen(
            [sys.executable, "-B", "-c", program, self.base, str(i)],
            cwd=Path(__file__).parent, stdout=subprocess.PIPE, text=True)
            for i in range(6)]
        states = [p.communicate(timeout=30)[0].strip() for p in procs]
        self.assertTrue(all(p.returncode == 0 for p in procs))
        self.assertEqual(states.count("executed"), 1)
        self.assertLessEqual(set(states), {"executed", "joined", "hit"})
        files = [self.base / str(i) for i in range(6)]
        self.assertEqual(len({p.stat().st_ino for p in files}), 6)
        self.assertEqual({p.read_bytes() for p in files}, {b"isolated"})

    def test_legacy_large_and_hit(self):
        with action.SmallActions(self.base) as small:
            for n, size in enumerate([1024, 65537, 1024]):
                key = action.key(n)
                src = self.base / str(n)
                src.write_bytes(bytes([n]) * size)
                expected = hashlib.sha256(src.read_bytes()).hexdigest()
                dest = self.base / "out"
                args = (self.base, key, action.key("family"), dest)
                status, sha, _ = action.adaptive(*args, lambda: (src, expected, 0o644),
                                                 small=small if n != 2 else None)
                self.assertEqual((status, sha), ("executed", expected))
                dest.unlink()
                status, sha, _ = action.adaptive(*args, lambda: self.fail("repeat"), small=small)
                self.assertEqual((status, sha), ("hit", expected))
                self.assertEqual(dest.read_bytes(), src.read_bytes())
                self.assertEqual((self.base / "actions" / key / "entry").exists(), n != 0)
