"""Contracts of the local Rust dependency cache and ordered Buck2 build."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from crate_session import CrateStore
import rustc_batch
import rustc_export
import build_action


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir(mode=0o700)
        self.src = self.root / "source"
        self.src.write_bytes(b"good")

    def store(self, scope="team"):
        return CrateStore(self.cache, scope, "tools-v1")

    def test_concurrent_acquisition_and_later_fork(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def produce():
            calls.append(1)
            started.set()
            self.assertTrue(release.wait(10))
            return self.src

        args = ("identical", "libcommon.rlib", produce)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.store().require, *args)
            self.assertTrue(started.wait(5))
            second = pool.submit(self.store().require, *args)
            release.set()
            result, event = first.result()
            sibling, receipt = second.result()
        self.assertEqual(result, sibling)
        self.assertEqual(event["status"], "executed")
        self.assertIn(receipt["status"], ("hit", "joined"))
        self.assertEqual(self.store().require(*args)[1]["status"], "hit")
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(self.store("other").require(*args)[0], result)
        self.assertEqual(len(calls), 2)
        self.assertFalse(result.samefile(self.src))
        self.assertEqual(result.stat().st_mode & 0o222, 0)

    def test_failure_retry_and_corruption(self):
        store = self.store()
        with self.assertRaises(RuntimeError):
            store.require(1, "libone.so", lambda: self.fail_producer())
        self.assertFalse(list(self.cache.glob("*/crates/*/ready")))
        blob, _ = store.require(1, "libone.so", lambda: self.src)
        blob.chmod(0o600)
        blob.write_bytes(b"evil")
        blob.chmod(0o400)
        for reader in (store, self.store()):
            with self.assertRaises(ValueError):
                reader.require(1, "libone.so", lambda: self.src)

    def test_resident_rejects_same_size_corruption_with_identical_stamp(self):
        store = self.store()
        args = (1, "libone.so", lambda: self.src)
        blob, _ = store.require(*args)
        with patch("crate_session.stamp", return_value=store.last[2]):
            self.assertEqual(store.require(*args)[1]["status"], "resident")
            blob.chmod(0o600)
            blob.write_bytes(b"evil")
            blob.chmod(0o400)
            with self.assertRaisesRegex(ValueError, "changed in an active session"):
                store.require(*args)

    @staticmethod
    def fail_producer():
        raise RuntimeError("build failed")

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_local_replay_private_only_and_revert(self):
        source, out = self.root / "src", self.root / "build"
        source.mkdir()
        out.mkdir()
        (source / "lib.rs").touch()
        (source / "main.rs").write_text("fn main() {}")
        lib = out / "libshared.rlib"
        lib.touch()
        rustc = shutil.which("rustc")
        recipe = dict(src=str(source), out=str(out), common_files=["lib.rs"],
                      producer=[rustc, "--crate-type=rlib", "--crate-name", "shared",
                                "lib.rs", "--out-dir", str(out)],
                      library=lib.name, leaf="main.rs", binary="app",
                      argv=[rustc, "--crate-name", "app", "main.rs", "--extern",
                            "shared=" + str(lib), "--out-dir", str(out)],
                      env={k: os.environ[k] for k in ("PATH", "HOME")}, leaf_env={})

        def edit(version, marker):
            return dict(common={"lib.rs": "pub fn f()->u8{" + str(version) + "}"},
                        leaf='extern crate shared; fn main(){println!("{}-' +
                             marker + '",shared::f());}',
                        check=dict(args=[], stdout_prefix=f"{version}-{marker}\n", stderr=""))

        plan = dict(version=1, recipe=recipe, local_replay=True, runtime_lib=str(out),
                    edits=[edit(1, "a"), edit(1, "a"), edit(1, "b"),
                           edit(1, "a"), edit(2, "a")])
        store = self.store()

        def check(index, path, library, receipt, result):
            snapshots.append((path.stat().st_ino, receipt["leaf"]))

        snapshots = []
        with patch.object(build_action, "_PRIVATE_AFTER", 0):
            rustc_batch.run(plan, store, self.root / "edits.zip", True, after=check)
        self.assertEqual(len(set(i for i, _ in snapshots)), len(plan["edits"]))
        leaves = [r for _, r in snapshots]
        self.assertEqual([x["status"] for x in leaves],
                         ["private", "replayed", "private", "replayed", "private"])
        self.assertEqual(len({x["key"] for x in leaves}), 3)
        self.assertEqual(len({x["sha256"] for x in leaves}), 3)

        def corrupt(index, path, *args):
            if not index:
                path.write_bytes(b"corrupt")

        bad = self.root / "corrupted.zip"
        with patch.object(build_action, "_PRIVATE_AFTER", 0):
            with self.assertRaisesRegex(ValueError, "verification"):
                rustc_batch.run(plan, store, bad, True, after=corrupt)
        self.assertFalse(bad.exists())

        # A shared hit must still reset the admission history. Skipping the
        # lookup changes the decision for the *next* distinct private edit.
        snapshots.clear()
        with patch.object(build_action, "_PRIVATE_AFTER", 1):
            rustc_batch.run(plan, self.store("sibling"), self.root / "shared.zip",
                            True, after=check)
        self.assertEqual([r["status"] for _, r in snapshots][:3], ["executed", "hit", "executed"])

    def test_replay_setting_is_boolean(self):
        with self.assertRaisesRegex(ValueError, "local_replay"):
            rustc_batch.run(dict(version=1, edits=[{}], local_replay="false"),
                            self.store(), self.root / "invalid.zip", True)

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_real_rlib_private_edits_and_changed_dependency(self):
        source = self.root / "project"
        out = self.root / "out"
        source.mkdir()
        out.mkdir()
        (out / "libshared.rlib").touch()
        (source / "lib.rs").touch()
        (source / "main.rs").write_text("fn main() {}")
        compiler = shutil.which("rustc")
        recipe = dict(src=str(source), out=str(out), common_files=["lib.rs"],
                      producer=[compiler, "--crate-name", "shared", "--crate-type", "rlib",
                                "lib.rs", "--out-dir", str(out)],
                      library="libshared.rlib", binary="app", leaf="main.rs",
                      argv=[compiler, "--crate-name", "app", "--edition=2021", "main.rs",
                            "--extern", f"shared={out}/libshared.rlib", "--out-dir", str(out)],
                      env={k: os.environ[k] for k in ("HOME", "PATH")}, leaf_env={})

        def edit(version, local):
            return dict(common={"lib.rs": f"pub fn value() -> u32 {{ {version} }}"},
                        leaf='fn main() { println!("{}-' + local + '", shared::value()); }',
                        check=dict(args=[], stdout_prefix=f"{version}-{local}\n", stderr=""))

        plan = dict(version=1, runtime_lib=str(out), recipe=recipe,
                    edits=[edit(1, "a"), edit(1, "b"), edit(2, "b")])
        dest = self.root / "edits.zip"
        rustc_batch.run(plan, self.store(), dest, True)
        with zipfile.ZipFile(dest) as z:
            events = json.loads(z.read("manifest.json"))
            self.assertEqual([e["dependency"]["status"] for e in events],
                             ["executed", "resident", "executed"])
            self.assertEqual(len({e["leaf"]["key"] for e in events}), 3)
            self.assertEqual(len({e["leaf"]["sha256"] for e in events}), 3)
        results = self.root / "results"
        results.mkdir()
        archive = dest.rename(results / "0")
        (results / "manifest.json").write_text(json.dumps(dict(targets={
            "root//:session": dict(file="0", sha256=build_action.digest(archive))})))
        folder = self.root / "export"
        args = results, "root//:session", 1, folder, "private"
        with self.assertRaises(ValueError):
            rustc_export.export(self.store("other"), *args)
        self.assertFalse(folder.exists())
        rustc_export.export(self.store(), *args)
        self.assertEqual(subprocess.check_output([folder / "bin/private"]), b"1-b\n")
        library = folder / "lib/libshared.rlib"
        self.assertEqual(library.stat().st_nlink, 1)
        library.write_bytes(b"private edits")
        with self.assertRaises(ValueError):
            rustc_export.export(self.store(), *args)
        again = self.root / "again"
        rustc_export.export(self.store(), results, "root//:session", 1, again, "private")
        self.assertEqual(build_action.digest(again / "lib/libshared.rlib"),
                         events[1]["dependency"]["sha256"])
        with archive.open("ab") as f:
            f.write(b"changed")
        with self.assertRaises(ValueError):
            rustc_export.export(self.store(), results, "root//:session", 1,
                                self.root / "tampered", "private")
        bad = self.root / "bad.zip"
        plan["edits"][0]["common"]["extra.rs"] = ""
        with self.assertRaises(ValueError):
            rustc_batch.run(plan, self.store(), bad, True)
        self.assertFalse(bad.exists())
        del plan["edits"][0]["common"]["extra.rs"]
        # A successful no-op must never publish the previous mutable file.
        recipe["producer"] = ["/usr/bin/true"]
        with self.assertRaisesRegex(ValueError, "untouched"):
            rustc_batch.run(plan, self.store(), bad, True)
        self.assertFalse(bad.exists())
