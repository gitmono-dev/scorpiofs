"""The stage1 report must count successful execs, complete units and disjoint time."""

from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from collect_compiler_reuse import cargo_files, declared_units, write
from report_stage1_time import segments, stats
from trace_stage1_compiler import launches


class CompilerCalls(unittest.TestCase):
    def test_success_only_and_interleaved_lines(self):
        transcript = StringIO(
            '14 12:34:01.000001 execve("/absent", ["arg = 0 ", "x"], 0x0) = -1 ENOENT\n'
            '19 12:34:01.001002 execve("/compiler", ["--crate-name", "x"], 0x1 <unfinished ...>\n'
            '18 12:34:01.002003 execve("/cargo", [], 0x2) = 0\n'
            "19 12:34:01.002108 <... execve resumed>) = 0\n"
        )
        self.assertEqual([path for path, _ in launches(transcript)], ["/cargo", "/compiler"])

    def test_unfinished_launch_is_not_evidence(self):
        for sample in (
            '1 execve("/compiler", [] <unfinished ...>\n',
            "2 <... execve resumed>) = 0\n",
            '3 execve("/truncated"... ) = 0\n',
        ):
            with self.assertRaises(ValueError):
                list(launches(StringIO(sample)))


class ClockTests(unittest.TestCase):
    def test_post_is_part_of_verification(self):
        output = segments(dict(wall=20, checkout=4, build=10, verify=5, post_s=2))
        self.assertEqual(output["verification"], 3)
        self.assertEqual(sum(output[k] for k in output if k != "wall"), 20)

    def test_overlapping_timers_are_rejected(self):
        with self.assertRaises(ValueError):
            segments(dict(wall=10, checkout=1, build=5, verify=3, post_s=5))
        with self.assertRaises(ValueError):
            segments(dict(wall=10, checkout=2, build=9, verify=1))

    def test_no_percentage_from_empty_base(self):
        self.assertNotIn("pct", stats([1, 0], [2, 3]))
        with self.assertRaises(ValueError):
            stats([5], [5, 6])


class CargoRecords(unittest.TestCase):
    def test_ambiguous_event_order_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root)
            logs = p / "cell/logs"
            logs.mkdir(parents=True)
            for name in ("001", "002"):
                path = logs / name
                path.write_text(
                    '{"runner":"driver"}\n{"target":{"name":"x"},"fresh":true,"reason":"compiler-artifact"}\n'
                )
                os.utime(path, ns=(1_000_000_000, 1_000_000_000))
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                list(cargo_files(p))
            os.utime(logs / "002", ns=(5_000_000_000, 5_000_000_000))
            self.assertEqual(list(cargo_files(p)), [[("x", True)], [("x", True)]])

    def test_scope_declared_edges_to_active_targets(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "units.json"

            def unit(name, children):
                return dict(
                    target=dict(name=name, src_path=f"/src/compiler/{name}/lib.rs"),
                    dependencies=[dict(index=i) for i in children],
                )

            path.write_text(
                json.dumps(dict(units=[unit("a", [1, 2]), unit("b", []), unit("external", [])]))
            )
            graph = dict(nodes={name: dict(package=f"compiler/{name}") for name in ("a", "b")})
            exported = declared_units(path, graph)
            self.assertEqual(exported["edges"], {"a": ["b"], "b": []})
            self.assertNotIn("/src/", json.dumps(exported))

    def test_report_does_not_export_absolute_home_paths(self):
        with ZipFile(BytesIO(), "w") as archive:
            with self.assertRaisesRegex(ValueError, "sensitive"):
                write(archive, "case.json", dict(path="/home/test/target"))
            self.assertEqual(archive.namelist(), [])
