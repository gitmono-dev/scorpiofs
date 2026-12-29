"""Count model vs. brute force enumeration, paired sensitivity and audit gates."""

from collections import Counter
from itertools import combinations
import unittest
from report_stage1_boundary import paired, subset_effect, economics, PAIRS, surface_model


class CostModel(unittest.TestCase):
    def test_dp_matches_power_set(self):
        for gain in ([0], [1, 2, 1, 3, 0], [9, 6, 7, 5] * 2):
            for bridge in [0, 9, 11, 25]:
                rows = subset_effect(gain, bridge)
                self.assertEqual(sum(row["total"] for row in rows), 2 ** len(gain) - 1)
                for n, row in enumerate(rows, start=1):
                    cells = [sum(v) - bridge for v in combinations(gain, n)]
                    dist = Counter((v > 0) - (v < 0) for v in cells)
                    self.assertEqual(
                        row,
                        dict(
                            size=n,
                            total=len(cells),
                            low=min(cells),
                            high=max(cells),
                            benefit=dist[1],
                            tie=dist[0],
                            cost=dist[-1],
                        ),
                    )

    def test_charge_the_bridge_and_reject_prediction_drift(self):
        chain = [
            dict(driver=key, private_inputs=[str(i) for i in range(16)])
            for key in ("a", "b", "a")
        ]
        totals = {"o1": {"bridge_compiles": 2}}
        for a, b in PAIRS:
            totals[a] = {"total_compiles": 16}
            totals[b] = {"private_compiles": 0, "bridge_compiles": 2}
        result = economics(chain, totals)
        self.assertEqual(result["net"], 14)
        self.assertEqual(result["subsets"][0]["cost"], 16)
        self.assertEqual(result["subsets"][1]["tie"], 120)
        totals[PAIRS[-1][1]]["private_compiles"] = 1
        with self.assertRaisesRegex(ValueError, "private model"):
            economics(chain, totals)

    def test_surface_model_keeps_compiler_observations(self):
        steps = []
        profiles = []
        for i in range(21):
            event = dict(event="activate", bridge="new" if i >= 8 else "old", imports=3)
            steps.append(
                dict(i=i, commit=i, driver=i, private_inputs=list(range(16)), events=[event])
            )
            profiles.append(
                dict(
                    step=i,
                    commit=i,
                    driver=i,
                    metadata=i,
                    negative=1,
                    demand=2,
                    export_sha=i // 4,
                    imports="unchanged",
                )
            )
        result = surface_model(steps, profiles)
        self.assertEqual(result["driver"]["misses"], 320)
        self.assertEqual(result["export_sha"]["misses"], 80)
        self.assertEqual(result["imports"]["misses"], 16)
        profiles[3]["driver"] = 0
        with self.assertRaisesRegex(ValueError, "wrong chronological"):
            surface_model(steps, profiles)

    def test_ratio_of_means_does_not_average_individual_ratios(self):
        result = paired([10, 90], [5, 108])
        self.assertAlmostEqual(result["delta"], 13)
        self.assertEqual(result["wins"], 1)
        self.assertAlmostEqual(result["omit_pair_low"], -50)
        self.assertAlmostEqual(result["omit_pair_high"], 20)
        with self.assertRaisesRegex(ValueError, "empty sample"):
            paired([], [])


if __name__ == "__main__":
    unittest.main()
