"""Cutoff contract tests that need no installed rustc, network access or mount."""

from pathlib import Path
import tempfile
import unittest

from stage1_catalog import captures, ordered, select
from stage1_public import bind, check_evidence, rebind
from rustc_frontier import side


def library(root, name):
    return root / name / f"lib{name}-0000000000000001.rlib"


def producer(root, name, deps):
    return dict(packages=["compiler/" + name], original=str(library(root, name)), deps=deps)


class Controller(unittest.TestCase):
    def setUp(self):
        root = Path("/seed")
        self.jobs = {
            name: producer(root, name, deps)
            for name, deps in (
                ("alpha", []),
                ("beta", ["alpha"]),
                ("gamma", ["alpha", "beta"]),
                ("independent", []),
                ("rustc_driver", ["alpha", "beta", "gamma", "independent"]),
            )
        }
        self.base = {"compiler/" + n: n for n in [*self.jobs, "tools"]}
        self.active = set()

    def plan(self, change, paths=()):
        return {
            name: (key, deps)
            for name, _, key, deps in select(
                self.jobs, paths, self.base, self.base | change, self.active
            )
        }

    def test_only_the_compiler_input_is_in_a_child_key(self):
        self.assertEqual(self.plan({}), {})
        a = self.plan({"compiler/alpha": "one"})
        b = self.plan({"compiler/alpha": "two"})
        self.assertEqual(set(a), {"alpha", "beta", "gamma"})
        self.assertEqual(a["gamma"][1], ["alpha", "beta"])
        self.assertNotEqual(a["alpha"], b["alpha"])
        self.assertEqual(a["beta"], b["beta"])
        self.assertEqual(a["gamma"], b["gamma"])
        c = self.plan({"compiler/beta": "three"})
        self.assertNotEqual(b["beta"], c["beta"])
        self.assertEqual(b["gamma"], c["gamma"])

    def test_revert_cannot_pick_an_old_path(self):
        now = self.plan({"compiler/beta": "next"})
        restored = self.plan({})
        self.assertEqual(set(now), set(restored))
        self.assertNotEqual(now["beta"], restored["beta"])
        self.assertEqual(restored["gamma"][1], ["beta"])

    def test_cross_package_include_enters_own_key(self):
        self.jobs["independent"]["packages"].append("compiler/alpha")
        old = self.plan({"compiler/alpha": "one"})
        new = self.plan({"compiler/alpha": "two"})
        self.assertNotEqual(old["independent"], new["independent"])

    def test_special_and_configuration_changes_must_rebootstrap(self):
        for path in (
            "Cargo.lock",
            "Cargo.toml",
            "src/version",
            "compiler/beta/build.rs",
            "compiler/alpha/Cargo.toml",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.plan({}, [path])
        for name in ("tools", "rustc_driver", "unseen"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.plan({"compiler/" + name: "new"})

    def test_graph_must_be_acyclic(self):
        with self.assertRaises(ValueError):
            ordered({"a": {"b"}, "b": {"a"}}, {"b", "a"})

    def test_trace_issues(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "trace"
            cmd = '2 execve("/rustc", ["/rustc", "--crate-name", "a", "--out-dir", "/out"], ["CARGO_MAKEFLAGS=-j", "A=x=y"]) = 0\n'
            path.write_text(cmd)
            self.assertEqual(captures(path, "/rustc", {"a"})["a"][1], {"A": "x=y"})
            for data in [
                "",
                cmd + cmd,
                cmd.replace("= 0", "= -1"),
                cmd.replace("A=x=y", "CARGO_MAKEFLAGS=1"),
            ]:
                path.write_text(data)
                with self.subTest(data=data), self.assertRaises(ValueError):
                    captures(path, "/rustc", {"a"})


class PublicPaths(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        self.src = root / "src"
        self.seed = root / "out"
        self.buck = root / "buck-out"
        self.seed_a = library(self.seed, "alpha")
        self.a = library(self.buck, "alpha")
        self.b = library(self.buck, "beta")
        self.b.parent.mkdir(parents=True)
        self.src.mkdir()
        self.m = self.a.with_suffix(".rmeta")
        self.orig = self.seed_a.with_suffix(".rmeta")
        self.prior = library(self.seed, "beta")
        self.command = [
            "/engine/rustc",
            "--out-dir",
            str(self.prior.parent),
            "-L",
            "dependency=" + str(self.seed_a.parent),
            "-L",
            "dependency=" + str(self.prior.parent),
            "--extern",
            "alpha=" + str(self.orig),
        ]
        self.job = dict(
            name="beta",
            original=str(self.prior),
            argv=self.command,
            dependencies=[str(self.seed_a)],
            env={"PWD": str(self.src)},
            external=[str(self.orig)],
            packages=["compiler/beta"],
        )

    def test_ordinary_uses_only_metadata_and_replaces_all_selectors(self):
        a = bind(self.job, [self.m], self.b)
        self.assertIn("alpha=" + str(self.m), a)
        self.assertIn("dependency=" + str(self.a.parent), a)
        self.assertNotIn(str(self.seed), " ".join(a))
        self.assertNotEqual(a, self.command)
        self.assertEqual(self.job["argv"], self.command)

    def test_bridge_uses_the_current_archive(self):
        cmd = self.command[:-1] + ["alpha=" + str(self.seed_a)]
        args = rebind(cmd, [str(self.seed_a)], [self.a], ".rlib", self.b.parent)
        self.assertIn("alpha=" + str(self.a), args)
        self.assertNotIn(str(self.seed), " ".join(args))

    def test_wrong_artifact_type_or_name(self):
        for inputs in ([self.a], [self.m, self.m], [self.b.with_suffix(".rmeta")]):
            with self.subTest(inputs=inputs), self.assertRaises(ValueError):
                bind(self.job, inputs, self.b)
        with self.assertRaises(ValueError):
            bind(self.job, [self.m], self.b.with_name("other.rlib"))
        with self.assertRaises(ValueError):
            bind(dict(self.job, argv=self.command[:3]), [self.m], self.b)

    def evidence(self, *paths, source="compiler/beta/lib.rs"):
        dep = side(self.b)
        dep.write_text(str(dep) + ": " + source + " " + " ".join(map(str, paths)) + "\n")

    def test_mixed_seed_or_unadvertised_input_is_rejected(self):
        self.evidence(self.m)
        check_evidence(self.job, self.b, [self.m], self.buck)
        for paths in ([self.m, self.orig], [self.orig], [self.a], [self.m, self.a]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.evidence(*paths)
                check_evidence(self.job, self.b, [self.m], self.buck)

    def test_exact_dual_driver_set(self):
        driver = dict(self.job, external=[str(self.orig), str(self.seed_a)])
        self.evidence(self.a, self.m)
        check_evidence(driver, self.b, [self.a], self.buck)
        with self.assertRaises(ValueError):
            self.evidence(self.a)
            check_evidence(driver, self.b, [self.a], self.buck)

    def test_untracked_include_is_rejected(self):
        self.evidence(self.m, source="compiler/new_input/data.rs")
        with self.assertRaises(ValueError):
            check_evidence(self.job, self.b, [self.m], self.buck)
