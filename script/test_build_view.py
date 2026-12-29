import json
import shlex
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from build_view import seal


class OutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "target"
        self.out.mkdir()
        self.file = self.out / "bin"
        self.file.write_bytes(b"base")

    def test_internal_links_and_equal_size_equal_time_rewrite(self):
        (self.out / "second").hardlink_to(self.file)
        before = seal(self.out, "bin")
        st = self.file.stat()
        self.file.write_bytes(b"edit")
        os.utime(self.file, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(before, seal(self.out, "bin"))

    def test_calibration_checks_each_sample_and_prefers_fewer_workers_on_near_ties(self):
        from unittest.mock import patch
        import bench_build_verify as bench

        expected = seal(self.out, "bin")
        sample = bench.measure(self.out, "bin", expected, 3)
        self.assertEqual(len(sample["rows"]), 12)
        for n in (1, 2, 4, 8):
            self.assertEqual(sum(r["jobs"] == n for r in sample["rows"]), 3)
        with patch.object(bench, "seal", side_effect=[expected, "0" * 64]):
            with self.assertRaisesRegex(ValueError, "differs"):
                bench.measure(self.out, "bin", expected, 3)
        for rounds in (2, 26):
            with self.assertRaises(ValueError):
                bench.measure(self.out, "bin", expected, rounds)

        # One very short result must not win against three stable timings.
        clock = iter([n for cost in (5, 1.02, 1, 2, 2, 1, 1.02, 5, 1, 0.01, 2, 1.02)
                      for n in (0, cost)])
        with patch.object(bench.time, "monotonic", side_effect=clock), \
                patch.object(bench, "seal", return_value=expected):
            self.assertEqual(bench.measure(self.out, "bin", expected, 3)["selected"], 4)

    def test_parallel_seal_keeps_manifest_and_hashes_aliases_once(self):
        from unittest.mock import patch
        import build_view

        self.file.write_bytes(b"z" * (2 << 20))
        (self.out / "other").write_bytes(b"a" * (1 << 20))
        (self.out / "alias").hardlink_to(self.file)
        for i in range(270):
            (self.out / f"entry-{i}").touch()
        expected = seal(self.out, "bin")
        with patch.object(build_view, "_large_digest", wraps=build_view._large_digest) as work:
            self.assertEqual(seal(self.out, "bin", jobs=4), expected)
            self.assertEqual(work.call_count, 2)
        with patch.object(build_view, "_large_digest", side_effect=OSError("read failed")):
            with self.assertRaisesRegex(OSError, "read failed"):
                seal(self.out, "bin", jobs=4)
        before = self.file.stat()
        self.file.unlink()
        self.file.write_bytes(b"z" * (2 << 20))
        with self.assertRaisesRegex(ValueError, "output changed"):
            build_view._large_digest(self.file, before)
        (self.out.parent / "outside").hardlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "hard link"):
            seal(self.out, "bin", jobs=4)

    def test_external_links_and_missing_output(self):
        with self.assertRaises(ValueError):
            seal(self.out, "missing")
        (self.out.parent / "external").hardlink_to(self.file)
        with self.assertRaises(ValueError):
            seal(self.out, "bin")

    def test_forbid_symlinks_special_files_and_overlay_attributes(self):
        link = self.out / "bad"
        link.symlink_to("../outside")
        with self.assertRaises(ValueError):
            seal(self.out, "bin")
        link.unlink()
        os.mkfifo(link)
        with self.assertRaises(ValueError):
            seal(self.out, "bin")
        link.unlink()
        os.setxattr(self.file, "user.overlay.whiteout", b"y")
        with self.assertRaises(ValueError):
            seal(self.out, "bin")


