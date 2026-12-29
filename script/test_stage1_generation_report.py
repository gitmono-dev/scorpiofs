"""Reporting must preserve whole-case pairing and avoid invented percentages."""

import itertools
import unittest

from report_stage1_generations import compare, matrix, wave


class TestGenerationReport(unittest.TestCase):
    def test_ratio_is_paired_and_order_independent(self):
        cases = [
            {"block": i, "state": "fresh", "system": name, "seconds": n}
            for i, (left, right) in enumerate(
                [(2, 1), (6, 3), (4, 8), (8, 16), (10, 20), (12, 24)], 1
            )
            for name, n in zip(("ScorpioFS", "LayerFS"), (left, right), strict=True)
        ]
        res = matrix(cases[::-1], ("seconds",))["seconds"]
        self.assertEqual(res["wins"], 4)
        self.assertEqual(res["change"], -50)
        self.assertEqual((res["low"], res["high"]), (-50, 100))
        self.assertNotEqual(res["change"], 100 * (res["s"] / res["l"] - 1))

    def test_incomplete_or_mixed_blocks_fail(self):
        cases = [
            {"block": i, "state": "fresh", "system": s, "step": 1, "value": 1}
            for i, s in itertools.product(range(1, 7), ("ScorpioFS", "LayerFS"))
        ]
        for wrong in (
            cases[1:],
            cases[:-1] + [cases[0]],
            [dict(cases[0], state="reuse"), *cases[1:]],
            [dict(cases[0], step=3), *cases[1:]],
        ):
            with self.assertRaises(ValueError):
                matrix(wrong, ("value",))

    def test_no_denominator_and_no_data(self):
        self.assertNotIn("change", compare([(0, 0)] * 6))
        self.assertNotIn("change", compare([(0, 0)] + [(1, 2)] * 5))
        with self.assertRaises(ValueError):
            compare([(1, -1)] * 6)
        with self.assertRaises(ValueError):
            compare([])

    def test_do_not_count_restored_public_actions_as_compiles(self):
        entry = dict(
            status=["executed"] * 16,
            dirty=[],
            public_restored=["rustc_lint", "rustc_driver"],
            transition=dict(
                rebased=16,
                elapsed=1,
                request=0.02,
                seal=0.1,
                switch=0.4,
                index=0.3,
                written=1,
                mst=dict(proof_us=42),
            ),
            propagation=dict(materialized=["rustc_lint"], driver=True),
            i=1,
            commit="a" * 40,
            synced=4,
            build=2,
            verify=0.3,
            checkout=1.1,
            io=[10, 20],
            io_parts=dict(prepare=[2, 3], run=[8, 10], sync=[0, 7]),
            mem=[1024, 16, 15],
        )
        one = wave(entry)
        self.assertEqual((one["public_compiled"], one["public_restored"]), (0, 2))
        self.assertEqual(one["scope_peak_to_date"], 1024)
        self.assertIsNone(one["lower_depth"])
        with self.assertRaises(ValueError):
            wave(dict(entry, dirty=["rustc_lint"]))
        with self.assertRaises(ValueError):
            wave(dict(entry, status=["executed"] * 15))


if __name__ == "__main__":
    unittest.main()
