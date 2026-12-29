"""Failure-oriented tests for the opt-in, local Rust boundary."""

import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
from tempfile import TemporaryDirectory
import unittest

from capture_rust_link import capture
from demand_elf import imports, interface, provider
import build_action as ac
from crate_session import CrateStore
from rustc_boundary import private_plan, stable_zip, unwrap, activate, sha, input_digest
from stage1_hook import sources, workload, ABI_VERSION

TEMPLATE = """use std::process::ExitCode;
fn main() -> ExitCode {
    rustc_driver::main()
}
"""


class BoundaryInput(unittest.TestCase):
    def test_private_variants_and_source_agreement(self):
        inputs = set()
        checks = set()
        for j in range(16):
            for i in range(21):
                body, marker = workload(j, i)
                full, bridge, private = sources(TEMPLATE, body)
                self.assertNotIn("rustc_driver", private)
                self.assertNotIn(body, bridge)
                self.assertIn("rustc_driver::main()", bridge)
                plan = dict(clean=TEMPLATE, body=body, source=full)
                self.assertEqual(private_plan(plan), private)
                with self.assertRaises(ValueError):
                    private_plan(dict(plan, source=full + "\n"))
                inputs.add(private)
                checks.add(marker)
        self.assertEqual((len(inputs), len(checks)), (336, 336))

    def test_no_auto_split(self):
        for bad in (TEMPLATE + TEMPLATE, "fn main(){}", TEMPLATE + "// scorpio_private"):
            with self.assertRaises(ValueError):
                sources(bad, "None")

    def test_bad_payload_never_activates(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.zip"
            stable_zip(p, dict(leaf=dict(sha256="0" * 64)), b"bad")
            with self.assertRaisesRegex(ValueError, "bad private binary"):
                unwrap(p)

    def test_link_order_and_unsupported_response_files(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            a, b, lib = [root / n for n in ("a.o", "b.o", "libtest.so")]
            for f in (a, b, lib):
                f.touch()
            flags = ["-m64", str(a), str(b), str(lib), "-fuse-ld=lld", "-o", str(root / "bin")]
            result = capture(flags, root, lib)
            self.assertEqual(result["argv"][1:5], ["$obj0", "$obj1", "$private", "$provider"])
            self.assertNotIn(str(root), json.dumps(result))
            for bad in (
                flags + ["@other"],
                flags + ["$output"],
                flags + ["-o", "/tmp/out"],
                flags[:3] + flags[4:],
            ):
                with self.assertRaises(ValueError):
                    capture(bad, root, lib)


@unittest.skipUnless(
    sys.platform == "linux"
    and os.uname().machine == "x86_64"
    and all(shutil.which(name) for name in ("cc", "ld", "as", "nm")),
    "needs Linux x86_64 and GNU binutils",
)
class Binding(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.soname = "libexample.so"
        self.so = self.root / self.soname

    def cc(self, source, *args):
        sp.run(
            ["/usr/bin/cc", "-x", "c", "-", *args],
            cwd=self.root,
            input=source,
            text=True,
            capture_output=True,
            check=True,
        )

    def make(self, source, *args):
        self.cc(
            source,
            "-shared",
            "-fPIC",
            "-nostdlib",
            "-Wl,-soname," + self.soname,
            "-Wl,--hash-style=gnu",
            "-o",
            "next.so",
            *args,
        )
        (self.root / "next.so").replace(self.so)

    def test_real_library_replacement_and_unused_export(self):
        self.make("int _Rexample(void) { return 12; }")
        self.cc(
            "extern int _Rexample(void); int main(void){return _Rexample();}", "-c", "-o", "app.o"
        )
        obj = self.root / "app.o"
        names = imports([obj], os.environ)
        self.assertEqual(names, ["_Rexample"])
        projected = interface(self.root, self.soname, names, os.environ)
        exe = self.root / "main"
        sp.run(["/usr/bin/cc", obj, projected, "-o", exe], check=True)
        for n in (12, 83):
            if n != 12:
                self.make("int unrelated(void){return 1;} int _Rexample(void){return 83;}")
            with provider(self.so) as actual:
                actual.check(self.soname, names + ["memcmp"])
            result = sp.run([exe], env={"LD_BIND_NOW": "1", "LD_LIBRARY_PATH": str(self.root)})
            self.assertEqual(result.returncode, n)

    def test_activation_cohort_is_atomic_and_scoped(self):
        self.make("int _Rexample(void) {return 42;}")
        self.cc(
            "extern int _Rexample(void); extern int puts(const char *); "
            'int main(void){puts(_Rexample()==42?"right":"wrong"); return 0;}',
            "-L",
            str(self.root),
            "-lexample",
            "-o",
            "app",
        )
        exe = (self.root / "app").read_bytes()
        cache = self.root / "ac"
        cache.mkdir(mode=0o700)
        plan = dict(
            cache=str(cache),
            scope="only",
            platform="fixed",
            root="source",
            clean=TEMPLATE,
            mode="project",
            env={"PATH": "/usr/bin:/bin"},
            compile={},
            runtime_lib="/usr/lib",
            needed=[],
            members=["a", "b"],
        )
        dep = dict(
            name=self.soname,
            sha256=ac.digest(self.so),
            size=self.so.stat().st_size,
            key="source",
            context=ac.key(CrateStore(cache, "only", "fixed").context),
        )
        bundle = dict(soname=self.soname, platform=plan["platform"], abi=ABI_VERSION)
        contract = self.root / "bridge.json"
        contract.write_bytes(ac.encode(bundle))
        receipt = self.root / "driver.json"
        receipt.write_bytes(ac.encode(dep))
        jobs = []
        for n, member in enumerate(plan["members"]):
            workspace = self.root / member
            leaf = workspace / "compiler/rustc/src/main.rs"
            leaf.parent.mkdir(parents=True)
            body = workload(n, 0)[0]
            source = sources(TEMPLATE, body)[0]
            leaf.write_text(source)
            item = dict(
                plan,
                body=body,
                member=member,
                source=source,
                expected="right\n",
                workspace=str(workspace),
            )
            request = workspace / "request.json"
            request.write_bytes(ac.encode(item))
            record = dict(
                member=member,
                abi=ABI_VERSION,
                bridge=ac.key(bundle),
                request=input_digest(item),
                source=sha(source.encode()),
                names=["_Rexample"],
                leaf={"sha256": sha(exe)},
            )
            packed = workspace / "unbound.zip"
            stable_zip(packed, record, exe)
            jobs.append((request, packed, workspace / "verified.zip"))

        def run(selected):
            with TemporaryDirectory(dir=self.root) as tmp:
                return activate(plan, Path(tmp), self.so, receipt, contract, selected)

        for changes in [
            dict(expected="wrong\n"),
            dict(scope="different"),
            dict(platform="other"),
        ]:
            request.write_bytes(ac.encode(dict(item, **changes)))
            with self.assertRaises(ValueError):
                run(jobs)
            self.assertFalse(any(output.exists() for _, _, output in jobs))
        request.write_bytes(ac.encode(item))
        for selected in [jobs[:1], [jobs[0], jobs[0]]]:
            with self.assertRaises(ValueError):
                run(selected)
            self.assertFalse(any(output.exists() for _, _, output in jobs))
        foreign = workspace / "other.zip"
        stable_zip(foreign, dict(record, request=input_digest(dict(item, scope="sibling"))), exe)
        with self.assertRaises(ValueError):
            run([jobs[0], (request, foreign, jobs[1][2])])
        self.assertFalse(any(output.exists() for _, _, output in jobs))
        receipt.write_bytes(ac.encode(dict(dep, sha256="0" * 64)))
        with self.assertRaisesRegex(ValueError, "unverified"):
            run(jobs)
        receipt.write_bytes(ac.encode(dep))
        self.assertEqual(run(jobs)["count"], 2)
        for _, _, output in jobs:
            rec, data = unwrap(output)
            self.assertEqual(data, exe)
            self.assertEqual(rec["dependency"], dep)

    def test_changes_outside_supported_contract(self):
        for bad in (
            "int unrelated(void){return 0;}",
            "int _Rexample(void){return 0;} int __libc_start_main(void){return 1;}",
            "long _Rexample=11;",
            "__attribute__((weak)) int _Rexample(void){return 0;}",
            '__attribute__((visibility("hidden"))) int _Rexample(void){return 0;}',
            "int _Rexample(void){return 1;} int memcmp(const void*a,const void*b,unsigned long n){return 0;}",
        ):
            self.make(bad)
            with self.assertRaises(ValueError), provider(self.so) as actual:
                actual.check(self.soname, ["_Rexample", "memcmp"])
        self.make("int _Rexample(void){return 0;}")
        with self.assertRaises(ValueError), provider(self.so) as actual:
            actual.check("libother.so", ["_Rexample"])
        (self.root / "symbols.map").write_text("V1 { global: _Rexample; local: *; };")
        self.make("int _Rexample(void){return 0;}", "-Wl,--version-script=symbols.map")
        with self.assertRaises(ValueError), provider(self.so) as actual:
            actual.check(self.soname, ["_Rexample"])

    def test_truncated_data_and_malformed_demand(self):
        self.so.write_bytes(b"\x7fELF" + b"\x00" * 60)
        with self.assertRaises(ValueError), provider(self.so):
            pass
        for name in ("_Rbad\n", "_Rbad:", "printf", "_Rbad@ABC"):
            with self.assertRaises(ValueError):
                interface(self.root, self.soname, [name], os.environ)
        with self.assertRaises(ValueError):
            interface(self.root, "../libbad.so", ["_Rexample"], os.environ)


if __name__ == "__main__":
    unittest.main()
