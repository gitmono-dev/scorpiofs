"""Cross-workspace producer state must not become an action cache."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crate_session import CrateStore, RustcSession
from crate_state import ProducerState


@unittest.skipUnless(shutil.which("rustc") and Path("/dev/shm").is_dir(), "Linux rustc fixture")
class ProducerTests(unittest.TestCase):
    def setUp(self):
        self.root = self.temp()
        self.hot = self.temp("/dev/shm")
        self.src, self.out, self.seed = [self.root / p for p in ("src", "out", "seed")]
        self.src.mkdir()
        self.out.mkdir()
        (self.root / "cache").mkdir(mode=0o700)
        self.tool = shutil.which("rustc")
        self.env = {k: os.environ[k] for k in ("HOME", "PATH")}
        self.inc = self.out / "incremental"
        self.producer = [self.tool, "--crate-name", "shared", "--crate-type", "rlib",
                         "-C", "incremental=" + str(self.inc), "lib.rs", "--out-dir", str(self.out)]
        (self.src / "main.rs").write_text("fn main() {}")
        (self.src / "lib.rs").write_text("pub fn value() -> u32 { 0 }")
        subprocess.run(self.producer, env=self.env, cwd=self.src, check=True)
        self.path, = self.inc.glob("shared-*")
        self.relative = str(self.path.relative_to(self.out))
        shutil.copytree(self.out, self.seed)
        self.plan = dict(seed=str(self.seed), directories=[self.relative], profile="linux-dev")
        self.lib = self.out / "libshared.rlib"

    def temp(self, parent=None):
        d = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(d.cleanup)
        return Path(d.name)

    def session(self, scope="team", profile="linux-dev"):
        store = CrateStore(self.root / "cache", scope, "tools", tmpfs=self.hot, hot_keep=1)
        return RustcSession(store, self.src, self.out, self.producer, self.lib.name, "main.rs",
                            [self.tool, "--crate-name", "app", "--edition=2021", "main.rs",
                             "--extern", "shared=" + str(self.lib), "--out-dir", str(self.out)],
                            "app", self.env, {}, ["lib.rs"],
                            producer_state=dict(self.plan, profile=profile))

    def test_pins_and_disjoint_public_paths(self):
        a = self.session()
        self.assertNotEqual(a.producer_state.slot, self.session("fork").producer_state.slot)
        self.assertNotEqual(a.producer_state.slot,
                            self.session(profile="linux-release").producer_state.slot)
        for bad in ["../out/" + self.relative, "incremental", "incremental/app-abc",
                    "incremental/rustc_main-abc", self.relative + "/../shared-abc"]:
            with self.assertRaises(ValueError):
                ProducerState(a, **dict(self.plan, directories=[bad]))
        with self.assertRaises(ValueError):
            ProducerState(a, **dict(self.plan, directories=[self.relative] * 2))
        redirect = self.inc / "redirect-xx"
        (self.seed / "incremental" / redirect.name).mkdir()
        redirect.symlink_to(self.path)
        with self.assertRaises(ValueError):
            ProducerState(a, **dict(self.plan, directories=["incremental/redirect-xx"]))

    def test_reject_seed_alias(self):
        state = self.session().producer_state
        (self.seed / self.relative / "linked").symlink_to(self.src / "lib.rs")
        with self.assertRaisesRegex(ValueError, "link"):
            with state.run({}):
                self.fail()
        self.assertFalse((state.slot / "ready").exists())

    def namespaces(self):
        if subprocess.call(["unshare", "--map-current-user", "--mount",
                            "--keep-caps", "--propagation", "private", "/bin/true"],
                           stderr=subprocess.DEVNULL):
            self.skipTest("requires user mount namespaces")

    def test_incremental_credit_and_independent_cooldown(self):
        from crate_state import _decide
        base = (0, 2, 21, 500, 1)
        fresh = (0, 2, 22, 200, 2)
        tiny = (1, 2, 23, 8, 2)
        after = {base: "old.o", fresh: "fresh.o", tiny: "tiny.bc"}
        first, second = {}, {}
        for gen in (1, 2, 3):
            before = {base: "orig.o"} if gen == 1 else after
            moved = list(before)
            first, a = _decide(first, gen, 0, 10000, before, after, moved, 1)
            second, b = _decide(second, gen, 1, 10000, before, after, moved, 1)
            self.assertEqual(a["new_relinked_bytes"], 0 if gen == 1 else 200)
            self.assertEqual(b["new_relinked_bytes"], 0 if gen == 1 else 8)
        self.assertNotIn("wake", first)
        self.assertEqual(second["wake"], 20)
        for gen in range(4, 20):
            second, report = _decide(second, gen, 1, 0, {}, {}, [], 1)
            self.assertEqual(report, {"mode": "private", "probe_at": 20})
        second, report = _decide(second, 20, 1, 100, {}, after, [], 1)
        self.assertEqual(report["mode"], "seed")
        second, report = _decide(second, 21, 1, 100, after, after, [tiny], 1)
        self.assertEqual(report["misses"], 0)

    def test_policy_isolation_and_validation(self):
        session = self.session()
        fixed = session.producer_state
        auto = ProducerState(session, **self.plan, policy="adaptive")
        strict = ProducerState(session, **self.plan, policy="adaptive", min_reuse_percent=9)
        self.assertEqual(len({fixed.slot, auto.slot, strict.slot}), 3)
        for bad in [-1, 101, True, 0.25, "4"]:
            with self.assertRaises(ValueError):
                ProducerState(session, **self.plan, min_reuse_percent=bad)
        with self.assertRaises(ValueError):
            ProducerState(session, **self.plan, policy="guess")

    def test_only_profitable_crate_stays_mounted(self):
        from unittest.mock import patch

        sibling = "incremental/other-abc"
        for view in (self.seed, self.out):
            (view / sibling).mkdir()
        setup = dict(self.plan, directories=[self.relative, sibling], policy="adaptive")
        state = ProducerState(self.session(), **setup)

        def compiler(cmd, **kwargs):
            pos = cmd.index("scorpio-producer") + 1
            count = int(cmd[pos])
            bindings = {Path(cmd[pos + 2 + 2*i]): Path(cmd[pos + 1 + 2*i]) for i in range(count)}
            self.assertEqual(self.out / sibling in bindings, gen <= 3 or gen == 20)
            work = bindings[self.path]
            if gen == 1:
                (work / "new-1.o").write_bytes(b"c" * (128 << 10))
            else:
                (work / f"new-{gen-1}.o").rename(work / f"new-{gen}.o")
            # Retained aliases must not count as new products just because
            # iteration picked a different one of several hard-link names.
            if gen == 1:
                (work / "stable-a.bc").write_bytes(b"t" * 100)
                (work / "stable-b.bc").hardlink_to(work / "stable-a.bc")

        with patch("crate_state.subprocess.run", side_effect=compiler):
            for gen in range(1, 21):
                with state.run({"rev": gen}) as receipt:
                    a = receipt["policy"][self.path.name]
                    b = receipt["policy"]["other-abc"]
                    self.assertEqual(a["new_relinked_bytes"], (128 << 10) if gen > 1 else 0)
                    if gen > 3:
                        self.assertEqual(b["mode"], "seed" if gen == 20 else "private")
                        self.assertEqual(a["mode"], "reuse")
        self.assertTrue((state.slot / "ready/0").is_dir())
        self.assertTrue((state.slot / "ready/1").is_dir())

    def test_private_growth_probes_both_and_reactivates_only_large_crate(self):
        from unittest.mock import patch

        other = "incremental/light-abc"
        for folder in (self.seed, self.out):
            (folder / other).mkdir()
        s = self.session()
        config = dict(self.plan, directories=[self.relative, other])
        for bad in [0, -1, True, "5"]:
            with self.assertRaises(ValueError):
                ProducerState(s, **config, policy="adaptive", min_private_growth_mib=bad)
        with self.assertRaises(ValueError):
            ProducerState(s, **config, min_private_growth_mib=4)
        state = ProducerState(s, **config, policy="adaptive", min_private_growth_mib=1)
        self.assertNotEqual(state.slot, ProducerState(s, **config, policy="adaptive").slot)

        def appear(cmd, **kwargs):
            if gen == 4:
                self.assertEqual(cmd, s.producer)
                (self.path / "heavy.data").write_bytes(b"d" * (2 << 20))
                light = self.out / other / "tiny.data"
                light.write_bytes(b"d" * (600 << 10))
                (light.parent / "alias").hardlink_to(light)
            if 5 <= gen < 20:
                self.assertIn(str(self.path), cmd)
                self.assertNotIn(str(self.out / other), cmd)

        with patch("crate_state.subprocess.run", side_effect=appear):
            for gen in range(1, 23):
                with state.run({"rev": gen}) as receipt:
                    big = receipt["policy"][self.path.name]
                    small = receipt["policy"]["light-abc"]
                    if gen == 4:
                        self.assertGreaterEqual(big["private_growth_bytes"], 1 << 20)
                        self.assertLess(small["private_growth_bytes"], 1 << 20)
                    if 5 <= gen <= 20:
                        self.assertEqual(big["growth_through"], 20)
                        self.assertEqual(big["mode"], "seed" if gen == 5 else "reuse")
                    if gen == 22:
                        self.assertIn("probe_at", big)

    def test_private_fallback_reprobe_and_rollback(self):
        self.namespaces()
        s = self.session()
        state = ProducerState(s, **self.plan, policy="adaptive", min_reuse_percent=100)
        ready = state.slot / "ready"
        for gen in range(1, 5):
            with state.run({"rev": gen}) as receipt:
                report = receipt["policy"][self.path.name]
                self.assertEqual(report["mode"], ["seed", "reuse", "reuse", "private"][gen - 1])
                self.assertEqual(receipt["warm"], gen in (2, 3))
            self.assertEqual((ready / "0").is_dir(), gen < 3)
        # Fast-forward through idle generations. The first probe must reseed.
        path = ready / "manifest"
        data = json.loads(path.read_bytes())
        data["generation"] = data["history"][0]["wake"] - 1
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(RuntimeError, "validation"):
            with state.run({"rev": 20}) as receipt:
                self.assertEqual(receipt["policy"][self.path.name]["mode"], "seed")
                raise RuntimeError("failed output validation")
        self.assertFalse(ready.exists())
        with state.run({"rev": 21}) as receipt:
            self.assertEqual(receipt["generation"], 1)
            self.assertFalse(receipt["warm"])

    def test_abrupt_writer_exit_cannot_promote_unverified_state(self):
        self.namespaces()
        state = self.session().producer_state
        with state.run({"revision": "A"}) as first:
            self.assertFalse(first["warm"])
        pid = os.fork()
        if pid == 0:
            try:
                with state.run({"revision": "B"}) as second:
                    if second["warm"] and second["previous"] == first["input"]:
                        # Exit without allowing the context manager to publish or clean up.
                        os._exit(37)
            finally:
                os._exit(1)
        self.assertEqual(os.waitpid(pid, 0)[1], 37 << 8)
        self.assertFalse((state.slot / "ready").exists())
        with state.run({"revision": "C"}) as fresh:
            self.assertFalse(fresh["warm"])
            self.assertIsNone(fresh["previous"])
            probe = os.open(state.slot, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
        self.assertTrue((state.slot / "ready/manifest").is_file())

    def test_handoff_hit_abort_and_cold_restart(self):
        self.namespaces()
        seed = sorted(p.relative_to(self.path) for p in self.path.rglob("*"))

        def run(i, rev):
            (self.src / "main.rs").write_text("fn main() {}")
            s = self.session()
            common = {"lib.rs": ("pub fn value() -> u32 { %d }" % rev).encode()}
            leaf = ('fn main() { println!("{}-%d", shared::value()); }' % i).encode()
            dest = self.root / f"app-{i}"
            with s.store.batch():
                blob, rec = s.build(common, leaf, dest)
                s.store.persist(blob, rec["dependency"])
                self.assertEqual(subprocess.check_output([dest]), f"{rev}-{i}\n".encode())
            self.assertEqual(sorted(p.relative_to(self.path) for p in self.path.rglob("*")), seed)
            return rec["dependency"]

        a, b, hit = run(1, 1), run(2, 2), run(3, 2)
        self.assertFalse(a["incremental"]["warm"])
        self.assertEqual(b["incremental"]["previous"], a["incremental"]["input"])
        self.assertNotEqual(a["key"], b["key"])
        self.assertEqual(hit["status"], "hit")
        self.assertNotIn("incremental", hit)
        (self.src / "main.rs").write_text("fn main() {}")
        s = self.session()
        state = s.producer_state
        marker = state.slot / "ready/manifest"
        self.assertEqual(json.loads(marker.read_bytes())["generation"], 2)
        with self.assertRaisesRegex(RuntimeError, "validation"):
            with state.run({"test": "failed"}):
                raise RuntimeError("validation")
        self.assertFalse(marker.exists())
        self.assertFalse(run(4, 3)["incremental"]["warm"])
        (state.slot / "ready/0/extra").write_text("untrusted")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            run(5, 4)
        self.assertFalse(marker.exists())
