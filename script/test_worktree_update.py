"""Small, offline regressions for the Linux worktree update controller."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from worktree_layers import Conflict, _encode, _merge, apply_patch, capture, rebase


def entry(data, mode=0o644):
    return mode, data


class Semantics(unittest.TestCase):
    def test_conflicting_and_non_overlapping_text(self):
        base = entry(b"a\nb\nc\nd\n")
        ours = entry(b"A\nb\nc\nd\n", 0o755)
        theirs = entry(b"a\nb\nc\nD\n")
        self.assertEqual(_merge(base, ours, theirs), entry(b"A\nb\nc\nD\n", 0o755))
        self.assertEqual(_merge(base, ours, base), ours)
        self.assertEqual(_merge(base, ours, ours), ours)
        self.assertEqual(_merge(base, base, None), None)
        self.assertEqual(_merge(base, None, base), None)
        for args in ((base, ours, None), (base, None, theirs), (None, ours, theirs),
                     (base, ours, entry(b"X\nb\nc\nd\n")),
                     (base, entry(b"x\0"), entry(b"y\0"))):
            with self.subTest(args=args), self.assertRaises(Conflict):
                _merge(*args)

    def test_rename_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"same")
            (root / "b").write_bytes(b"same")
            old = dict(lower=root, files={"a": [0o644, "id"]})
            new = dict(lower=root, files={"b": [0o644, "id"]})
            file = _encode(entry(b"local"))
            self.assertEqual(rebase(old, new, {"a": file}), ({"b": file}, 1))
            for patch in ({"a": file, "b": file}, {"a": None}, {"b/sub": file}):
                with self.assertRaises(Conflict):
                    rebase(old, new, patch)
            for path in ("../a", "a/../b", ".git/config", "/root"):
                with self.assertRaises(ValueError):
                    apply_patch(root, {path: file})
            (root / "bad").symlink_to("a")
            with self.assertRaises(ValueError):
                capture(root, old)


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0, "Linux user mounts")
class Integration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.src = self.dir / "source"
        self.src.mkdir()
        self.state = self.dir / "private"
        self.state.mkdir(mode=0o700)
        self.paths = self.dir / "list"
        self.paths.write_text("a\ndelete\n")
        self.git("init", "-q")
        self.file = self.src / "a"
        self.file.write_text("one\ntwo\nthree\nfour\n")
        (self.src / "delete").write_text("remove")
        self.update_tree()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.src, *args], text=True).strip()

    def update_tree(self):
        self.git("add", "-A")
        self.tree = self.git("write-tree")

    def invoke(self, code="", status=0, extra=()):
        script = Path(__file__).with_name("update_worktrees.py")
        cmd = [sys.executable, "-B", script, "--repo", self.src, "--tree", self.tree,
               "--state", self.state, "--source", self.src, "--paths", self.paths,
               "--workspaces", "2", "--scope", "test", *extra]
        if code:
            cmd += ["--", sys.executable, "-B", "-c",
                    "import os;from pathlib import Path; i=os.environ['SCORPIO_VIEW_INDEX']; " + code]
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr[-1800:])
        self.assertFalse(list(self.state.glob(".pending-*")))
        self.assertFalse(list(self.state.glob(".work-*")))
        if status in (0, 3):
            return json.loads(result.stdout)
        return result.stderr

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_upper_keeps_persistent_state_on_disk(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as folder:
            flags = ["--tmpfs-upper", folder]
            event = self.invoke("Path('new').write_text(i); Path('delete').unlink()", extra=flags)
            self.assertIn("tmpfs", event)
            self.assertEqual(event["private_paths"], 4)
            self.assertFalse(list(Path(folder).iterdir()))
            self.file.write_text("changed upstream")
            self.update_tree()
            self.invoke("assert Path('new').read_text()==i and not Path('delete').exists(); "
                        "assert Path('a').read_text()=='changed upstream'", extra=flags)
            before = (self.state / "current").read_bytes()
            self.invoke("raise RuntimeError('stop')", 1, flags)
            self.assertEqual((self.state / "current").read_bytes(), before)
            self.assertFalse(list(Path(folder).iterdir()))

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_TINY_TMPFS") == "1",
                         "opt in with noninteractive sudo for one private 4 MiB tmpfs")
    def test_tmpfs_full_preserves_generation_and_cleans_scratch(self):
        self.invoke()
        old = (self.state / "current").read_bytes()
        folder = self.dir / "tiny"
        folder.mkdir(mode=0o700)
        runner = r"""
