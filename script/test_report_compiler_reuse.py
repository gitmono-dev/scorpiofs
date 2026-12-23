"""Guardrails for the paired stage1 measurement protocol."""

from copy import deepcopy
import unittest

import report_compiler_reuse as r


class Metrics(unittest.TestCase):
    def test_never_add_peaks(self):
        a = {k: 100 for k in r.TOTALS}
        b = {k: 180 for k in r.TOTALS}
        got = r.sum_rows([a, b])
        for k in ("cpu_s", "wall_s", "write_bytes", "codegen"):
            self.assertEqual(got[k], 280)
        for k in ("peak_bytes", "anon_bytes", "resident_bytes"):
            self.assertEqual(got[k], 180)

    def test_pair_before_median(self):
        def pack(x):
            return dict({k: x for k in r.TOTALS}, frontends=0)

        data = r.contrast(list(map(pack, [100, 200, 1000])), list(map(pack, [101, 1000, 900])))
        self.assertAlmostEqual(data["wall_s"]["pct"], 1)
        self.assertEqual(data["wall_s"]["wins"], 1)
        self.assertNotIn("pct", data["frontends"])
        self.assertAlmostEqual(data["wall_s"]["omit_low"], -4.5)
        self.assertAlmostEqual(data["wall_s"]["omit_high"], 200.5)

    def test_executions_are_not_worktree_counts(self):
        groups = [[list(range(4)), "executed", "sha"], [list(range(4, 16)), "hit", "sha"]]
        self.assertEqual(r.execution_count(groups), 1)
        for bad in (groups[:1], groups + groups, groups + [[[], "executed", "k"]]):
            with self.assertRaises(ValueError):
                r.execution_count(bad)

    def test_gate_distinguishes_cutoff_from_fresh(self):
        row = dict(
            i=1,
            commit="t",
            dirty=[],
            cargo_fresh_names=[],
            forecast=dict(confirmed=[], direct=[], projected=[], issued=False, cgu={}),
        )
        catalog = dict(nodes={"x": {"special": False}})
        seen, counts = r.catalog_rows([{}, row], catalog)
        self.assertEqual(counts, {"buck_cutoff": 1})
        self.assertEqual(seen[0]["fresh"], 0)
        row["forecast"]["issued"] = True
        self.assertEqual(r.catalog_rows([{}, row], catalog)[1], {"unconfirmed": 1})


class Proof(unittest.TestCase):
    def setUp(self):
        def row(mode):
            return dict(
                commit="c",
                tree="t",
                projection="g",
                private_inputs=list(range(16)),
                driver="lib",
                leaf=list(range(16)),
                revisions=[1] * 16,
                cargo_fresh_names=["a"],
                dirty=["b"],
                events=[],
                strategy=mode,
            )

        p, t, a = map(row, ("project", "proof", "adaptive"))
        t["events"] = [dict(event="screen", translated=list(range(16)))]
        a["events"] = [dict(event="screen", translated=[2])]
        t["leaf"] = [j + 40 for j in range(16)]
        a["leaf"][2] = 42
        self.runs = {"p1": [p], "t1": [t], "a1": [a]}

    def test_typed_and_plain_lanes_select_their_own_references(self):
        r.verify_peers(self.runs)
        for j in [0, 2]:
            trials = deepcopy(self.runs)
            trials["a1"][0]["leaf"][j] = j if j == 2 else 40 + j
            with self.assertRaisesRegex(ValueError, "driver program"):
                r.verify_peers(trials)

    def test_mismatch_in_any_input_or_dependency_invalidates_comparison(self):
        for key in (
            "tree",
            "commit",
            "projection",
            "private_inputs",
            "revisions",
            "driver",
            "dirty",
            "cargo_fresh_names",
        ):
            trials = deepcopy(self.runs)
            trials["a1"][0][key] = None
            with self.assertRaisesRegex(ValueError, key):
                r.verify_peers(trials)

    def test_no_projection_without_eligible_direct_reference(self):
        for problem in ("no_reference", "ineligible"):
            trials = deepcopy(self.runs)
            if problem == "no_reference":
                del trials["t1"]
            else:
                trials["t1"][0]["events"][0]["translated"] = []
            with self.assertRaisesRegex(ValueError, "independent link"):
                r.verify_peers(trials)


class Witness(unittest.TestCase):
    def test_cross_workspace_is_real_producer_not_any_prior_user(self):
        all_members = list(range(16))

        def oracle():
            rows = [[[j], "executed", "object", "key"] for j in all_members]
            return dict(
                strategy="proof",
                events=[dict(event="screen", translated=all_members, batches=rows)],
            )

        def batch(warm):
            rows = [[all_members, "executed" if warm else "hit", "object", "key"]]
            return dict(
                events=[
                    dict(
                        event="screen",
                        translated=all_members,
                        batches=rows,
                        avoided=16 - int(warm),
                        compiles=int(warm),
                    )
                ]
            )

        proof = [oracle(), oracle()]
        trial = [batch(True), batch(False)]
        data = r.object_ledger(proof, trial)
        self.assertEqual(data["warm"]["same_wave"], 15)
        self.assertEqual(data["totals"]["past_wave"], 16)
        self.assertEqual(data["totals"]["cross_workspace"], 15)
        self.assertEqual(data["totals"]["same_workspace"], 1)
        trial[1]["events"][0]["batches"][0][2] = "other"
        with self.assertRaisesRegex(ValueError, "object differs"):
            r.object_ledger(proof, trial)

    def test_cannot_claim_an_unobserved_hit(self):
        rows = [dict(event="screen", translated=[0], batches=[[[0], "executed", "o", "k"]])]
        a = dict(strategy="proof", events=rows)
        trial = [
            dict(
                events=[dict(event="screen", translated=[0], batches=[[[0], "hit", "o", "k"]])]
            )
        ]
        with self.assertRaisesRegex(ValueError, "unbacked"):
            r.object_ledger([a], trial)

    def test_compare_declared_and_real_reads_only_on_observed_actions(self):
        catalog = dict(
            nodes={
                "a": dict(children=[], package="compiler/a", special=False),
                "b": dict(children=[], package="compiler/b", special=False),
                "c": dict(children=["a"], package="compiler/c", special=False),
                "macro": dict(children=[], package="compiler/mac", special=True),
            }
        )
        edges = {k: v["children"] for k, v in catalog["nodes"].items()}
        graph = dict(
            issued=True,
            direct=["a"],
            projected=["a", "b", "c"],
            confirmed=[],
            matched=["a", "c", "macro"],
        )
        row = dict(forecast=graph, i=2, dirty=["a", "c", "macro"], cargo_fresh_names=["b"])
        rows = [{}, dict(forecast=dict(issued=False)), row]
        history = [{}, {}, dict(paths=["compiler/b/value.inc"])]
        data = r.dependency_controls(rows, history, catalog, dict(edges=edges))
        self.assertEqual(len(data["decisions"]), 1)
        self.assertEqual(data["scores"]["compiler"], dict(tp=2, fp=1, fn=0, tn=0))
        self.assertEqual(data["scores"]["direct"]["fn"], 1)
        self.assertEqual(data["scores"]["packages"]["fn"], 2)
        row["cargo_fresh_names"].clear()
        with self.assertRaisesRegex(ValueError, "incomplete Cargo"):
            r.dependency_controls(rows, history, catalog, dict(edges=edges))