# A tiny trusted recipe. All views must see the same path, distinct writable
# state, and no writable alias for either lower. The marker is outside the view.
RECIPE = """
import errno, os, sys
from pathlib import Path
out = Path(os.environ["CARGO_TARGET_DIR"])
home = Path(os.environ["CARGO_HOME"])
src = Path("input")
root = out.parents[1]
log = Path(sys.argv[1])
assert src.read_bytes() == b"base"
if sys.argv[2] == "build":
    if not (out / "bin").exists():
        (out / "bin").write_bytes(b"original")
        with (log / "cold").open("a") as f:
            f.write("built\\n")
        if sys.argv[3] == "fail":
            sys.exit(42)
        if sys.argv[3] == "drift":
            (log / "tool").write_bytes(b"different")
    assert (out / "bin").read_bytes() == b"original"
else:
    index = os.environ["SCORPIO_VIEW_INDEX"]
    for low in [root / "inputs/input", root / "base/bin"]:
        if low.exists():
            try:
                low.write_bytes(b"bad")
            except OSError as exc:
                assert exc.errno == errno.EROFS
            else:
                raise AssertionError("writable lower")
    with (home / "unique").open("x") as f:
        f.write(index)
    src.write_text(index)
    (out / "bin").write_text(index)
    assert src.read_text() == (out / "bin").read_text() == index
    (log / index).write_text(str(Path.cwd()))
"""


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0,
                     "requires an unprivileged Linux user")
class BatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("unshare") or subprocess.call(
            ["unshare", "--map-current-user", "--mount", "--keep-caps", "true"],
            stderr=subprocess.DEVNULL
        ):
            raise unittest.SkipTest("unprivileged user namespaces disabled")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        (self.src / "input").write_bytes(b"base")
        (self.root / "paths").write_text("input\n")
        (self.root / "tool").write_bytes(b"tool")
        (self.root / "driver.py").write_text(RECIPE)
        self.git("init", "-q")
        self.git("add", "input")
        self.tree = self.git("write-tree").strip()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.src, *args], text=True)

    def invoke(self, mode="normal", independent=False, metacopy=False):
        command = [sys.executable, str(self.root / "driver.py"), str(self.root)]
        result = subprocess.run([
            sys.executable, "-B", Path(__file__).with_name("build_view.py"),
            "--source", self.src, "--repo", self.src, "--tree", self.tree,
            "--paths", self.root / "paths", "--parent", self.root,
            "--tool", self.root / "tool", "--artifact", "bin", "--workspaces", "4",
            "--after", shlex.join(command + ["after"]),
            *(["--independent"] if independent else []),
            *(["--metacopy"] if metacopy else []), "--", *command, "build", mode,
        ], text=True, capture_output=True, timeout=30)
        self.assertEqual(list(self.root.glob("scorpio-batch-*")), [])
        self.assertEqual((self.src / "input").read_bytes(), b"base")
        return result

    def check_success(self, independent):
        result = self.invoke(independent=independent)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)
        self.assertFalse(row["metacopy"])
        self.assertEqual(row["base_sha256"] is None, independent)
        self.assertGreater(row["output_bytes"], 0)
        self.assertLessEqual(row["stage_s"], row["prepare_s"])
        self.assertEqual((self.root / "cold").read_text().count("built"), 4 if independent else 1)
        self.assertEqual(len({(self.root / str(i)).read_text() for i in range(4)}), 1)

    def test_single_producer_and_private_writes(self):
        self.check_success(False)

    def test_independent_control(self):
        self.check_success(True)

    def test_independent_never_needs_metacopy(self):
        result = self.invoke(independent=True, metacopy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["metacopy"])
        self.assertEqual((self.root / "cold").read_text().count("built"), 4)

    def test_metacopy_launcher_keeps_build_args_private_and_fails_closed(self):
        from unittest.mock import patch
        import build_metacopy

        part = self.root / "part"
        part.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(self.src, target_is_directory=True)
        argv, env = ["/a/private/command"], {"EXAMPLE": "private-value"}
        records = []

        def reject(cmd, **kwargs):
            self.assertEqual(cmd[:3], ["/usr/bin/sudo", "-n", "--"])
            self.assertNotIn(argv[0], str(cmd))
            self.assertNotIn(env["EXAMPLE"], str((cmd, kwargs)))
            request = Path(cmd[-1])
            self.assertEqual(json.loads(request.read_bytes()), [argv, env])
            records.append(request)
            return subprocess.CompletedProcess(cmd, 1)

        with patch.object(build_metacopy.subprocess, "run", side_effect=reject):
            with self.assertRaises(ValueError):
                build_metacopy.run(part, alias, argv, env)
            self.assertFalse(records)
            self.assertEqual(build_metacopy.run(part, self.src, argv, env).returncode, 1)
        self.assertFalse(records[0].exists())
        self.assertEqual(list(part.iterdir()), [part / "merged"])

    def test_failure_before_publication_then_fresh_retry(self):
        result = self.invoke("fail")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "0").exists())
        self.assertEqual((self.root / "cold").read_text(), "built\n")
        (self.root / "cold").unlink()
        self.check_success(False)

    def test_tool_drift_blocks_all_consumers(self):
        result = self.invoke("drift")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tool changed", result.stderr)
        self.assertFalse((self.root / "0").exists())

    def cache_run(self, *flags, scope="test-v1", command="normal", count=2,
                  src=None, env=None, tree=None):
        command_line = [sys.executable, str(self.root / "driver.py"), str(self.root)]
        return subprocess.run([
            sys.executable, "-B", Path(__file__).with_name("build_view.py"),
            "--source", src or self.src, "--repo", self.src, "--tree", tree or self.tree,
            "--paths", self.root / "paths", "--parent", self.root,
            "--tool", self.root / "tool", "--artifact", "bin", "--workspaces", str(count),
            "--after", shlex.join(command_line + ["after"]),
            "--base-cache", self.root / "cache", "--cache-scope", scope,
            *flags, "--", *command_line, "build", command,
        ], text=True, capture_output=True, timeout=40, env=env)

    def cached(self, *args, **kwargs):
        result = self.cache_run(*args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_METACOPY") == "1",
                         "opt in on a trusted host with noninteractive sudo")
    def test_metacopy_hardlink_isolation(self):
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "driver.py").write_text("""
import os, sys
from pathlib import Path
assert os.getuid() == os.geteuid() != 0
assert os.getresuid() == (os.getuid(),) * 3
out = Path(os.environ['CARGO_TARGET_DIR'])
file = out/'bin'
log = Path(sys.argv[1])
if sys.argv[2] == 'build':
    if not file.is_file():
        file.write_bytes(b'A' * (4 << 20))
        (out/'remove').write_bytes(b'remove')
    assert file.read_bytes() == b'A' * (4 << 20)
else:
    idx = os.environ['SCORPIO_VIEW_INDEX']
    upper = out.parents[1]/idx/'out'
    alias = out/'linked'
    alias.hardlink_to(file)
    (out/'remove').unlink()
    assert alias.samefile(file)
    assert alias.read_bytes() == b'A' * (4 << 20)
    assert (upper/'linked').stat().st_blocks * 512 < file.stat().st_size // 2
    with alias.open('r+b') as f:
        f.write(idx.encode())
    assert file.read_bytes() == idx.encode() + b'A' * ((4 << 20)-1)
    assert (out.parents[1]/'base/bin').read_bytes() == b'A' * (4 << 20)
    Path('input').write_text(idx)
    assert Path('input').read_text() == idx
    (log/idx).write_text(str(os.getuid()))
""")
        history = self.root / "history"
        history.mkdir(mode=0o700)
        cold = self.cached("--metacopy", "--history-dir", history)
        self.assertTrue(cold["metacopy"])
        self.assertEqual(cold["cache_status"], "published")
        hit = self.cached("--metacopy", "--history-dir", history, "--batches", "2")
        self.assertNotEqual(hit["policy_key"], cold["policy_key"])
        self.assertEqual(hit["cache_status"], "hit")
        self.assertEqual(cold["base_sha256"], hit["base_sha256"])
        self.assertEqual((self.src / "input").read_bytes(), b"base")
        for i in range(2):
            self.assertEqual((self.root / str(i)).read_text(), str(os.getuid()))
        self.assertFalse(list(self.root.glob("scorpio-batch-*")))

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_inputs_keep_disk_base_and_read_only_lower(self):
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
lower = root / "inputs"
if (log / "expect-ram").exists():
    assert lower.stat().st_dev == Path("/dev/shm").stat().st_dev
    assert os.statvfs(lower).f_flag & os.ST_RDONLY
