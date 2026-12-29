import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from stage1_checkout import IndexLayout, command, parallel


class LayoutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        env = mock.patch.dict(
            os.environ,
            dict(HOME=str(root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull),
        )
        env.start()
        self.addCleanup(env.stop)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        for i in range(164):
            (self.repo / f"f{i}").write_text("seed")
        for k in range(3):
            (self.repo / "f1").write_text(str(k))
            command(self.repo, "add", ".")
            command(
                self.repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-q",
                "-m",
                str(k),
            )
        self.paths = [root / "a", root / "b"]
        for path in self.paths:
            command(self.repo, "worktree", "add", "--detach", "-q", str(path), "HEAD~2")
        self.repo_cfg = (self.repo / ".git/config").read_bytes()

    def test_different_edits_stay_private_after_checkout_and_reopen(self):
        layout = IndexLayout(self.paths, "split", first=True)
        initial = layout.measure()
        layout.initialize()
        for rev in ("HEAD~1", "HEAD"):
            target = command(self.repo, "rev-parse", rev)
            parallel(lambda p: command(p, "checkout", "-q", "--detach", target), self.paths)
            for j, p in enumerate(self.paths):
                command(p, "diff-files", "--quiet")
                self.assertEqual(
                    command(p, "write-tree"), command(self.repo, "rev-parse", rev + "^{tree}")
                )
                (p / "f2").write_text(str(j))
                command(p, "add", "f2")
            self.assertEqual([command(p, "show", ":f2") for p in self.paths], ["0", "1"])
            for p in self.paths:
                command(p, "restore", "--source=HEAD", "--staged", "--worktree", "f2")
        reopened = IndexLayout(self.paths, "split", first=False)
        reopened.verify()
        result = reopened.measure()
        self.assertGreater(result["shared"], 0)
        self.assertGreaterEqual(result["files"], 2)
        self.assertEqual(initial["shared"], 0)
        self.assertEqual(self.repo_cfg, (self.repo / ".git/config").read_bytes())

    def test_rejects_ambiguous_or_redirected_writes_before_setup(self):
        for paths in [[self.repo], self.paths + self.paths]:
            with self.assertRaises(ValueError):
                IndexLayout(paths, "split", first=True)
        with (
            mock.patch.dict(os.environ, {"GIT_INDEX_FILE": "/tmp/no-index"}),
            self.assertRaises(ValueError),
        ):
            IndexLayout(self.paths, "split", first=True)
        with self.assertRaises(ValueError):
            IndexLayout(self.paths, "split", first=False)
        self.assertFalse(
            any(command(p, "rev-parse", "--shared-index-path") for p in self.paths)
        )

    def test_stock_and_incompatible_options(self):
        layout = IndexLayout(self.paths, "full", first=True)
        layout.initialize()
        self.assertEqual(layout.measure()["files"], 0)
        self.assertGreater(layout.measure()["index"], 0)
        IndexLayout(self.paths, "split", first=True).initialize()
        with self.assertRaises(ValueError):
            IndexLayout(self.paths, "full", first=False)
        with self.assertRaises(ValueError):
            IndexLayout(self.paths, "auto", first=True)
