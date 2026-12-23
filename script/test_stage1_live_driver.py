"""Failure and ordering checks for the optional live driver mode."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import stage1_live_driver as driver
from stage1_observation import Observation, driver_events, HEADER, CLOSE_WRITE, metadata


class DurableLast(unittest.TestCase):
    def test_copy_validate_then_publish_with_no_alias(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = root / "libtest.so"
            raw.write_bytes(b"active")
            digest = hashlib.sha256(b"active").hexdigest()
            target = root / "driver"
            with self.assertRaisesRegex(ValueError, "export mismatch"):
                driver.export(raw, target, "0" * 64)
            self.assertFalse(target.exists())
            self.assertEqual(driver.export(raw, target, digest), 6)
            checkpoint = target / raw.name
            self.assertNotEqual(checkpoint.stat().st_ino, raw.stat().st_ino)
            self.assertEqual(checkpoint.stat().st_mode & 0o222, 0)
            raw.write_bytes(b"changed")
            self.assertEqual(checkpoint.read_bytes(), b"active")
            with self.assertRaises(ValueError):
                driver.export(raw, target, digest)
            self.assertEqual(checkpoint.read_bytes(), b"active")

    def test_fsync_failure_does_not_publish(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = root / "libtest.so"
            raw.write_bytes(b"active")
            with patch.object(driver.os, "fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    driver.export(raw, root / "driver", "not reached")
            self.assertEqual(list(root.iterdir()), [raw])

    def test_rejecting_attach_leaves_no_partial_root(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "cell/buck-out"
            out.mkdir(parents=True)
            place = out / driver.ISOLATION
            with (
                patch.object(driver, "target", return_value=place),
                patch.object(driver.os, "geteuid", return_value=1000),
                patch.object(driver, "available_memory", return_value=10**10),
                patch.object(driver.LiveDriver, "_attach", side_effect=OSError("refused")),
                patch("pathlib.Path.read_text", return_value=""),
            ):
                with self.assertRaises(OSError):
                    driver.LiveDriver(root, 1536, "different")
                self.assertFalse(place.exists())
                place.mkdir()
                with self.assertRaises(FileExistsError):
                    driver.LiveDriver(root, 1536, "different")
                self.assertTrue(place.is_dir())

    def test_cross_scope_and_mount_refusal(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "cell/buck-out"
            target.mkdir(parents=True)
            self.assertEqual(driver.target(root), target / driver.ISOLATION)
            with self.assertRaises(ValueError):
                driver.LiveDriver(root, 1536, None)
            with self.assertRaises(ValueError):
                driver.LiveDriver(root, 8192, "invalid")
            (root / "alias").symlink_to(root)
            with self.assertRaises(ValueError):
                driver.target(root / "alias")
            root.chmod(0o755)
            with self.assertRaises(ValueError):
                driver.target(root)


def sample(log):
    sample = [dict(runner="driver")]
    for target in ("fresh", "rustc_driver"):
        sample.append(
            dict(reason="compiler-artifact", target={"name": target}, fresh=target == "fresh")
        )
    log.write_text("".join(json.dumps(r) + "\n" for r in sample))


class Overlap(unittest.TestCase):
    def test_only_completed_distinct_runner(self):
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "8"
            sample(log)
            self.assertEqual(metadata(log), (["rustc_driver"], ["fresh"]))
            for text in ["", "not json", '{"runner":1}', '{"runner":"driver"}\n{}']:
                log.write_text(text)
                self.assertIsNone(metadata(log))
        data = HEADER.pack(1, CLOSE_WRITE, 0, 4)
        self.assertEqual(list(driver_events(data + b"128\0" + data + b"abc\0")), ["128"])
        self.assertEqual(list(driver_events(data + b"12")), [])

    def test_matching_log_and_divergence(self):
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            done = threading.Event()
            index = Mock()
            index.finish.side_effect = lambda *args: (done.set(), args)[1]
            with Observation(Path(tmp), index, pool) as watch:
                sample(Path(tmp) / "734")
                if watch.future is None:
                    self.skipTest("inotify not available")
                self.assertTrue(done.wait(2))
            self.assertEqual(
                watch.finish(["rustc_driver"], ["fresh"], True),
                (["rustc_driver"], ["fresh"], True),
            )
            index.finish.assert_called_once()
            for wrong in (
                ([], ["fresh"], True),
                (["rustc_driver"], [], True),
                (["rustc_driver"], ["fresh"], False),
            ):
                with self.assertRaises(ValueError):
                    watch.finish(*wrong)

    def test_no_event_reconciles_synchronously(self):
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            index = Mock()
            with Observation(Path(tmp), index, pool) as watch:
                (Path(tmp) / "42").write_text("bad")
            watch.finish([], [], False)
            index.finish.assert_called_once_with([], [], False)

    def test_caller_error_with_no_log_does_not_hang(self):
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            with self.assertRaises(RuntimeError):
                with Observation(Path(tmp), Mock(), pool):
                    raise RuntimeError("canceled")