""")
        with tempfile.TemporaryDirectory(dir="/dev/shm") as d:
            tmp = Path(d)
            flags = ("--tmpfs-inputs", tmp)
            (self.root / "expect-ram").touch()
            cold = self.cached(*flags)
            self.assertEqual(cold["input_storage"], "tmpfs")
            self.assertEqual(cold["cache_status"], "published")
            self.assertFalse(list(tmp.iterdir()))
            (self.root / "expect-ram").unlink()
            disk = self.cached()
            self.assertEqual(disk["input_storage"], "parent")
            self.assertEqual(disk["cache_status"], "hit")
            (self.root / "expect-ram").touch()
            hot = self.cached(*flags, "--batches", "2")
            self.assertEqual(hot["cache_key"], disk["cache_key"])
            self.assertEqual(hot["cache_status"], "hit")
            self.assertEqual((self.root / "cold").read_text().count("built"), 1)
            self.assertFalse(list(tmp.iterdir()))
            (self.src / "input").write_bytes(b"drift")
            failed = self.cache_run(*flags)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("source differs from Git", failed.stderr)
            self.assertFalse(list(tmp.iterdir()))

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_inputs_reject_invalid_or_conflicting_locations(self):
        (self.root / "cache").mkdir(mode=0o700)
        bad = self.root / "bad"
        bad.mkdir(mode=0o700)
        self.assertIn("expected tmpfs", self.cache_run("--tmpfs-inputs", bad).stderr)
        with tempfile.TemporaryDirectory(dir="/dev/shm") as d:
            tmp = Path(d)
            args = ("--tmpfs-inputs", tmp)
            self.assertNotEqual(self.cache_run(*args, "--casfs-parent", tmp).returncode, 0)
            self.assertIn("separate", self.cache_run(*args, src=tmp).stderr)
            tmp.chmod(0o755)
            self.assertIn("private directory", self.cache_run(*args).stderr)
            self.assertFalse(list(tmp.iterdir()))
        self.assertFalse((self.root / "cold").exists())

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_TINY_TMPFS") == "1",
                         "requires private tmpfs mounts")
    def test_tmpfs_input_enospc_leaves_disk_generation_untouched(self):
        (self.root / "cache").mkdir(mode=0o700)
        self.cached()
        folder = self.root / "tiny-src"
        folder.mkdir(mode=0o700)
        (self.src / "larger").write_bytes(b"x" * (2 << 20))
        self.git("add", "larger")
        larger = self.git("write-tree").strip()
        paths = self.root / "more"
        paths.write_text("input\nlarger\n")
        runner = r"""
