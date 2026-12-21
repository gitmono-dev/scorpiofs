"""Opt-in local integration via real Buck2 and two overlapping Linux build views."""
from collections import Counter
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
    return subprocess.check_output(cmd, text=True, timeout=600 if stress() else 120).strip()


def stress():
    return os.environ.get("SCORPIO_TEST_LEASE_STRESS") == "1"


def revisions(hot):
    if hot and stress():
        return tuple(4 * (i // 5) + min(i % 5, 3) + 1 for i in range(20))
    return (1, 1, 2)


def build(mode, root, compiler, buck, hot):
    src = Path.cwd()
    out = Path(os.environ["CARGO_TARGET_DIR"])
    lib = out / "libdep.rlib"
    producer = [compiler, "--crate-type=rlib", "--crate-name", "dep", "lib.rs", "--out-dir", str(out)]
    seed = root / "seed"
    if hot:
        producer += ["-C", "incremental=" + str(out / "incremental")]
    if mode == "seed":
        if not lib.exists():
            execute(*producer)
            if hot:
                shutil.copytree(out, seed)
        return

    slot = os.environ["SCORPIO_VIEW_INDEX"]
    recipe = dict(src=str(src), out=str(out), library=lib.name, leaf="main.rs",
                  binary="private", producer=producer, common_files=["lib.rs"],
                  argv=[compiler, "--crate-name", "private", "--edition=2021", "main.rs", "-Cstrip=symbols",
                        "--extern", f"dep={lib}", "--out-dir", str(out)],
                  env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, leaf_env={})
    if hot:
        public, = (seed / "incremental").glob("dep-*")
        recipe["producer_state"] = dict(seed=str(seed), profile="test-linux",
                                        directories=[str(public.relative_to(seed))])
    edits = []
    for i, rev in enumerate(revisions(hot)):
        tag = f"{slot}-{i}"
        code = f"pub fn value() -> i32 {{ {rev} }}"
        if hot and stress():
            code += f"\npub static DATA: [u8; 1048576] = [{rev}; 1048576];"
        edits.append(dict(common={"lib.rs": code},
                          leaf='fn main() { println!("{}-' + tag + '", dep::value()); }',
                          check=dict(args=[], stdout_prefix=f"{rev}-{tag}\n", stderr="")))
    Path("plan.json").write_text(json.dumps(dict(version=1, runtime_lib=str(out),
                                                 recipe=recipe, edits=edits)))
    policy = ["--crate-tmpfs", hot, "--crate-hot-keep", "0"] if hot else []
    execute(sys.executable, "-B", HERE / "buck2_view.py", "--binary", buck, "--results", root / "results",
            "--action-cache", root / "cache", "--action-scope", "local", "--action-platform", "smoke",
            "--action-policy", "adaptive", *policy, "--", "//:series")


@unittest.skipUnless(os.environ.get("SCORPIO_TEST_BUCK2"), "set SCORPIO_TEST_BUCK2 to an absolute executable")
class BuckSession(unittest.TestCase):
    def test_two_isolated_roots_three_edits_and_late_export(self):
        self.exercise("")

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires Linux tmpfs")
    def test_export_after_managed_hot_copies_retire(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as hot:
            self.exercise(hot)
            self.assertTrue(list(Path(hot).glob("*/leased-v1")))
            self.assertFalse(list(Path(hot).glob("*/leased-v1/*/ready")))

    def exercise(self, hot):
        workers = 16 if hot and stress() else 2
        edits = revisions(hot)
        versions = len(set(edits))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "results").mkdir(mode=0o700)
            (root / "cache").mkdir(mode=0o700)
            if hot:
                for name in ("crate_hot.py", "crate_state.py"):
                    shutil.copyfile(HERE / name, src / name)
            for name in ("build_action.py", "crate_session.py", "crate_chunks.py", "scorpio_action.bzl", "rustc_batch.py"):
                shutil.copyfile(HERE / name, src / name)
            (src / ".buckconfig").write_text("[cells]\n  root = .\n")
            (src / ".buckroot").touch()
            (src / "BUCK").write_text('load("//:scorpio_action.bzl","scorpio_rustc_session")\n'
                                     'scorpio_rustc_session(name="series", plan="plan.json", '
                                     f'producer_state={bool(hot)})\n')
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
            params = [tmp, str(compiler), buck, hot]
            execute(sys.executable, "-B", HERE / "build_view.py", "--parent", root,
                    "--source", src, "--tree", tree, "--repo", src, "--paths", paths,
                    "--tool", compiler, "--workspaces", str(workers), "--strategy", "shared",
                    "--artifact", "libdep.rlib", "--after", shlex.join(command + ["consume", *params]),
                    "--", *command, "seed", *params)
            if hot:
                self.assertEqual(len(list((root / "cache").glob("*/crates/*/packed"))), versions)
                self.assertFalse(list(Path(hot).glob("*/leased-v1/*/ready")))
            events = []
            for slot in map(str, range(workers)):
                result = root / "results" / slot
                with zipfile.ZipFile(result / "0") as z:
                    events.extend(json.loads(z.read("manifest.json")))
                dest = root / ("deploy-" + slot)
                execute(sys.executable, "-IB", HERE / "rustc_export.py",
                        "--cache", root / "cache", "--scope", "local", "--platform", "smoke",
                        "--target", TARGET, "--results", result, "--index", str(len(edits) - 1), "--output", dest)
                self.assertEqual(execute(dest / "bin/app"), f"{edits[-1]}-{slot}-{len(edits) - 1}")
            self.assertEqual(len({r["leaf"]["sha256"] for r in events}), workers * len(edits))
            self.assertEqual(len({r["dependency"]["key"] for r in events}), versions)
            counts = Counter(r["dependency"]["status"] for r in events)
            self.assertEqual(counts["executed"], versions)
            self.assertEqual(len(events), workers * len(edits))
            if hot:
                states = [r["dependency"]["incremental"] for r in events
                          if r["dependency"]["status"] == "executed"]
                states.sort(key=lambda d: d["generation"])
                self.assertEqual([s["generation"] for s in states], list(range(1, versions+1)))
                self.assertEqual([s["previous"] for s in states],
                                 [None] + [s["input"] for s in states[:-1]])
                self.assertEqual(sum(s["warm"] for s in states), versions - 1)
            if hot and stress():
                print(f"managed leases: views={workers}, edits={len(edits)}, "
                      f"verified={len(events)}, exported={workers}, hot_after=0, "
                      f"dependencies={dict(counts)}", file=sys.stderr)
            self.assertFalse(list(root.glob("scorpio-batch-*")))


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] in ("consume", "seed"):
        build(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:])
    else:
        unittest.main()
