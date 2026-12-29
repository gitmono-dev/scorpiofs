"""ScorpioFS stage1 graph closure, private identities and real Buck2 cache behavior."""

from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

from stage1_units import resolve, project, graph_inputs, hot_candidates
from stage1_action import private_key, checked_library
from crate_session import CrateStore


def unit(root, name, deps, path=None):
    return dict(
        target={"name": name, "src_path": str(path or root / "compiler" / name / "src/lib.rs")},
        dependencies=[{"index": i} for i in deps],
        features=["test"],
    )


class Stage1Graph(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("common", "child", "other", "rustc_driver"):
            src = self.root / "compiler" / name / "src"
            src.mkdir(parents=True)
            (src / "lib.rs").touch()
        self.units = {
            "units": [
                unit(self.root, "common", []),
                unit(self.root, "other", []),
                unit(self.root, "child", [0]),
                unit(self.root, "rustc_driver", [1, 2]),
            ],
            "roots": [3],
        }

    def test_order_features_and_reverse_closure(self):
        trees = {"compiler/" + name: "A" for name in ["common", "child", "other", "rustc_driver"]}

        def pins(platform="frozen"):
            return {
                i: key for i, key, _ in project(resolve(self.units, self.root), trees, platform)
            }

        a = pins()
        trees["compiler/common"] = "B"
        b = pins()
        self.assertEqual({i for i in b if a[i] != b[i]}, {0, 2, 3})
        self.units["units"][1]["features"].append("private")
        c = pins()
        self.assertEqual({i for i in c if b[i] != c[i]}, {1, 3})
        self.assertFalse(set(pins("new-tool").values()) & set(c.values()))

    def test_reject_cycles_and_missing_unit(self):
        for idx in (-1, 4, 3):
            self.units["units"][0]["dependencies"] = [dict(index=idx)]
            with self.assertRaises(ValueError):
                resolve(self.units, self.root)

    def test_real_git_proc_macro_and_unknown_inputs(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

        git("init", "-q")

        def write(path, data):
            f = self.root / path
            f.parent.mkdir(exist_ok=True, parents=True)
            f.write_text(data)

        for p in [
            "Cargo.toml",
            "Cargo.lock",
            "src/version",
            "compiler/rustc_driver/src/lib.rs",
            "library/proc_macro/src/lib.rs",
            "compiler/rustc_proc_macro/Cargo.toml",
            "compiler/other/src/lib.rs",
            "compiler/child/src/lib.rs",
        ]:
            write(p, p)
        self.units["units"][0] = unit(
            self.root,
            "rustc_proc_macro",
            [],
            self.root / "compiler/rustc_proc_macro/../../library/proc_macro/src/lib.rs",
        )
        order = resolve(self.units, self.root)

        def snapshot():
            git("add", ".")
            git("-c", "user.name=test", "-c", "user.email=test@invalid", "commit", "-qm", "unit")
            return {i: key for i, key, _ in graph_inputs(self.root, "HEAD", order, "fixed")}

        a = snapshot()
        write("tests/ignored.rs", "doc")
        self.assertEqual(a, snapshot())
        write("library/proc_macro/src/lib.rs", "new")
        b = snapshot()
        self.assertEqual({i for i in b if a[i] != b[i]}, {0, 2, 3})
        write("compiler/new.rs", "new")
        c = snapshot()
        self.assertFalse(set(b.values()) & set(c.values()))

    def test_private_key_binds_inputs_and_scope(self):
        def key(scope="team", member="wt0", source=b"a", driver="id", flags="arg"):
            return private_key(
                CrateStore(self.root, scope, "linux"),
                member,
                {"sha256": driver},
                [flags],
                {},
                self.root,
                ["tools"],
                source,
            )

        self.assertEqual(
            len(
                {
                    key(),
                    key(scope="other"),
                    key(member="wt1"),
                    key(source=b"b"),
                    key(driver="new"),
                    key(flags="-O"),
                }
            ),
            6,
        )

    def test_only_overlapping_readers_and_reject_replacement(self):
        from unittest.mock import patch
        import build_action

        p = self.root / "driver.so"
        p.write_bytes(b"good")
        os.link(p, self.root / "alias")
        sha = build_action.digest(p)
        with patch("build_action.digest", wraps=build_action.digest) as counted:
            # A request arrives during a hash. The next arrives after completion.
            with patch("time.monotonic_ns", side_effect=[10, 30, 20, 40, 50, 60, 70]):
                self.assertEqual(checked_library(p, sha, self.root)[1], "hashed")
                self.assertEqual(checked_library(p, sha, self.root)[1], "joined")
                self.assertEqual(checked_library(p, sha, self.root)[1], "hashed")
                self.assertEqual(counted.call_count, 2)
            q = self.root / "replaced"
            q.write_bytes(b"evil")
            q.replace(p)
            with self.assertRaises(ValueError):
                checked_library(p, sha, self.root)
            self.assertEqual(counted.call_count, 3)

    def test_hot_budget_and_fanout(self):
        d = self.root / "common-abc"
        d.mkdir()
        with (d / "data").open("wb") as f:
            f.truncate(9 * 2**20)
        self.units["units"][1]["dependencies"] = [dict(index=0)]
        nodes = resolve(self.units, self.root)
        self.assertEqual(hot_candidates(nodes, self.root, 8 * 2**20), [])
        self.assertEqual(hot_candidates(nodes, self.root, 10 * 2**20), [d])


@unittest.skipUnless(os.environ.get("SCORPIO_TEST_BUCK2"), "needs real Buck2")
class RealGraph(unittest.TestCase):
    def test_private_input_skips_siblings_and_public_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".buckroot").touch()
            (root / ".buckconfig").write_text("[cells]\n  root = .\n")
            shutil.copyfile(
                Path(__file__).with_name("scorpio_stage1.bzl"), root / "scorpio_stage1.bzl"
            )
            for f in [
                "stage1_driver.py",
                "crate_chunks.py",
                "build_action.py",
                "crate_session.py",
                "stage1_action.py",
            ]:
                (root / f).touch()
            for f in ["driver.json", "a.json", "b.json"]:
                (root / f).write_text(f)
            (root / "test.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "role,p,k,*a=sys.argv[1:]\n"
                "with open('log','a') as f: f.write(p+'\\n')\n"
                "if role=='driver':Path(a[0]).write_text(k);Path(a[1]).write_text(k)\n"
                "else:Path(a[-1]).write_text(Path(a[0]).read_text()+Path(p).read_text())\n"
            )
            buck = [os.environ["SCORPIO_TEST_BUCK2"], "--isolation-dir", "test"]

            def execute(key):
                (root / "BUCK").write_text(
                    'load("//:scorpio_stage1.bzl","scorpio_stage1_graph")\n'
                    'scorpio_stage1_graph(name="x",units=[[0,"direct",[]],[1,"' + key + '",[0]]],'
                    'library="driver.so",runner="test.py",members={"a":"a.json","b":"b.json"})\n'
                )
                (root / "log").write_text("")
                r = subprocess.run(
                    buck + ["build", "//:x-a", "//:x-b"],
                    cwd=root,
                    text=True,
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(r.returncode, 0, r.stderr[-720:])
                return [str(Path(p)) for p in (root / "log").read_text().splitlines()]

            try:
                self.assertCountEqual(execute("one"), ["driver.json", "a.json", "b.json"])
                (root / "b.json").write_text("different")
                self.assertEqual(execute("one"), ["b.json"])
                self.assertCountEqual(execute("two"), ["driver.json", "a.json", "b.json"])
            finally:
                subprocess.run(buck + ["kill"], cwd=root, timeout=30, capture_output=True)


if __name__ == "__main__":
    unittest.main()
