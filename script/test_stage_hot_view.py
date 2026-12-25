import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from stage_hot_view import checked_file, stage


class HotViewTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base = Path(d.name)
        self.src = self.base / "src"
        self.out = self.base / "out"
        self.out.mkdir()
        (self.src / "lib").mkdir(parents=True)
        self.file = self.src / "lib/main.rs"
        self.file.write_bytes(b"fn main() {}\n")
        os.utime(self.file, ns=(101000000000, 101001234567))
        (self.src / "link").symlink_to("lib/main.rs")
        self.git("init", "--quiet", "--object-format=sha1")
        self.git("add", ".")
        self.tree = self.git("write-tree").decode().strip()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.src, *args])

    def run_stage(self, *files, **kwargs):
        return stage(self.src, self.src, self.tree, files, self.out, **kwargs)

    def test_verified_bytes_mtime_and_physical_isolation(self):
        result = self.run_stage("lib/main.rs", "lib/main.rs")
        self.assertEqual(result["files"], 1)
        copied = Path(result["views"][0]) / "lib/main.rs"
        self.assertEqual(self.file.read_bytes(), copied.read_bytes())
        self.assertEqual(self.file.stat().st_mtime_ns, copied.stat().st_mtime_ns)
        self.assertNotEqual(self.file.stat().st_ino, copied.stat().st_ino)
        copied.write_bytes(b"private")
        self.assertEqual(self.file.read_bytes(), b"fn main() {}\n")

    def test_same_size_and_time_different_content_fails(self):
        old = self.file.stat()
        self.file.write_bytes(b"fn ffff() {}\n")
        os.utime(self.file, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(old.st_size, self.file.stat().st_size)
        with self.assertRaises(ValueError):
            self.run_stage("lib/main.rs")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_mode_mismatch_and_partial_failure(self):
        with self.assertRaises(ValueError):
            self.run_stage("lib/main.rs", "zzz_missing")
        self.file.chmod(0o755)
        with self.assertRaises(ValueError):
            self.run_stage("lib/main.rs")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_capabilities_and_budget(self):
        for kwargs in ({"forks": 1}, {"budget": 1}, {"forks": 65}):
            with self.assertRaises(ValueError):
                self.run_stage("lib/main.rs", **kwargs)
        with self.assertRaises(ValueError):
            stage(self.src, self.src, self.tree, ["lib/main.rs"], self.src)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_symlink_and_untrusted_component(self):
        with self.assertRaises(ValueError):
            self.run_stage("link")
        for path in ["../bad", "lib/./main.rs", "//etc", "lib/.git", "lib//main.rs"]:
            with self.assertRaises(ValueError):
                checked_file(self.src, path, 16)
        (self.src / "lib").rename(self.src / "hidden")
        (self.src / "lib").symlink_to("hidden")
        with self.assertRaises(OSError):
            self.run_stage("lib/main.rs")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_cli_reads_the_selected_tree(self):
        (self.base / "list").write_bytes(b"lib/main.rs\n")
        out = subprocess.check_output([
            sys.executable, Path(__file__).with_name("stage_hot_view.py"),
            "--source", self.src, "--repo", self.src, "--tree", self.tree,
            "--paths", self.base / "list", "--parent", self.out,
        ])
        result = json.loads(out)
        self.assertEqual(result["git_tree"], self.tree)
        self.assertEqual(result["logical_bytes"], self.file.stat().st_size)

    def test_parallel_staging_and_aggregate_limit(self):
        names = [f"lib/unit-{n}.rs" for n in range(20)]
        for name in names:
            (self.src / name).write_bytes(b"four")
        self.git("add", ".")
        self.tree = self.git("write-tree").decode().strip()
        for jobs in (0, 17):
            with self.assertRaises(ValueError):
                self.run_stage(*names, jobs=jobs)
        with self.assertRaisesRegex(ValueError, "aggregate"):
            self.run_stage(*names, jobs=8, budget=79)
        self.assertEqual(list(self.out.iterdir()), [])
        result = self.run_stage(*names, names[-1], jobs=8, budget=80)
        self.assertEqual((result["files"], result["logical_bytes"]), (20, 80))
        for name in names:
            target = Path(result["views"][0]) / name
            self.assertEqual(target.read_bytes(), b"four")
            self.assertEqual(target.stat().st_mtime_ns, (self.src / name).stat().st_mtime_ns)
        (self.src / names[-1]).write_bytes(b"oops")
        with self.assertRaisesRegex(ValueError, "differs from Git"):
            self.run_stage(*names, jobs=8)
        self.assertEqual(list(self.out.iterdir()), [Path(result["root"])])

    def test_wide_directory_reuses_pinned_parent_and_rejects_late_symlink(self):
        from unittest.mock import patch
        import stage_hot_view as hot

        names = [f"lib/{n:03}.rs" for n in range(35)]
        for name in names:
            (self.src / name).write_bytes(b"abc")
        self.git("add", ".")
        self.tree = self.git("write-tree").decode().strip()
        with patch.object(hot, "_parent_fd", wraps=hot._parent_fd) as opened:
            result = self.run_stage(*names, jobs=4, budget=105)
        self.assertEqual(result["files"], len(names))
        self.assertGreater(opened.call_count, 1)
        self.assertLess(opened.call_count, len(names))
        last = self.src / names[-1]
        last.unlink()
        last.symlink_to(Path(names[0]).name)
        with self.assertRaises(OSError):
            self.run_stage(*names, jobs=4)
        self.assertEqual(list(self.out.iterdir()), [Path(result["root"])])

    def test_sha256_repository(self):
        other = self.base / "other"
        subprocess.run(["git", "init", "--quiet", "--object-format=sha256", other], check=True)
        (other / "a").write_bytes(b"test")
        subprocess.run(["git", "-C", other, "add", "a"], check=True)
        tree = subprocess.check_output(["git", "-C", other, "write-tree"]).decode().strip()
        result = stage(other, other, tree, ["a"], self.out)
        self.assertEqual(result["algorithm"], "sha256")
        self.assertEqual(result["logical_bytes"], 4)


if __name__ == "__main__":
    unittest.main()
