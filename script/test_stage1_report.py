"""Tests for compiler accounting and matched analysis."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from stage1_exec_trace import trace_count

from report_stage1_public import (
    COST,
    LAT,
    analysis,
    combine,
    conserve,
    delta,
    details,
    execution,
    filesystem,
    frozen_inputs,
    check_pin,
    grouped,
    paired,
    validate_points,
)


def row():
    return dict(
        i=1,
        crates=["root", "b"],
        dirty=["root", "consumer"],
        public_restored=["b", "c", "rustc_driver"],
        producer="buck2",
        events=[
            {"event": "screen", "compiles": 16, "analysis": 2},
            {"event": "bridge", "status": "executed"},
            *[
                dict(event="buck_public", name=n, cache=k)
                for n, k in [
                    ("root", "published"),
                    ("b", "restored"),
                    ("consumer", "published"),
                    ("c", "restored"),
                    ("rustc_driver", "restored"),
                ]
            ],
        ],
        files=4,
        wall=3.5,
        synced=3.6,
        build=2,
        checkout=1,
        verify=0.5,
        io=[20, 30],
        mem=[10],
        anon=3,
        activity={"cpu_us": 1200},
    )


def block(variant, number, wave, cost):
    return dict(
        variant=variant,
        block=number,
        identity=wave,
        wave=wave,
        public_identity="same",
        **{k: cost for k in [*COST, *["edits_" + k for k in LAT], "wall", "restored"]},
    )


class Counts(unittest.TestCase):
    def test_codegen_members_use_content_and_multiplicity(self):
        from report_stage1_objects import candidate

        a = dict(members={"x.rcgu.o": (42, "f" * 64)}, rmeta="old", archive="old")
        b = dict(
            members={
                "y.rcgu.o": (42, "f" * 64),
                "z.rcgu.o": (42, "f" * 64),
                "other": (7, "b" * 64),
            },
            rmeta="new",
            archive="new",
        )
        result = candidate(a, b)
        self.assertEqual(result["same_metadata"], 0)
        self.assertEqual(result["same_sequence"], 0)
        self.assertEqual((result["objects"], result["equal_objects"]), (2, 1))
        self.assertEqual((result["bytes"], result["equal_bytes"]), (84, 42))
        self.assertEqual(candidate(a, a)["same_sequence"], 1)

    def test_independent_control_has_no_private_input_in_common(self):
        from probe_stage1_disjoint import disjoint
        from bench_stage1_waves import generate

        for rows in [range(1, 21), range(21)]:
            old = {
                generate(j, i, w)[0]
                for w in ("novel", "shift")
                for i in rows
                for j in range(16)
            }
            new = [disjoint(generate, j, i) for i in rows for j in range(16)]
            self.assertTrue(old.isdisjoint(body for body, expected in new))
            for fragments in zip(*new):
                self.assertEqual(len(set(fragments)), 16 * len(rows))
        with self.assertRaises(ValueError):
            disjoint(lambda *a: ("no print", "x 3"), 1, 1)

    def test_actual_engine_requires_completed_exec(self):
        rows = [
            '15 10:02 execve("/rustc", ["rustc", "--crate-name", "foo_bar"], [], <unfinished ...>',
            '18 10:02 execve("/rustc", ["rustc", "-vV"], []) = 0',
            '16 10:03 execve("/rustc", ["rustc", "--crate-name", "scorpio_leaf"], []) = 0',
            "15 10:04 <... execve resumed>) = 0",
        ]
        self.assertEqual(trace_count(rows, "/rustc"), {"foo_bar": 1, "scorpio_leaf": 1})
        with self.assertRaisesRegex(ValueError, "truncated"):
            trace_count(rows[:-1], "/rustc")
        with self.assertRaisesRegex(ValueError, "failed"):
            trace_count([rows[2][:-1] + "-1"], "/rustc")

    def test_downstream_is_not_the_same_as_direct(self):
        got = execution(row())
        self.assertEqual(
            [got[k] for k in ("direct", "downstream", "direct_hits", "down_hits", "link_hits")],
            [1] * 5,
        )
        self.assertEqual((got["rustc"], got["with_analysis"]), (19, 21))
        self.assertEqual(got["link"], 0)

    def test_cargo_counts_require_no_buck_side_effect(self):
        r = row()
        r.update(producer="cargo", public_restored=[], events=r["events"][:2])
        self.assertEqual(execution(r)["public"], 2)
        r.update(public_restored=["x"])
        with self.assertRaises(ValueError):
            execution(r)

    def test_attempts_must_reconcile(self):
        for fault in ["duplicate", "missing", "needles", "status"]:
            with self.subTest(fault=fault):
                r = row()
                if fault == "duplicate":
                    r["dirty"].append("b")
                if fault == "missing":
                    r["events"].pop()
                if fault == "needles":
                    r["events"].pop(0)
                if fault == "status":
                    r["events"][-1]["cache"] = "published"
                with self.assertRaises(ValueError):
                    execution(r)

    def test_io_subtotals(self):
        r = row()
        r["io_parts"] = dict(prepare=[1, 2], run=[2, 3], sync=[17, 25])
        self.assertEqual(details("case1", r, "a" * 40)["prepare_write"], 2)
        r["io_parts"]["run"][1] += 1
        with self.assertRaisesRegex(ValueError, "imbalance"):
            details("case1", r, "a" * 40)

    def test_incomplete_sequence(self):
        with self.assertRaises(ValueError):
            validate_points([], [], "shift", {})

    def test_full_interval_is_not_per_round_sum(self):
        a = {k: 1 for k in LAT}
        b = {k: 2 for k in LAT}
        conserve(b, [a, a])
        b["write"] += 1
        with self.assertRaisesRegex(ValueError, "write"):
            conserve(b, [a, a])

    def test_freeze_and_native_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            versions = {"scorpio": "a" * 64, "snapshot_source": "b" * 64}
            items = dict(versions)
            for key in (
                "protocol.json",
                "bootstrap.sha256",
                "layer-pin.json",
                "scorpio-pin.json",
                "commits.json",
                "fork.json",
            ):
                raw = json.dumps(versions if key == "scorpio-pin.json" else {}).encode()
                (root / key).write_bytes(raw)
                items[key] = hashlib.sha256(raw).hexdigest()
            file = root / "freeze.sha256"
            file.write_text("".join(v + "  " + k + "\n" for k, v in items.items()))
            self.assertEqual(frozen_inputs(root), items)
            config = {"pin": dict(versions, nofile=1000)}
            check_pin(root, {"config": config}, "scorpio")
            config["pin"]["scorpio"] = "1" * 64
            with self.assertRaisesRegex(ValueError, "pin changed"):
                check_pin(root, {"config": config}, "scorpio")
            (root / "commits.json").write_bytes(b"[]")
            with self.assertRaisesRegex(ValueError, "changed after freeze"):
                frozen_inputs(root)

    def test_repair_is_pinned_to_the_affected_source_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = dict(scorpio="b" * 64, snapshot_source="d" * 64)
            after = dict(
                before,
                scorpio="a" * 64,
                commit="1" * 40,
                source_files_sha256="f" * 64,
                predecessor=before["scorpio"],
            )
            for name, pins in (("scorpio", before), ("repair", after)):
                (root / (name + "-pin.json")).write_text(json.dumps(pins))
            (root / "freeze.sha256").write_text("base")
            sums = {
                k: hashlib.sha256((root / k).read_bytes()).hexdigest()
                for k in ("freeze.sha256", "repair-pin.json")
            }
            sums.update({"repair-v1/" + k: after[k] for k in ("scorpio", "snapshot_source")})
            seal = root / "repair.sha256"
            seal.write_text("".join(v + "  " + k + "\n" for k, v in sums.items()))
            sig = hashlib.sha256(seal.read_bytes()).hexdigest()
            info = dict(config=dict(pin=after))
            check_pin(root, info, "scorpio", sig)
            for layout, value in (
                ("scorpio", None),
                ("scorpio", "c" * 64),
                ("git", sig),
                ("overlay", sig),
            ):
                with self.assertRaisesRegex(ValueError, "wrong remedy"):
                    check_pin(root, info, layout, value)
            (root / "freeze.sha256").write_text("other")
            with self.assertRaisesRegex(ValueError, "wrong native correction"):
                check_pin(root, info, "scorpio", sig)

    def test_mount_kind(self):
        fixture = dict(
            complete=True,
            provision_only=False,
            config=dict(
                kind="layerfs", writeback=False, mounts=[("ext4", "/dev/vda1", "rw")] * 16
            ),
        )
        with self.assertRaisesRegex(ValueError, "wrong mount"):
            filesystem(fixture, "layerfs", [])

    def test_pair_by_block_not_input_order(self):
        a = block("prior", 1, "novel", 4)
        b = block("hit", 2, "novel", 10)
        c = block("hit", 1, "novel", 3)
        result = paired(grouped([b, c, a]), "prior", "hit", ["write"])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["change_pct"], -25)
        self.assertIsNone(delta(0, 12))
        with self.assertRaises(ValueError):
            grouped([b, b])
        a["identity"] = "unmatched"
        with self.assertRaises(ValueError):
            paired(grouped([a, c]), "prior", "hit", ["write"])

    def test_first_publication_charged_in_full(self):
        a = block("priorpub", 1, "shift", 7)
        b = block("prior", 1, "novel", 9)
        c = block("publish", 1, "shift", 13)
        d = block("hit", 1, "novel", 5)
        self.assertEqual(combine(c, d)["vm_peak"], 13)
        pairs = analysis([a, b, c, d], [])
        both = next(r for r in pairs if r["variant"] == "two_new" and r["metric"] == "seconds")
        self.assertEqual(both["change_pct"], 12.5)
        c["public_identity"] = "other"
        with self.assertRaises(ValueError):
            combine(c, d)


if __name__ == "__main__":
    unittest.main()
