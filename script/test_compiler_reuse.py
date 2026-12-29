"""Failure, classification and lifetime checks for the optional Rust cohort."""

import json
import os
from pathlib import Path
import shutil
import subprocess as sp
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rustc_boundary as rb
import rustc_cohort as cohort
import rustc_frontier as front
from rustc_layout import bind, companion, layout
import rustc_typed as typed
from stage1_admission import Admission
from stage1_hook import ENTRY, sources, workload
import stage1_window as hot


class Typed(unittest.TestCase):
    def test_evidence_required(self):
        self.assertEqual(typed._typed("", [("42", 1)]), {})
        evidence = """DefId(0:4 ~ witness[bbbb]::m0::scorpio_private):
fn() -> std::option::Option<std::process::ExitCode>
kind: Literal { lit: Spanned { node: Int( Pu128( 42, ), Unsuffixed, ),
span: witness.rs:1:1: 1:3 (#0), }, neg: false, }, ty: u32, temp_scope_id: 8,
span: witness.rs:1:1: 1:3 (#0),"""
        rows = [("42", 1)]
        self.assertEqual(typed._typed(evidence, rows)[0].data, b"\x2a\0\0\0")
        for bad in (
            evidence.replace("u32", "usize"),
            evidence.replace("#0", "#1"),
            evidence.replace("m0::", "m1::"),
            evidence.replace("false", "true"),
        ):
            self.assertNotIn(0, typed._typed(bad, rows))
        with self.assertRaises(ValueError):
            typed._typed(evidence, [("21", 1)])

    def test_no_syntax_guess(self):
        for unsupported in [
            'include_str!("readme")',
            'env!("CFG")',
            "#[cfg(test)]",
            "unsafe { 3 }",
            "other::read()",
            "mod input {}",
            "if let None = x {}",
            "match x {}",
            "const K:u32=1;",
            "a[5]",
            "0/0",
            "4<<2",
            "m0::f()",
            "let __scorpio_word=1;",
            'println!("{0:04}",val);',
            'println!("x {x}");',
            'r##"x"##',
            'let tag="中文";',
            "/* comment */",
            "std::process::exit(0);",
            "let 3u32=3u32 else {return None;};",
            "let Some(x)=x;",
            "for 3u32 in 1..2u32 {}",
            "let a=&2u32;",
            'let x="r";',
            "let z=90u32; #[test] fn x(){}",
        ]:
            self.assertFalse(typed.eligible(unsupported), unsupported)
        self.assertTrue(typed.eligible("let k=10u32;\nSome(std::process::ExitCode::SUCCESS)"))

    def test_failed_compiler_is_scoped_and_does_not_publish(self):
        with TemporaryDirectory() as folder:
            prev = Path(folder) / "witness.rs"
            prev.write_text("original")
            cfg = dict(rustc="/nonexistent/tool", sysroot="/", target="dummy")
            self.assertEqual(
                typed.diagnose(cfg, {}, [workload(2, 3)[0]], Path(folder)), ({}, 1)
            )
            self.assertEqual(prev.read_text(), "original")
            self.assertEqual(list(Path(folder).iterdir()), [prev])

    def test_distinct_layouts(self):
        def derive(n, method="wrapping_add"):
            text = f'let x={n}u32.{method}(2);\nprintln!("key={{}}",x);'
            return typed.specialize(text, [(6, 6 + len(str(n)) + 3, n)])

        a, b = derive(13), derive(110)
        self.assertEqual(a.signature, b.signature)
        self.assertNotEqual(a.data, b.data)
        self.assertNotIn("110u32", b.source)
        self.assertNotEqual(a.signature, derive(13, "wrapping_mul").signature)
        self.assertTrue(a.data.endswith(b"key="))

    def test_overlapping_or_bad_spans(self):
        for edits in [[(0, 1, 3), (0, 1, 3)], [(1, 2, 3)], [(0, 1, 2)], [(0, 1, 2**32)]]:
            with self.assertRaises(ValueError):
                typed.specialize("3", edits)

    def test_arbitrary_private_inputs_keep_an_exact_fallback(self):
        with TemporaryDirectory() as folder:
            self.assertEqual(typed.diagnose({}, {}, ['include!("x")'], Path(folder)), ({}, 0))

    def test_unsupported_source_cannot_join(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            files = []
            for i in range(2):
                x = workload(i, 1)[0]
                p = root / str(i)
                p.write_text(
                    json.dumps(
                        dict(
                            clean=ENTRY,
                            body=x,
                            source=sources(ENTRY, x)[0],
                            cache=folder,
                            platform="x",
                            compile={},
                            env={},
                            member=str(i),
                            scope=str(i),
                            mode="project",
                            family_policy="adaptive",
                        )
                    )
                )
                files.append(p)
            with self.assertRaisesRegex(ValueError, "scope"):
                cohort.plans(files)
            with self.assertRaisesRegex(ValueError, "member"):
                cohort.plans([files[0], files[0]])

    def test_family_key_separates_roles(self):
        row = dict(
            member="u",
            scope="s",
            platform="p",
            env={},
            compile={},
            mode="project",
            source="x",
            family_policy="adaptive",
        )
        for k in ("member", "platform", "source", "scope", "family_policy"):
            self.assertNotEqual(rb.input_digest(row), rb.input_digest({**row, k: "other"}))


class Policy(unittest.TestCase):
    def test_admit_only_observed_matches(self):
        a = typed.Family("opaque", b"00", 1, 0)
        b = typed.Family("opaque", b"11", 1, 0)
        c = typed.Family("other", b"11", 1, 0)
        families = {0: a, 1: b, 2: c}
        self.assertEqual(set(typed.choose(families, set())), {0, 1})
        self.assertEqual(typed.choose(families, {c.signature}), families)
        self.assertEqual(cohort.groups(["a", "a", None, None], False), [[0, 1], [2], [3]])
        self.assertEqual(len(cohort.groups(["a", "a"], True)), 2)

    def test_hysteresis_and_recovery(self):
        policy = Admission()
        miss = dict(
            seen=[], compile_ns=[100], admitted=0, avoided=0, families=[], analysis_ns=50
        )
        self.assertTrue(policy.decision()["analyze"])
        self.assertEqual(policy.update(miss), "backoff")
        policy.update(miss)
        for _ in range(2):
            self.assertFalse(policy.decision()["analyze"])
            self.assertEqual(policy.update({}), "paused")
        self.assertTrue(policy.decision()["analyze"])
        earned = dict(miss, admitted=5, avoided=4, families=["a"], seen=["a"], compile_ns=[])
        self.assertEqual(policy.update(earned), "admit")
        self.assertEqual(policy.losses, 0)
        self.assertEqual(policy.decision()["known"], ["a"])

    def test_cross_round_hits_pay_for_screening(self):
        p = Admission(typical_ns=100)
        self.assertEqual(
            p.update(
                dict(
                    seen=["a", "b"],
                    compile_ns=[],
                    analysis_ns=80,
                    avoided=2,
                    admitted=2,
                    families=["a", "b"],
                )
            ),
            "admit",
        )
        self.assertEqual(
            p.update(
                dict(
                    seen=["a", "b"],
                    compile_ns=[100],
                    analysis_ns=80,
                    avoided=0,
                    admitted=2,
                    families=["a", "b"],
                )
            ),
            "backoff",
        )

    def test_stale_phase_can_be_interrupted_with_a_hint_only(self):
        policy = Admission(pause=7, losses=5)
        self.assertTrue(policy.decision()["wake"])
        a, b = "let v=2u32;", "let v=30;"
        self.assertEqual(typed.sketch(a), typed.sketch(b))
        self.assertIsNone(typed.sketch('let x=include!("f");'))
        self.assertEqual(typed.choose({}, {typed.sketch(a)}), {})
        base = dict(
            seen=[],
            compile_ns=[100],
            admitted=1,
            avoided=0,
            analysis_ns=10,
            promising=True,
            sketches=[typed.sketch(a)],
        )
        self.assertEqual(policy.update(base), "backoff")
        self.assertTrue(policy.decision()["analyze"])
        self.assertEqual(policy.update(dict(base, avoided=1)), "admit")
        self.assertEqual(policy.losses, 0)

    def test_sixteen_distinct_structures_in_each_phase(self):
        from bench_stage1_waves import generate
        import re

        def shape(body):
            return tuple(re.findall(r"acc=acc[.](\w+)", body))

        for scenario in ("shift", "novel"):
            seen = set()
            for v in range(21):
                bodies = [generate(i, v, scenario)[0] for i in range(16)]
                structures = {shape(b) for b in bodies}
                self.assertEqual(len(structures), 16)
                overlap = 0 if scenario == "novel" or v <= 7 else 16 if v <= 14 else 8
                self.assertEqual(len(seen & structures), overlap)
                self.assertEqual(
                    sum(typed.eligible(b) for b in bodies), 12 if overlap == 8 else 16
                )
                seen.update(structures)

    def test_bounded_history(self):
        p = Admission()
        p.update(
            dict(
                seen=list(map(str, range(128))),
                compile_ns=[1],
                admitted=0,
                avoided=0,
                families=[],
                analysis_ns=5,
            )
        )
        self.assertEqual(len(p.decision()["known"]), 64)


class Graph(unittest.TestCase):
    def test_recorded_environment(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "u.d"
            src = root / "src"
            content = f"{d}: compiler/x/src/lib.rs {root}/out/libcore-5555555555555555.rlib\n# env-dep:MODE=one\n# env-dep:ABSENT\n"
            d.write_text(content)
            self.assertEqual(
                front.records(d, src, {"MODE": "one"})[0], {"compiler/x/src/lib.rs"}
            )
            for bad in ({}, {"MODE": "two"}, {"MODE": "one", "ABSENT": ""}):
                with self.assertRaises(ValueError):
                    front.records(d, src, bad)
            for old in ("../other.rs", "compiler/a\\ b.rs", "/outside.rs"):
                d.write_text(content.replace("compiler/x/src/lib.rs", old))
                with self.assertRaises(ValueError):
                    front.records(d, src, {"MODE": "one"})

    def test_transitive_prediction(self):
        def row(name, children):
            return SimpleNamespace(
                files={f"compiler/{name}/src/lib.rs"},
                package="compiler/" + name,
                children=set(children),
            )

        g = {"a": row("a", []), "b": row("b", ["a"]), "c": row("c", ["b"]), "d": row("d", [])}
        self.assertEqual(front.predict(g, ["compiler/a/src/lib.rs"]), ({"a"}, {"a", "b", "c"}))
        self.assertEqual(front.predict(g, ["compiler/b/src/new.rs"]), (set(), {"b", "c"}))
        for x in ("compiler/missing/src/lib.rs", "Cargo.lock", "compiler/b/build.rs"):
            self.assertEqual(front.predict(g, [x])[1], set(g))
        self.assertEqual(front.predict(g, ["tests/a.rs"]), (set(), set()))

    def test_admission_requires_past_event_and_budget(self):
        x = SimpleNamespace(size=20 * hot.MIB, query=13 * hot.MIB)
        slots = {"a": x, "b": x}
        self.assertEqual(hot.admit(10**9, {}, slots), [])
        self.assertEqual(hot.admit(hot.reserve(x), {"a": 3, "b": 1}, slots), ["a"])
        self.assertEqual(hot.admit(hot.reserve(x) - 1, {"a": 3}, slots), [])

    def test_unreadable_record_is_not_a_hit(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            index = front.Frontier(p, p / "libdriver-1234567812345678.so", {}, [], p, {})
            self.assertFalse(index.data)
            self.assertFalse(index.begin(["compiler/a"]))
            self.assertEqual(index.finish(["a"], [], True)["confirmed"], [])

    def test_checkpoint_refuses_symlinks_and_bad_copy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "old"
            original.mkdir()
            path = original / "cell"
            path.write_bytes(b"abcdef")
            (original / "link").symlink_to(path)
            with self.assertRaises(ValueError):
                hot.checked_copy(original, root / "invalid", True)
            (original / "link").unlink()
            with patch.object(hot.sp, "run", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    hot.checked_copy(original, root / "new", True)
            self.assertEqual(path.read_bytes(), b"abcdef")
            self.assertFalse((root / "new").exists())
            self.assertEqual(hot.checked_copy(original, root / "new", True), 6)
            (root / "new/cell").write_bytes(b"new")
            hot.exchange(original, root / "new")
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual((root / "new/cell").read_bytes(), b"abcdef")

    def test_session_requires_artifact_match(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            invalid = root / "libx-0000111122223333.rlib"
            invalid.write_bytes(b"not ar")
            self.assertFalse(front.codegen_units(invalid))
            self.assertIsNone(front.session(root, "x", invalid))


@unittest.skipUnless(
    os.uname().machine == "x86_64" and shutil.which("cc") and shutil.which("as"),
    "requires native ELF tools",
)
class Layout(unittest.TestCase):
    def test_real_elf_data_slot_matches_independent_link(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "sample.c"
            source.write_text(
                "extern const unsigned char __scorpio_ro_inputs[4];\n"
                + "int main(void){return __scorpio_ro_inputs[0]!=107;}\n"
            )

            def make(folder, value):
                folder.mkdir()
                obj = companion(folder, value, os.environ)
                exe = folder / "tiny"
                sp.run(
                    ["cc", "-fPIE", "-pie", "-Wl,--build-id=none", source, obj, "-o", exe],
                    check=True,
                )
                return exe.read_bytes()

            cold = bytes(4)
            value = b"kind"
            image = make(base / "base", cold)
            copy = bind(image, value, expected=cold)
            self.assertEqual(copy, make(base / "direct", value))
            self.assertNotEqual(image, copy)
            with self.assertRaises(ValueError):
                bind(image, value, expected=value)
            with self.assertRaises(ValueError):
                layout(image, 3)
            with self.assertRaises(ValueError):
                layout(image.replace(b".scorpio.inputs", b".invalid.inputs"), 4)

    def test_reject_truncated_or_zero(self):
        with self.assertRaises(ValueError):
            layout(b"\x7fELF", 4)
        with self.assertRaises(ValueError):
            companion(Path("."), b"", os.environ)
