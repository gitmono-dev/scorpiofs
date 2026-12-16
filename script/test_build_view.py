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

    def invoke(self, mode="normal", independent=False):
        command = [sys.executable, str(self.root / "driver.py"), str(self.root)]
        result = subprocess.run([
            sys.executable, "-B", Path(__file__).with_name("build_view.py"),
            "--source", self.src, "--repo", self.src, "--tree", self.tree,
            "--paths", self.root / "paths", "--parent", self.root,
            "--tool", self.root / "tool", "--artifact", "bin", "--workspaces", "4",
            "--after", shlex.join(command + ["after"]),
            *(["--independent"] if independent else []), "--", *command, "build", mode,
        ], text=True, capture_output=True, timeout=30)
        self.assertEqual(list(self.root.glob("scorpio-batch-*")), [])
        self.assertEqual((self.src / "input").read_bytes(), b"base")
        return result

    def check_success(self, independent):
        result = self.invoke(independent=independent)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(row["base_sha256"] is None, independent)
        self.assertGreater(row["output_bytes"], 0)
        self.assertLessEqual(row["stage_s"], row["prepare_s"])
        self.assertEqual((self.root / "cold").read_text().count("built"), 4 if independent else 1)
        self.assertEqual(len({(self.root / str(i)).read_text() for i in range(4)}), 1)

    def test_single_producer_and_private_writes(self):
        self.check_success(False)

    def test_independent_control(self):
        self.check_success(True)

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