set -eu
/usr/bin/mount -in -t tmpfs -o size=1M,mode=0700,nosuid,nodev tmpfs "$1"
pool=$1
shift
trap '/usr/bin/umount -in "$pool"' EXIT
status=0
"$@" || status=$?
[ -z "$(/usr/bin/ls -A "$pool")" ] || exit 91
exit "$status"
"""
        result = subprocess.run([
            "/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
            "--propagation", "private", "/bin/sh", "-c", runner, "tmpfs-test", folder,
            sys.executable, "-B", Path(__file__).with_name("build_view.py"),
            "--repo", self.src, "--tree", larger, "--source", self.src, "--paths", paths,
            "--parent", self.root, "--tmpfs-inputs", folder, "--artifact", "bin",
            "--workspaces", "1", "--tool", self.root / "tool", "--base-cache", self.root / "cache",
            "--cache-scope", "test-v1", "--", "/bin/false",
        ], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Errno 28", result.stderr)
        self.assertFalse(list(self.root.glob("scorpio-batch-*")))
        self.assertEqual(len(list((self.root / "cache").iterdir())), 1)
        self.assertEqual(self.cached()["cache_status"], "hit")
        self.assertFalse(os.path.ismount(folder))

    def run_tmpfs(self, extra, store=None):
        pool = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(pool.cleanup)
        tmp = Path(pool.name)
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
if sys.argv[2] == "after":
    import subprocess
    assert subprocess.check_output(["stat", "-f", "-c", "%T", home]).strip() == b"tmpfs"
    for point in (out, Path.cwd()):
        opts = subprocess.check_output(["findmnt", "-nro", "FS-OPTIONS", "-T", point], text=True)
        assert "upperdir=/dev/shm/" in opts and "workdir=/dev/shm/" in opts, opts
    inc = out / "debug/incremental"
    inc.mkdir(parents=True, exist_ok=True)
    state = inc / "previous"
    (log / ("prev" + index)).write_text(state.read_text() if state.exists() else "cold")
    state.write_text("private-" + index)
    if index == "1" and (log / "stop").exists():
        raise RuntimeError("consumer failed")
""")
        layers = tmp / "layers"
        layers.mkdir(mode=0o700)
        flags = ["--tmpfs-upper", tmp, "--tmpfs-min-free", "65536",
                 "--private-layers", layers, "--layer-profile", "test-v1",
                 "--workspace-id", "red", "--workspace-id", "blue",
                 "--incremental-dir", "debug/incremental", *extra]
        cold = self.cached(*flags)
        self.assertEqual(cold["cache_status"], "published")
        self.assertEqual((self.root / "prev0").read_text(), "cold")
        if store:
            from idle_layers import sweep
            for ready in layers.glob("*/ready"):
                os.utime(ready, (100, 100))
            self.assertEqual(sweep(layers, store, 120)["spilled"], 2)
        resumed = self.cached(*flags, "--batches", "2")
        if store:
            self.assertEqual([b["layers"]["disk_restored"] for b in resumed["batch_results"]], [2, 0])
        self.assertEqual(resumed["cache_status"], "hit")
        self.assertEqual(resumed["cache_key"], cold["cache_key"])
        for sample in resumed["batch_results"]:
            self.assertEqual(sample["layers"]["restored"], 2)
            self.assertGreater(sample["tmpfs"]["free_bytes"], 0)
        for i in ("0", "1"):
            self.assertEqual((self.root / ("prev" + i)).read_text(), "private-" + i)
        (self.root / "stop").touch()
        self.assertNotEqual(self.cache_run(*flags).returncode, 0)
        self.assertEqual(list(tmp.iterdir()), [layers])
        self.assertEqual((self.root / "cold").read_text().count("built"), 1)
        self.assertEqual((self.src / "input").read_bytes(), b"base")

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_idle_reactivation(self):
        store = self.root / "store"
        store.mkdir(mode=0o700)
        self.run_tmpfs(["--layer-store", store], store)

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_consumers_with_disk_base(self):
        self.run_tmpfs([])

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_METACOPY") == "1", "requires metacopy")
    def test_tmpfs_consumers_with_metacopy(self):
        self.run_tmpfs(["--metacopy"])

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires tmpfs")
    def test_tmpfs_rejects_wrong_mount_and_insufficient_space(self):
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "other").mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            if self.root.stat().st_dev != Path(tmp).stat().st_dev:
                bad = self.cache_run("--tmpfs-upper", self.root / "other")
                self.assertIn("expected tmpfs", bad.stderr)
                cross = self.cache_run("--tmpfs-upper", tmp, "--private-layers", self.root / "other")
                self.assertIn("tmpfs", cross.stderr)
            result = self.cache_run("--tmpfs-upper", tmp, "--tmpfs-min-free", str(1 << 60))
            self.assertIn("insufficient measured free", result.stderr)
            self.assertFalse(list(Path(tmp).iterdir()))
            self.assertFalse((self.root / "cold").exists())

    def test_private_incremental_follows_workspace_not_slot(self):
        (self.root / "cache").mkdir(mode=0o700)
        layers = self.root / "layers"
        layers.mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
