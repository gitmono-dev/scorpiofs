"""Stage1 library-only plan, selection, pinning and private-output isolation."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crate_session import CrateStore, RustcSession, StrippedLibrary
import build_action


class DriverTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        self.src = root / "source"
        self.out = root / "out"
        cache = root / "cache"
        cache.mkdir(mode=0o700)
        self.store = CrateStore(cache, "team", "rustc-view-v1")
        host = "x86_64-unknown-linux-gnu"
        target = self.out / host / "stage1-rustc"
        self.lib = target / host / "release/deps/librustc_driver-abc.so"
        self.manifest = self.src / "compiler/rustc/Cargo.toml"
        self.driver = self.src / "compiler/rustc_driver/Cargo.toml"
        self.common = "compiler/rustc_driver/src/lib.rs"
        self.leaf = "compiler/rustc/src/main.rs"
        self.config = self.out / "engine/batch.toml"
        self.cargo = self.out / "engine/bin/cargo"
        self.wrapper = self.out / "bootstrap/debug/rustc"
        self.real = self.out / "engine/bin/rustc"
        for f in (self.lib, self.manifest, self.driver, self.src / "Cargo.lock",
                  self.src / self.common, self.src / self.leaf, self.config,
                  self.cargo, self.wrapper, self.real):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("seed")
        self.xpy = [sys.executable, "x.py", "build", "--stage", "1", "--config",
                    str(self.config), "--build-dir", str(self.out), "compiler/rustc"]
        self.argv = [str(self.cargo), "build", "--target", host, "--locked",
                     "--profile=release", "--manifest-path", str(self.manifest)]
        self.env = dict(CFG_COMPILER_BUILD_TRIPLE=host, CFG_COMPILER_HOST_TRIPLE=host,
                        CARGO_NET_OFFLINE="true", RUSTC_STAGE="0", PWD=str(self.src),
                        CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target),
                        RUSTC_REAL=str(self.real), RUSTC=str(self.wrapper),
                        RUSTC_WRAPPER=str(self.wrapper))
        self.plan = dict(argv=self.argv, env=self.env, profile="sealed-v1", strip_debug=False)
        self.dest = root / "result"

    def session(self, **overrides):
        return RustcSession(
            self.store, self.src, self.out, self.xpy, str(self.lib.relative_to(self.out)),
            self.leaf, [str(self.real), self.leaf, "--out-dir", ".", "--extern",
                        "rustc_driver=" + str(self.lib)], "app", {}, {"PRIVATE": "1"},
            [self.common], **overrides)

    def test_opt_in_and_domain(self):
        plain = self.session()
        self.assertEqual(plain.producer, self.xpy)
        self.assertIsNone(plain.driver)
        session = self.session(stage1_driver=self.plan)
        self.assertEqual(session.producer,
                         self.argv + ["-p", "rustc-main", "-p", "rustc_driver", "--lib"])
        self.assertEqual(session.producer_env, self.env)
        self.assertEqual(session.leaf_env, {"PRIVATE": "1"})
        self.assertNotEqual(plain.shared, session.shared)
        key = build_action.key(session.shared)
        for edits in ({"profile": "sealed-v2"}, {"env": dict(self.env, RUSTFLAGS="-O")}):
            other = self.session(stage1_driver=dict(self.plan, **edits))
            self.assertNotEqual(key, build_action.key(other.shared))

    def test_decline_incompatible_views_and_target_overrides(self):
        for key in ("CARGO_BUILD_BUILD_DIR", "RUSTC_REAL", "RUSTC_STAGE", "RUSTC_WRAPPER",
                    "CFG_COMPILER_HOST_TRIPLE", "CARGO_NET_OFFLINE", "PWD"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.session(stage1_driver=dict(self.plan, env=dict(self.env, **{key: "bad"})))
        for option in ("--target-dir=other", "--workspace", "--all-targets",
                       "--config", "--lib", "-pother", "--bin", "--manifest-path=else"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.session(stage1_driver=dict(self.plan, argv=self.argv + [option]))
        self.xpy[self.xpy.index("1")] = "2"
        with self.assertRaises(ValueError):
            self.session(stage1_driver=self.plan)

    def test_changed_inputs_rejected_before_execution(self):
        for path in (self.config, self.wrapper, self.cargo, self.manifest, self.driver,
                     self.src / "Cargo.lock"):
            session = self.session(stage1_driver=self.plan)
            path.write_text("changed")
            with self.subTest(path=path), patch("subprocess.run") as run:
                with self.assertRaisesRegex(ValueError, "producer inputs changed"):
                    session.build({self.common: b"update"}, b"private", self.dest)
                run.assert_not_called()
            path.write_text("seed")

    def test_decline_stale_or_mutated_public_output(self):
        session = self.session(stage1_driver=self.plan)
        for effect, reason in ((lambda *a, **kw: None, "old library"),
                               (lambda *a, **kw: self.config.write_text("new"), "inputs changed")):
            with patch("subprocess.run", side_effect=effect):
                with self.assertRaisesRegex(ValueError, reason):
                    session.build({self.common: b"edit"}, b"private", self.dest)
            self.assertFalse(self.dest.exists())
            self.assertFalse(list(self.store.root.glob("crates/*/ready")))

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("rustc"), "requires Cargo")
    def test_cargo_keeps_shared_features_without_linking_main(self):
        # The private binary deliberately cannot compile. A missing feature
        # forwarded through the main package also makes the library fail.
        host, = [v.split()[1] for v in subprocess.check_output(
            ["rustc", "-vV"], text=True).splitlines() if v.startswith("host:")]
        if host != self.env["CFG_COMPILER_HOST_TRIPLE"]:
            self.skipTest("fixture requires x86_64 GNU/Linux")
        (self.src / "Cargo.toml").write_text(
            '[workspace]\nmembers=["compiler/rustc","compiler/rustc_driver"]\nresolver="2"\n')
        self.manifest.write_text(
            '[package]\nname="rustc-main"\nversion="0.1.0"\nedition="2021"\n'
            '[dependencies]\nrustc_driver={path="../rustc_driver"}\n'
            '[features]\nllvm=["rustc_driver/llvm"]\n')
        self.driver.write_text(
            '[package]\nname="rustc_driver"\nversion="0.1.0"\nedition="2021"\n'
            '[features]\nllvm=[]\n')
        (self.src / self.common).write_text(
            '#[cfg(not(feature="llvm"))] compile_error!("feature lost");\n')
        (self.src / self.leaf).write_text('compile_error!("unexpected main");\n')
        (self.src / "Cargo.lock").unlink()
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.src, check=True)
        self.cargo.unlink()
        self.cargo.symlink_to(shutil.which("cargo"))
        self.real.unlink()
        self.real.symlink_to(shutil.which("rustc"))
        self.wrapper.write_text('#!/bin/sh\nif [ "$1" = "$0" ]; then shift; fi\n'
                                'exec "$RUSTC_REAL" "$@"\n')
        self.wrapper.chmod(0o700)
        env = {k: os.environ[k] for k in ("HOME", "PATH")}
        session = self.session(stage1_driver=dict(
            self.plan, argv=self.argv + ["--features", "llvm"], env=dict(self.env, **env)))
        subprocess.run(session.producer, env=session.producer_env, cwd=self.src, check=True)
        release = self.lib.parent.parent
        self.assertTrue((release / "librustc_driver.rlib").is_file())
        self.assertFalse((release / "rustc-main").exists())
        session.driver.verify()

    def test_strip_policy_is_explicit_and_separately_keyed(self):
        with self.assertRaisesRegex(ValueError, "strip policy"):
            self.session(stage1_driver=dict(self.plan, strip_debug=True))
        plain = self.session(stage1_driver=self.plan, strip_debug=sys.executable)
        stripped = self.session(stage1_driver=dict(self.plan, strip_debug=True),
                                strip_debug=sys.executable)
        self.assertNotEqual(build_action.key(plain.shared), build_action.key(stripped.shared))

    @unittest.skipUnless(shutil.which("strip") and shutil.which("cc"), "requires binutils and cc")
    def test_strip_to_slot_preserves_cargo_alias_and_matches_bootstrap(self):
        tool = shutil.which("strip")
        subprocess.run(["cc", "-g", "-shared", "-fPIC", "-x", "c", "-", "-o", self.lib],
                       input=b"int value(void) { return 73; }", check=True)
        alias = self.lib.parent / "librustc_driver.so"
        alias.hardlink_to(self.lib)
        raw = self.lib.read_bytes()
        reference = self.lib.parent / "reference.so"
        shutil.copyfile(self.lib, reference)
        subprocess.run([tool, "--strip-debug", reference], check=True)
        expected = reference.read_bytes()
        self.assertNotEqual(raw, expected)
        render = StrippedLibrary(self.lib, tool, {})
        result, info = self.store.require("driver", self.lib.name, lambda: render)
        self.assertEqual(info["sha256"], build_action.digest(reference))
        self.assertEqual(result.read_bytes(), expected)
        self.assertFalse(result.stat().st_mode & 0o222)
        self.assertTrue(alias.samefile(self.lib))
        self.assertEqual(alias.read_bytes(), raw)
        self.assertEqual(self.store.require("driver", self.lib.name, self.fail)[0], result)

    def test_no_partial_library_after_strip_failure(self):
        def fail(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, cmd)

        with patch("subprocess.run", side_effect=fail):
            with self.assertRaises(subprocess.CalledProcessError):
                self.store.require("driver", self.lib.name,
                                   lambda: StrippedLibrary(self.lib, sys.executable, {}))
        self.assertFalse(list(self.store.root.rglob("ready")))
        self.assertFalse(list(self.store.root.rglob(self.lib.name)))
        self.assertEqual(self.lib.read_bytes(), b"seed")
