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
