"""Deterministic pressure signals and the shared archive byte budget."""
from argparse import Namespace
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import memory_pressure
from write_budget import ArchiveWriter, WriteBudget


def policy():
    return memory_pressure.Pressure(Namespace(
        memory_low_percent=70, memory_high_percent=85,
        pool_low_percent=55, pool_high_percent=80))


class Signals(unittest.TestCase):
    def test_hysteresis_across_signals(self):
        p = policy()
        self.assertFalse(p.update(dict(host=84, cgroup=None, pool=79)))
        self.assertTrue(p.update(dict(host=60, cgroup=85, pool=45)))
        self.assertTrue(p.update(dict(host=60, cgroup=50, pool=60)))
        self.assertFalse(p.update(dict(host=60, cgroup=70, pool=55)))
        self.assertTrue(p.update(dict(host=85, cgroup=None, pool=None)))
        self.assertFalse(p.update(dict(host=10, cgroup=None, pool=None)))
        self.assertTrue(p.update(dict(host=5, cgroup=50, pool=82)))

    def test_nested_memory_limits_and_inactive_cache(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            parent = root / "parent"
            leaf = parent / "leaf"
            leaf.mkdir(parents=True)
            for folder, high, limit, used in [(parent, 100, 200, 102), (leaf, "max", 50, 40)]:
                for name, v in [("high", high), ("max", limit), ("current", used),
                                ("stat", "shmem 30\ninactive_file 12\n")]:
                    (folder / ("memory." + name)).write_text(str(v))
            member = root / "membership"
            member.write_text("0::/parent/leaf\n")
            self.assertEqual(memory_pressure.group_used(root, member), 90)
            (parent / "memory.high").write_text("max")
            self.assertEqual(memory_pressure.group_used(root, member), 56)
            member.write_text("1:memory:/old\n")
            self.assertIsNone(memory_pressure.group_used(root, member))

    def test_bad_thresholds_and_no_size_pool(self):
        with self.assertRaises(ValueError):
            memory_pressure.Pressure(Namespace(memory_high_percent=80, memory_low_percent=80,
                                               pool_low_percent=10, pool_high_percent=50))
        with patch("memory_pressure.os.statvfs", return_value=Namespace(f_blocks=0)):
            self.assertIsNone(memory_pressure.sample(Path("/"))["pool"])


class Budget(unittest.TestCase):
    def test_chunking_across_streams_and_no_saved_burst(self):
        now = [0.0]
        rate = 1 << 20
        def sleep(dt):
            now[0] += dt

        budget = WriteBudget(1, clock=lambda: now[0], sleep=sleep)
        a, b = io.BytesIO(), io.BytesIO()
        data = bytes(rate)
        self.assertEqual(ArchiveWriter(a, budget).write(data), rate)
        self.assertEqual(ArchiveWriter(b, budget).write(data), rate)
        self.assertEqual(a.getvalue(), data)
        self.assertEqual(budget.written, rate * 2)
        self.assertAlmostEqual(now[0], 2 - 65536/rate)
        now[0] += 123
        start = now[0]
        budget.write(b, data)
        self.assertAlmostEqual(now[0] - start, 1 - 65536/rate)

    def test_reject_invalid_rates_and_short_writes(self):
        for value in (float("nan"), float("inf"), -1, 0):
            with self.assertRaises(ValueError):
                WriteBudget(value)
        class Broken:
            def write(self, data):
                return 0
        with self.assertRaises(OSError):
            WriteBudget(5).write(Broken(), b"x")