set -eu
/usr/bin/mount -in -t tmpfs -o "size=4M,nr_inodes=512,nosuid,nodev,mode=0700,uid=$2,gid=$3" tmpfs "$1"
pool=$1
trap '/usr/bin/umount -in "$pool"' EXIT
uid=$2
gid=$3
shift 3
status=0
/usr/bin/setpriv --reuid="$uid" --regid="$gid" --init-groups --reset-env \
    --no-new-privs --bounding-set=-all -- "$@" || status=$?
[ -z "$(/usr/bin/ls -A "$pool")" ] || exit 91
exit "$status"
"""
        result = subprocess.run([
            "/usr/bin/sudo", "-n", "--", "/usr/bin/unshare", "--mount", "--propagation", "private",
            "/bin/sh", "-c", runner, "tmpfs-test", folder, str(os.getuid()), str(os.getgid()),
            sys.executable, "-B", Path(__file__).with_name("update_worktrees.py"),
            "--repo", self.src, "--tree", self.tree, "--state", self.state, "--source", self.src,
            "--paths", self.paths, "--scope", "test", "--workspaces", "2", "--tmpfs-upper", folder,
            "--", sys.executable, "-B", "-c",
            "from pathlib import Path; Path('too-large').write_bytes(b'x' * (8 << 20))"
        ], capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Errno 28", result.stderr)
        self.assertEqual((self.state / "current").read_bytes(), old)
        self.assertFalse(list(self.state.glob(".work-*")))
        self.assertFalse(list(self.state.glob(".pending-*")))
        self.assertFalse(os.path.ismount(folder))
        self.invoke("assert not Path('too-large').exists()")

    def test_change_reuse_whiteout_and_atomic_conflict(self):
        result = self.invoke(
            "Path('a').write_text(i+'\\ntwo\\nthree\\nfour\\n'); "
            "Path('delete').unlink(); Path('new').write_text(i)")
        old = self.state / result["generation"] / "lower"
        self.assertEqual(result["private_paths"], 6)
        self.file.write_text("one\ntwo\nthree\nupstream\n")
        self.update_tree()
        newer = self.invoke(
            "assert Path('a').read_text()==i+'\\ntwo\\nthree\\nupstream\\n'; "
            "assert not Path('delete').exists() and Path('new').read_text()==i",
            extra=["--expected", result["generation"]])
        self.assertEqual(newer["merged"], 2)
        self.assertEqual(newer["fetched_files"], 1)
        new = self.state / newer["generation"] / "lower"
        self.assertTrue((old / "delete").samefile(new / "delete"))
        self.assertEqual((old / "a").read_text(), "one\ntwo\nthree\nfour\n")
        pointer = self.state / "current"
        saved = pointer.read_bytes()
        self.file.write_text("conflict\ntwo\nthree\nupstream\n")
        self.update_tree()
        failed = self.invoke("raise AssertionError()", 3)
        self.assertEqual(failed["conflicts"], {"0": ["a"], "1": ["a"]})
        self.assertEqual(pointer.read_bytes(), saved)
        self.assertIn("stale generation", self.invoke(status=1, extra=["--expected", result["generation"]]))
        self.assertEqual(pointer.read_bytes(), saved)

    def test_failure_never_switches_or_accepts_corruption(self):
        result = self.invoke()
        pointer = self.state / "current"
        saved = pointer.read_bytes()
        self.assertIn("scope", self.invoke(status=1, extra=["--scope", "wrong"]))
        self.invoke("raise RuntimeError('stop')", 1)
        self.assertEqual(pointer.read_bytes(), saved)
        self.file.write_text("new")
        self.update_tree()
        self.file.write_text("wrong")
        self.assertIn("differs from Git", self.invoke(status=1))
        self.assertEqual(pointer.read_bytes(), saved)
        (self.state / result["generation"] / "lower/delete").write_text("corrupt")
        self.assertIn("previous lower is corrupt", self.invoke(status=1))
        self.assertEqual(pointer.read_bytes(), saved)

    def test_rolling_producer_never_mutates_seed_or_commits_failure(self):
        self.rolling_build([])

    def test_stream_seed_and_recover(self):
        self.rolling_build(["--low-io-seed"])

    def test_private_layers_reset_on_producer_change(self):
        self.rolling_build([], persist=True)

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_idle_restore_and_producer_invalidation(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            self.rolling_build([], persist=True, tmpfs=Path(tmp))

    def rolling_build(self, options, persist=False, tmpfs=None):
        from shutil import which
        tool = str(Path(which("python3")).resolve())
        seed = self.dir / "seed"
        seed.mkdir(mode=0o700)
        producer = [tool, "-B", "-c",
                    "import os;from pathlib import Path;"
                    "p=Path(os.environ['CARGO_TARGET_DIR'])/'artifact';"
                    "p.write_bytes(Path('a').read_bytes())"]
        config = dict(tree=self.tree, command=producer, artifact="artifact",
                      base_cache=str(seed), cache_scope="local", tool=[tool])
        script = Path(__file__).with_name("build_view.py")
        subprocess.run([sys.executable, "-B", script, "--source", self.src,
                        "--repo", self.src, "--tree", self.tree, "--paths", self.paths,
                        "--parent", self.dir, "--base-cache", seed, "--cache-scope", "local",
                        "--tool", tool, "--artifact", "artifact", "--workspaces", "1",
                        "--", *producer], check=True, stdout=subprocess.PIPE)
        original = next(seed.glob("*/generation/base/artifact"))
        first = original.read_bytes()
        conf = self.dir / "config"
        conf.write_text(json.dumps(dict(seed=config, producer=producer, tools=[tool])))
        extra = ["--build", conf, *options]
        check = ("out=Path(os.environ['CARGO_TARGET_DIR'])/'artifact';"
                 "assert out.read_bytes()==Path('a').read_bytes();"
                 "out.write_text('private')")
        if persist:
            if tmpfs:
                store = self.dir / "store"
                store.mkdir(mode=0o700)
                extra.extend(["--tmpfs-upper", tmpfs, "--layer-store", store])
            layers = (tmpfs or self.dir) / "layers"
            layers.mkdir(mode=0o700)
            extra.extend(["--private-layers", layers, "--workspace-id", "left",
                          "--workspace-id", "right", "--layer-profile", "test",
                          "--incremental-dir", "incremental"])
            check += ("; inc=out.parent/'incremental'; inc.mkdir(exist_ok=True);"
                      " f=inc/'cache'; assert not f.exists() or f.read_text()==i; f.write_text(i)")
        cold = self.invoke(check, extra=extra)
        self.assertFalse(cold["producer"])
        self.assertEqual(cold["layers"]["restored"], 0)
        def evict():
            for ready in layers.glob("*/ready"):
                os.utime(ready, (100, 100))
            raw = subprocess.check_output([
                sys.executable, "-B", Path(__file__).with_name("idle_layers.py"),
                "--private-layers", layers, "--layer-store", store, "--once",
            ])
            self.assertEqual(json.loads(raw)["spilled"], 2)

        if tmpfs:
            evict()
        (self.src / "unselected").write_text("ignored")
        self.update_tree()
        hit = self.invoke(check, extra=extra)
        self.assertFalse(hit["producer"])
        self.assertEqual(hit["layers"]["restored"], 2 if persist else 0)
        if tmpfs:
            self.assertEqual(hit["layers"]["disk_restored"], 2)
            evict()
        self.file.write_text("modified")
        os.utime(self.file, (0, 0))
        self.update_tree()
        if options:
            # An invalid seed must stop before even a successful producer
            # could overwrite the damaged file and conceal the mismatch.
            ptr = self.state / "current"
            before = ptr.read_bytes()
            st = original.stat()
            original.write_bytes(b"!" * len(first))
            os.utime(original, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertIn("untrusted build output", self.invoke(check, 1, extra))
            self.assertEqual(ptr.read_bytes(), before)
            self.assertFalse((self.state / "rolling").exists())
            original.write_bytes(first)
            os.utime(original, ns=(st.st_atime_ns, st.st_mtime_ns))
        update = self.invoke(check, extra=extra)
        if options:
            self.assertEqual(update["seed_stream_bytes"], len(first))
        self.assertTrue(update["producer"])
        self.assertEqual(update["layers"]["restored"], 0)
        self.assertEqual(update["seed_copy_fused"], bool(options))
        ptr = self.state / "current"
        before = ptr.read_bytes()
        self.invoke("raise RuntimeError('failed consumer')", 1, extra)
        self.assertEqual(ptr.read_bytes(), before)
        update = self.invoke(check, extra=extra)
        self.assertTrue(update["producer"])
        self.assertEqual(update["layers"]["restored"], 0)
        self.assertEqual(update["seed_copy_fused"], bool(options))
        self.assertFalse(self.invoke(check, extra=extra)["producer"])
        self.assertEqual(original.read_bytes(), first)
        self.assertFalse(original.samefile(self.state / "rolling/artifact"))
        (self.state / "rolling/artifact").write_text("corruption")
        self.assertIn("untrusted build output", self.invoke(check, 1, extra))


if __name__ == "__main__":
    unittest.main()
