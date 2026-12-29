import copy
import unittest

from audit_stage1_edges import compare_step, declared, hashes, routes, verify_step
from stage1_object import key_for
from stage1_units import digest


class PropagationEvidence(unittest.TestCase):
    def setUp(self):
        self.jobs = {}
        self.graph = {"a": set(), "b": {"a"}, "c": {"a", "b"}}
        for name, deps in self.graph.items():
            self.jobs[name] = dict(
                name=name,
                original=f"/lib/lib{name}.rlib",
                argv=["rustc"],
                packages=["p/" + name],
                deps=sorted(deps),
            )
        self.jobs["b"]["argv"] += ["--extern", "alias=/lib/liba.rmeta"]
        self.jobs["c"]["argv"] += [
            "--extern=b=/lib/libb.rmeta",
            "--extern",
            "x=/lib2/liba.rmeta",
        ]
        self.direct = declared(self.jobs)

    def state(self, branch):
        trees = {"p/" + name: name for name in self.graph}
        if branch:
            trees["p/a"] = "new"
        events = {}
        for i, (name, deps) in enumerate(self.graph.items()):
            job = self.jobs[name]
            source = digest([[pkg, trees[pkg]] for pkg in job["packages"]])
            key = key_for(job, source, hashes(self.jobs, events, deps))
            events[name] = dict(
                inputs=len(deps),
                source=source,
                key=key,
                cache="published",
                metadata=str(1 + i + int(branch)) * 64,
                archive="3" * 64,
            )
        return events, trees

    def test_transitive_read_is_not_an_explicit_edge(self):
        self.assertEqual(self.direct, {"a": set(), "b": {"a"}, "c": {"b"}})
        old, _ = self.state(False)
        new, trees = self.state(True)
        graph = verify_step(self.jobs, new, trees)
        rows, edges = compare_step(2, set(graph), self.jobs, graph, self.direct, old, new)
        self.assertEqual([r["distance"] for r in rows], [0, 1, 2])
        self.assertEqual(rows[2]["route"], "a b c")
        self.assertEqual(rows[2]["explicit_changed"], 1)
        self.assertEqual(rows[2]["changed"], 2)
        self.assertEqual(sum(r["explicit"] for r in edges), 2)

    def test_carried_unit_must_still_match_tree_and_all_inputs(self):
        state, trees = self.state(True)
        for field, value in [
            ("metadata", "0" * 64),
            ("source", "1" * 64),
            ("key", "2" * 64),
            ("inputs", 3),
        ]:
            bad = copy.deepcopy(state)
            bad["a"][field] = value
            with self.assertRaises(ValueError):
                verify_step(self.jobs, bad, trees)

    def test_replacement_cannot_explain_a_changed_recipe(self):
        old, _ = self.state(False)
        new, _ = self.state(True)
        self.jobs["b"]["argv"] += ["--cfg", "different"]
        with self.assertRaisesRegex(ValueError, "upstream metadata"):
            compare_step(1, {"b"}, self.jobs, self.graph, self.direct, old, new)

    def test_do_not_infer_a_dependency_from_a_basename(self):
        graph = {"a": set(), "b": {"a"}}
        self.assertEqual(
            routes(graph, {"a": set(), "b": set()}, {"a"}, {"a", "b"}), {"a": ("a",)}
        )
        self.jobs["b"]["deps"] = []
        with self.assertRaisesRegex(ValueError, "not covered"):
            declared(self.jobs)

    def test_only_a_real_change_to_metadata_can_propagate(self):
        paths = routes(self.graph, self.direct, {"a"}, {"a", "c"})
        self.assertIn("b", paths)
        self.assertNotIn("c", paths)
        old, _ = self.state(False)
        new = copy.deepcopy(old)
        new["c"]["cache"] = "restored"
        row = compare_step(1, {"c"}, self.jobs, self.graph, self.direct, old, new)[0][0]
        self.assertIsNone(row["distance"])
        new["c"]["archive"] = "9" * 64
        with self.assertRaisesRegex(ValueError, "bad reuse"):
            compare_step(1, {"c"}, self.jobs, self.graph, self.direct, old, new)

    def test_route_is_shortest_and_deterministic_when_branches_rejoin(self):
        graph = {"a": set(), "b": {"a"}, "c": {"a"}, "d": {"b", "c"}}
        keys = set(graph)
        self.assertEqual(routes(graph, graph, {"a"}, keys)["d"], ("a", "b", "d"))
        graph["d"].add("a")
        self.assertEqual(routes(graph, graph, {"a"}, keys)["d"], ("a", "d"))
        graph["a"].add("b")
        with self.assertRaisesRegex(ValueError, "cyclic"):
            routes(graph, graph, {"a"}, keys)
