"""Offline checks for the file-history workload and its probe sequence."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from bench_stage1_history import DRIVER, MAIN, capture, edit, history, make_batch

DATA = Path(__file__).with_name("fixtures") / "stage1-history.json"


class HistoryTests(unittest.TestCase):
    def test_pinned_workload(self):
        self.assertEqual(hashlib.sha256(DATA.read_bytes()).hexdigest(),
                         "345aefdef965b36346fd72f8b5832396952a278ae9da52ed37f30bbc09e3d941")
        blobs, rows = history(DATA)
        self.assertEqual(sum(e["path"] == DRIVER for e in rows), 8)
        self.assertEqual(sum(e["path"] == MAIN for e in rows), 12)
        self.assertEqual(len({e["driver"] for e in rows}), 7)
        self.assertEqual(len({(e["main"], e["driver"]) for e in rows}), 17)
        for row in rows:
            jobs = [edit(blobs, row, i) for i in range(16)]
            self.assertEqual(len({v["leaf"] for v in jobs}), 16)
            self.assertEqual(len({v["common"][DRIVER] for v in jobs}), 1)
        for phase in range(4):
            dense = make_batch(blobs, rows, 2, phase, 1)
            sparse = make_batch(blobs, rows, 2, phase, 5)
            self.assertEqual(dense[::2], dense[1::2])
            self.assertEqual(dense[::2], sparse[:5])
            self.assertEqual(sparse[-1], sparse[-2])

    def test_reject_changed_blob_and_reordered_history(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "trial"
            data = json.loads(DATA.read_bytes())
            data["events"].reverse()
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "ordered"):
                history(path)
            data["events"].reverse()
            data["blobs"][data["startDriver"]] += " "
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "blob"):
                history(path)

    def test_select_from_full_git_history(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)

            def git(*args, tick=0):
                subprocess.run(["git", "-C", path, "-c", "user.name=Fixture",
                                "-c", "user.email=fixture@example.invalid",
                                "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
                                *args], check=True, capture_output=True,
                               env=dict(os.environ, GIT_COMMITTER_DATE=f"{1700000000 + tick} +0000"))

            git("init", "--object-format=sha1")
            for name in (MAIN, DRIVER):
                (path / name).parent.mkdir(parents=True)
                (path / name).write_text("seed")
            git("add", "--", MAIN, DRIVER)
            git("commit", "-m", "seed")
            for i in range(21):
                name = MAIN if i % 2 == 0 else DRIVER
                (path / name).write_text(f"edit {i}")
                git("commit", "-m", f"revision {i}", "--", name, tick=i+1)
            data = capture(path, "HEAD")
            bundle = path / "history.json"
            bundle.write_text(json.dumps(data))
            blobs, rows = history(bundle)
            self.assertEqual(len(rows), 20)
            self.assertIn("edit 20", blobs.values())
