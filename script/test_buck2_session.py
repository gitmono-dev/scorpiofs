"""Opt-in local integration via real Buck2 and two overlapping Linux build views."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = Path(__file__).resolve().parent
TARGET = "root//:series"


def execute(*cmd):
    return subprocess.check_output(cmd, text=True, timeout=120).strip()


def build(mode, root, compiler, buck):
    src = Path.cwd()
    out = Path(os.environ["CARGO_TARGET_DIR"])
    lib = out / "libdep.rlib"
    producer = [compiler, "--crate-type=rlib", "--crate-name", "dep", "lib.rs", "--out-dir", str(out)]
    if mode == "seed":
        if not lib.exists():
            execute(*producer)
        return

    slot = os.environ["SCORPIO_VIEW_INDEX"]
    recipe = dict(src=str(src), out=str(out), library=lib.name, leaf="main.rs",
                  binary="private", producer=producer, common_files=["lib.rs"],
                  argv=[compiler, "--crate-name", "private", "--edition=2021", "main.rs",
                        "--extern", f"dep={lib}", "--out-dir", str(out)],
                  env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, leaf_env={})
    edits = []
    for i, rev in enumerate((1, 1, 2)):
        tag = f"{slot}-{i}"
        edits.append(dict(common={"lib.rs": f"pub fn value() -> i32 {{ {rev} }}"},
                          leaf='fn main() { println!("{}-' + tag + '", dep::value()); }',
                          check=dict(args=[], stdout_prefix=f"{rev}-{tag}\n", stderr="")))
    Path("plan.json").write_text(json.dumps(dict(version=1, runtime_lib=str(out),
                                                 recipe=recipe, edits=edits)))
    execute(sys.executable, "-B", HERE / "buck2_view.py", "--binary", buck, "--results", root / "results",
            "--action-cache", root / "cache", "--action-scope", "local", "--action-platform", "smoke",
            "--action-policy", "adaptive", "--", "//:series")


@unittest.skipUnless(os.environ.get("SCORPIO_TEST_BUCK2"), "set SCORPIO_TEST_BUCK2 to an absolute executable")
class BuckSession(unittest.TestCase):
    def test_two_isolated_roots_three_edits_and_late_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "results").mkdir(mode=0o700)
            (root / "cache").mkdir(mode=0o700)
            for name in ("build_action.py", "crate_session.py", "crate_chunks.py", "scorpio_action.bzl", "rustc_batch.py"):
                shutil.copyfile(HERE / name, src / name)
            (src / ".buckconfig").write_text("[cells]\n  root = .\n")
            (src / ".buckroot").touch()
            (src / "BUCK").write_text('load("//:scorpio_action.bzl","scorpio_rustc_session")\n'
                                     'scorpio_rustc_session(name="series", plan="plan.json")\n')
            (src / "main.rs").write_text("fn main() {}")
            (src / "lib.rs").write_text("pub fn value() -> i32 { 0 }")
            paths = root / "paths"
            paths.write_text("".join(p.name + "\n" for p in sorted(src.iterdir())))
            execute("git", "-C", src, "init", "-q")
            execute("git", "-C", src, "add", "-f", ".")
            tree = execute("git", "-C", src, "write-tree")
            compiler = Path(execute("rustc", "--print", "sysroot")) / "bin/rustc"
            buck = os.environ["SCORPIO_TEST_BUCK2"]
            command = [sys.executable, "-B", str(Path(__file__).resolve())]
            params = [tmp, str(compiler), buck]
            execute(sys.executable, "-B", HERE / "build_view.py", "--parent", root,
                    "--source", src, "--tree", tree, "--repo", src, "--paths", paths,
                    "--tool", compiler, "--workspaces", "2", "--strategy", "shared",
                    "--artifact", "libdep.rlib", "--after", shlex.join(command + ["consume", *params]),
                    "--", *command, "seed", *params)
            events = []
            for slot in ("0", "1"):
                result = root / "results" / slot
                with zipfile.ZipFile(result / "0") as z:
                    events.extend(json.loads(z.read("manifest.json")))
                dest = root / ("deploy-" + slot)
                execute(sys.executable, "-IB", HERE / "rustc_export.py",
                        "--cache", root / "cache", "--scope", "local", "--platform", "smoke",
                        "--target", TARGET, "--results", result, "--index", "2", "--output", dest)
                self.assertEqual(execute(dest / "bin/app"), f"2-{slot}-2")
            self.assertEqual(len({r["leaf"]["sha256"] for r in events}), 6)
            self.assertEqual(len({r["dependency"]["key"] for r in events}), 2)
            self.assertEqual(sum(r["dependency"]["status"] == "executed" for r in events), 2)
            self.assertFalse(list(root.glob("scorpio-batch-*")))


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] in ("consume", "seed"):
        build(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:])
    else:
        unittest.main()