if sys.argv[2] == "after":
    inc = out / "debug/incremental"
    inc.mkdir(parents=True, exist_ok=True)
    previous = inc / "private"
    (log / ("old-" + index)).write_text(previous.read_text() if previous.exists() else "-")
    previous.write_text(index)
    if (log / "fail-now").exists() and index == "1":
        raise RuntimeError("consumer failed")
""")

        def flags(a, b, profile="v1"):
            return ["--private-layers", layers, "--layer-profile", profile,
                    "--workspace-id", a, "--workspace-id", b, "--incremental-dir", "debug/incremental"]

        def run(a, b, profile="v1"):
            record = self.cached(*flags(a, b, profile))
            return record["batch_results"][0]["layers"]

        self.assertEqual(run("A", "B")["restored"], 0)
        saved = run("B", "A")
        self.assertEqual((saved["restored"], saved["saved"]), (2, 2))
        self.assertEqual((self.root / "old-0").read_text(), "1")
        self.assertEqual((self.root / "old-1").read_text(), "0")
        self.assertEqual(run("B", "C")["restored"], 1)
        self.assertEqual((self.root / "old-1").read_text(), "-")
        self.assertEqual(run("A", "B", "v2")["restored"], 0)
        (self.root / "fail-now").touch()
        self.assertNotEqual(self.cache_run(*flags("A", "B")).returncode, 0)
        (self.root / "fail-now").unlink()
        self.assertEqual(run("A", "B")["restored"], 0)
        batches = self.cached(*flags("A", "B"), "--batches", "2")["batch_results"]
        self.assertEqual([b["layers"]["restored"] for b in batches], [2, 2])
        self.assertNotEqual(self.cache_run(*flags("A", "A")).returncode, 0)
        self.assertNotEqual(self.cache_run(*flags("D", "E"), "--incremental-dir",
                                           "../incremental").returncode, 0)

    @unittest.skipUnless(os.environ.get("SCORPIO_TEST_METACOPY") == "1",
                         "opt in on a trusted host with noninteractive sudo")
    def test_metacopy_uses_the_existing_base_but_separate_history(self):
        (self.root / "cache").mkdir(mode=0o700)
        history = self.root / "history"
        history.mkdir(mode=0o700)
        first = self.cached("--history-dir", history)
        second = self.cached("--history-dir", history, "--metacopy")
        self.assertFalse(first["metacopy"])
        self.assertTrue(second["metacopy"])
        self.assertEqual(second["cache_status"], "hit")
        self.assertEqual(first["cache_key"], second["cache_key"])
        self.assertNotEqual(first["policy_key"], second["policy_key"])
        self.assertEqual((self.root / "cold").read_text(), "built\n")

    def test_successive_batches_reset_state_and_preserve_producer_identity(self):
        (self.root / "cache").mkdir(mode=0o700)
        history = self.root / "history"
        history.mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
if sys.argv[2] == "after" and "SCORPIO_VIEW_BATCH" in os.environ:
    batch = os.environ["SCORPIO_VIEW_BATCH"]
    assert (out / "bin").read_text() == index
    with (log / (batch + "-" + index)).open("x") as f:
        f.write(str(Path.cwd()))
""")
        first = self.cached("--history-dir", history)
        self.assertEqual(first["batches"], 1)
        many = self.cached("--batches", "3", "--verify-jobs", "4", "--history-dir", history)
        self.assertEqual(many["cache_status"], "hit")
        self.assertEqual(many["cache_key"], first["cache_key"])
        self.assertEqual(many["base_sha256"], first["base_sha256"])
        self.assertNotEqual(many["policy_key"], first["policy_key"])
        self.assertEqual(many["verify_jobs"], 4)
        self.assertEqual([x["batch"] for x in many["batch_results"]], [0, 1, 2])
        for result in many["batch_results"]:
            self.assertEqual(result["output_bytes"], many["base_bytes"] + result["private_bytes"])
        for batch in range(3):
            for i in range(2):
                path = (self.root / f"{batch}-{i}").read_text()
                self.assertEqual(path, (self.root / "0").read_text())
        self.assertEqual((self.root / "cold").read_text(), "built\n")
        self.assertFalse(list(self.root.glob("scorpio-batch-*")))

    def test_next_batch_never_starts_after_a_tool_changes(self):
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
if sys.argv[2] == "after":
    batch = os.environ["SCORPIO_VIEW_BATCH"]
    (log / ("seen-" + batch)).touch()
    if batch == "0" and index == "0":
        (log / "tool").write_text("drift")
