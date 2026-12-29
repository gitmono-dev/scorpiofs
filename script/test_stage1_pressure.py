"""Offline probes for the optional source-layout pressure report."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from stage1_pressure import COUNTERS, IO, LEVELS, STEPS, Pressure, diff, select


class PressureTests(unittest.TestCase):
    def test_intervals_and_late_service_start(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            pid = path / "103"
            pid.mkdir()
            probe = Pressure(path / "vmstat")
            for i, step in enumerate(STEPS):
                probe.vmstat.write_text(
                    "".join(f"{k} {30 + i}\n" for k in COUNTERS)
                    + "".join(f"{k} {10 - i}\n" for k in LEVELS)
                )
                (pid / "io").write_text("".join(f"{k}: {i * 8}\n" for k in IO))
                probe.capture(step, {"source": pid})
            result = probe.finish()
            self.assertEqual(result["levels"]["commands"]["nr_shmem"], 7)
            phases = result["phases"]
            self.assertEqual(phases["total"]["guest"]["workingset_refault_file"], 4)
            self.assertEqual(phases["commands"]["services"]["source"]["read_bytes"], 8)
            self.assertFalse(phases["worktrees"]["services"])
            self.assertFalse(phases["total"]["services"])
            probe.marks["commands"]["services"]["source"]["pid"] += 1
            with self.assertRaisesRegex(ValueError, "changed service"):
                probe.finish()

    def test_inaccessible_per_process_counters_are_missing_not_zero(self):
        from report_stage1_storage import pressure_metrics

        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            pid = base / "12"
            pid.mkdir()
            probe = Pressure(base / "vmstat")

            def blocked(path, names):
                if path.name == "io":
                    raise PermissionError("not traceable")
                return select(path, names)

            with patch("stage1_pressure.select", side_effect=blocked):
                for i, step in enumerate(STEPS):
                    probe.vmstat.write_text("".join(f"{k} {i}\n" for k in (*COUNTERS, *LEVELS)))
                    probe.capture(step, {"layerfs": pid})
            result = pressure_metrics({"pressure": probe.finish()}, "layerfs")
            self.assertEqual(result["total_pgmajfault"], 4)
            self.assertEqual(result["service_io_available"], 0)
            self.assertEqual(result["service_write_bytes"], "")

    def test_missing_duplicate_counter_and_reset_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "vmstat"
            file.write_text("pgfault 20\n")
            with self.assertRaisesRegex(ValueError, "missing"):
                select(file, COUNTERS)
            file.write_text("pgmajfault 1\npgmajfault 2\n")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                select(file, COUNTERS)
        with self.assertRaisesRegex(ValueError, "reset"):
            diff(dict(pgmajfault=2), dict(pgmajfault=1))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            diff(dict(a=2), dict(b=2))


class StorageTests(unittest.TestCase):
    def test_counterbalanced_plan_separates_index_workers_and_hint_modes(self):
        from bench_stage1_storage_plan import plan

        groups = plan()["groups"]
        self.assertEqual([len(g) for g in groups], [7, 7, 3, 3, 2, 2])
        for forward, back in zip(groups[::2], groups[1::2]):

            def tags(group):
                return [r["case"][0].rstrip("123456") for r in group]

            self.assertEqual(tags(forward), tags(back)[::-1])
        for i, group in enumerate(groups):
            for item in group:
                self.assertEqual(
                    item["case"][1:-1],
                    ["buck2", "2048", "fastseed", "novel", "split", "drain", "no", "exact"],
                )
                self.assertEqual(item["workers"], 16 if i >= 4 else 4)
                self.assertEqual("--async-hints" in item["flags"], item["deferred"])
                self.assertEqual(
                    item["case"][-1], "layerfs" if item["binary"] == "layer" else "scorpio"
                )

    def test_storage_report_rejects_counter_and_request_inconsistency(self):
        from report_stage1_storage import pressure_metrics

        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            proc = base / "43"
            proc.mkdir()
            probe = Pressure(base / "vmstat")
            for i, step in enumerate(STEPS):
                probe.vmstat.write_text("".join(f"{k} {i}\n" for k in COUNTERS + LEVELS))
                (proc / "io").write_text("".join(f"{k}: {i * 2}\n" for k in IO))
                probe.capture(step, {"source": proc, "scorpio": proc})
            src = dict(
                objects=5,
                object_items=5,
                freq={"2": 1, "3": 1},
                unique_objects=2,
                unique_bytes=2,
                chunk=0,
                meta=1,
                content_bytes=5,
            )
            report = dict(
                pressure=probe.finish(), mst_ready=dict(source=src), mst_final=dict(source=src)
            )
            metrics = pressure_metrics(report, "scorpio")
            self.assertEqual(metrics["commands_pgmajfault"], 1)
            self.assertEqual(metrics["service_read_bytes"], 2)
            self.assertEqual(metrics["mst_ready_sixteen"], 0)
            src["object_items"] = 4
            with self.assertRaisesRegex(ValueError, "MST/2"):
                pressure_metrics(report, "scorpio")
            report["pressure"]["phases"]["total"]["guest"]["pgmajfault"] += 1
            with self.assertRaisesRegex(ValueError, "reconcile"):
                pressure_metrics(report, "scorpio")