""")
        result = self.cache_run("--batches", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tool changed during consumer build", result.stderr)
        self.assertFalse(result.stdout)
        self.assertTrue((self.root / "seen-0").exists())
        self.assertFalse((self.root / "seen-1").exists())
        self.assertFalse(list(self.root.glob("scorpio-batch-*")))

    def test_failed_batch_aborts_remaining_consumers_and_cleans_up(self):
        (self.root / "cache").mkdir(mode=0o700)
        (self.root / "driver.py").write_text(RECIPE + """
if sys.argv[2] == "after":
    batch = os.environ["SCORPIO_VIEW_BATCH"]
    (log / ("started-" + batch)).touch()
    if batch == "1":
        sys.exit(42)
""")
        for flags in [("--batches", "0"), ("--batches", "65"), ("--verify-jobs", "9")]:
            self.assertNotEqual(self.cache_run(*flags).returncode, 0)
        self.assertFalse((self.root / "cold").exists())
        result = self.cache_run("--batches", "3")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)
        self.assertTrue((self.root / "started-0").exists())
        self.assertTrue((self.root / "started-1").exists())
        self.assertFalse((self.root / "started-2").exists())
        self.assertFalse(list(self.root.glob("scorpio-batch-*")))

    def test_persistent_across_checkouts_and_widths(self):
        (self.root / "cache").mkdir(mode=0o700)
        first = self.cached()
        self.assertEqual(first["cache_status"], "published")
        cwd = (self.root / "0").read_text()
        other = self.root / "checkout"
        shutil.copytree(self.src, other)
        os.utime(other / "input", (1300000000, 1300000000))
        second = self.cached("--strategy", "auto", src=other, count=1)
        self.assertEqual((second["decision"], second["cache_status"]), ("cached_base", "hit"))
        self.assertEqual(first["cache_key"], second["cache_key"])
        self.assertEqual(first["base_sha256"], second["base_sha256"])
        self.assertEqual((self.root / "0").read_text(), cwd)
        self.assertEqual(second["output_bytes"], second["base_bytes"] + second["private_bytes"])
        self.assertEqual((self.root / "cold").read_text(), "built\n")
        self.assertEqual((other / "input").stat().st_mtime, 1300000000)
        (other / "input").write_bytes(b"evil")
        self.assertNotEqual(self.cache_run(src=other).returncode, 0)
        self.assertEqual(self.cached("--independent")["cache_status"], "disabled")

    def test_concurrent_cold_fill(self):
        from concurrent.futures import ThreadPoolExecutor

        (self.root / "cache").mkdir(mode=0o700)
        with ThreadPoolExecutor(max_workers=3) as pool:
            runs = list(pool.map(lambda _: self.cached(), range(3)))
        self.assertEqual(sorted(x["cache_status"] for x in runs), ["hit", "hit", "published"])
        self.assertEqual(len({x["base_sha256"] for x in runs}), 1)
        self.assertEqual((self.root / "cold").read_text(), "built\n")

    def test_cache_identity(self):
        (self.root / "cache").mkdir(mode=0o700)
        first = self.cached()
        variants = [self.cached(scope="other"), self.cached(command="new-command"),
                    self.cached(env=dict(os.environ, RUSTFLAGS="-C opt-level=1"))]
        (self.src / "extra").write_bytes(b"extra")
        self.git("add", "extra")
        tree = self.git("write-tree").strip()
        variants.append(self.cached(tree=tree))
        (self.root / "paths").write_text("input\nextra\n")
        variants.append(self.cached(tree=tree))
        (self.root / "paths").write_text("input\n")
        (self.root / "tool").write_bytes(b"new-tool")
        variants.append(self.cached())
        self.assertTrue(all(r["cache_status"] == "published" for r in variants))
        self.assertEqual(len({r["cache_key"] for r in [first, *variants]}), 7)

    def test_cache_fail_closed(self):
        cache = self.root / "cache"
        cache.mkdir(mode=0o700)
        for mode in ("fail", "drift"):
            self.assertNotEqual(self.cache_run(command=mode).returncode, 0)
            self.assertFalse(any(cache.glob("*/generation")))
        result = self.cached()
        folder = cache / result["cache_key"] / "generation"
        path = folder / "base/bin"
        st = path.stat()
        path.write_bytes(b"tampered")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(self.cache_run().returncode, 0)
        (folder / "manifest.json").write_text("{}")
        self.assertNotEqual(self.cache_run().returncode, 0)
        cache.chmod(0o755)
        self.assertNotEqual(self.cache_run().returncode, 0)

    def test_cache_slot_symlink_rejected(self):
        cache = self.root / "cache"
        cache.mkdir(mode=0o700)
        result = self.cached()
        slot = cache / result["cache_key"]
        slot.rename(cache / "other")
        slot.symlink_to("other", target_is_directory=True)
        self.assertNotEqual(self.cache_run().returncode, 0)

    def test_warm_cost_does_not_train_cold_policy(self):
        (self.root / "cache").mkdir(mode=0o700)
        history = self.root / "history"
        history.mkdir(mode=0o700)
        first = self.cached("--history-dir", history)
        path = history / (first["policy_key"] + ".json")
        original = path.read_bytes()
        second = self.cached("--history-dir", history)
        self.assertEqual(second["history_status"], "skipped_hit")
        self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("rustc"), "needs Rust")
    def test_cargo_reopens_fresh_in_another_git_worktree(self):
        cache = self.root / "cache"
        cache.mkdir(mode=0o700)
        (self.src / "Cargo.toml").write_text(
            '[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n')
        (self.src / "src").mkdir()
        (self.src / "src/main.rs").write_text('fn main() { println!("base"); }\n')
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.src, check=True)
        self.git("add", "Cargo.toml", "Cargo.lock", "src/main.rs")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "fixture")
        self.tree = self.git("rev-parse", "HEAD^{tree}").strip()
        (self.root / "paths").write_text("Cargo.toml\nCargo.lock\nsrc/main.rs\n")
        hook = self.root / "edit.py"
        hook.write_text("""
import os
from pathlib import Path
import subprocess

tool = Path(os.environ["CARGO_TARGET_DIR"]) / "debug/probe"
assert subprocess.check_output([tool]).strip() == b"base"
for i in range(3):
    text = os.environ["SCORPIO_VIEW_INDEX"] + "-" + str(i)
    Path("src/main.rs").write_text('fn main() { println!("' + text + '"); }')
    subprocess.run(["cargo", "build", "--offline", "--locked", "-q"], check=True)
    assert subprocess.check_output([tool]).decode().strip() == text
""")

        def build(src, n):
            result = subprocess.run([
                sys.executable, "-B", Path(__file__).with_name("build_view.py"),
                "--source", src, "--repo", self.src, "--tree", self.tree,
                "--paths", self.root / "paths", "--parent", self.root,
                "--workspaces", str(n), "--artifact", "debug/probe",
                "--tool", shutil.which("rustc"), "--tool", shutil.which("cargo"),
                "--base-cache", cache, "--cache-scope", "probe",
                "--after", shlex.join([sys.executable, str(hook)]),
                "--", "cargo", "build", "--locked", "--offline", "--message-format=json",
            ], capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stderr)
            fresh = [json.loads(line)["fresh"] for line in result.stderr.splitlines()
                     if line.startswith('{"reason":"compiler-artifact"')]
            return json.loads(result.stdout)["cache_status"], fresh

        self.assertEqual(build(self.src, 1), ("published", [False, True]))
        checkout = self.root / "new-worktree"
        self.git("worktree", "add", "-q", "--detach", str(checkout), "HEAD")
        self.assertEqual(build(checkout, 2), ("hit", [True, True]))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("-C", str(checkout), "status", "--porcelain"), "")
