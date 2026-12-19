"""Local cross-process action cache tests, independent of Buck2 availability."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import build_action as action


class SharedActionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir(mode=0o700)
        self.source = self.root / "test"
        self.source.write_text("shared")
        self.calls = self.root / "calls"
        self.tool = self.root / "tool"
        self.tool.write_text("""#!/usr/bin/python3
from pathlib import Path
import os, sys, time
with open(sys.argv[1], "a") as f:
    f.write("started\\n")
p = Path("out")
p.write_text(Path("src/data").read_text() + os.getenv("EXTRA", ""))
p.chmod(0o755)
if Path(sys.argv[1]+".hold").exists():
    time.sleep(.5)
if Path(sys.argv[1]+".fail").exists():
    sys.exit(9)
""")
        self.tool.chmod(0o700)

    def argv(self, slot, *, scope="team", platform="toolchain-v1", env="",
             source=None, logical="src/data", disabled=False):
        folder = self.root / str(slot)
        folder.mkdir(exist_ok=True)
        cache = [] if disabled else ["--cache", self.cache, "--scope", scope, "--platform", platform]
        return [sys.executable, "-IB", action.__file__, "--tool", self.tool,
                "--input", logical, source or self.source, "--env", "EXTRA", env,
                "--output", folder / "binary", *cache, "--", self.calls]

    def invoke(self, slot, **kwargs):
        return json.loads(subprocess.check_output(self.argv(slot, **kwargs), timeout=10))

    def failed(self, slot, **kwargs):
        proc = subprocess.run(self.argv(slot, **kwargs), capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.root / str(slot) / "binary").exists())

    def test_two_overlapping_cold_roots_and_later_parent(self):
        self.calls.with_suffix(".hold").touch()
        with subprocess.Popen(self.argv("fork"), stdout=subprocess.PIPE) as leader:
            limit = time.monotonic() + 5
            while not self.calls.exists() and time.monotonic() < limit:
                time.sleep(.01)
            self.assertIsNone(leader.poll())
            joined = self.invoke("sibling")
            first = json.loads(leader.communicate(timeout=10)[0])
        self.assertEqual(first["status"], "executed")
        self.assertEqual(joined["status"], "joined")
        self.assertGreater(joined["wait_s"], 0)
        self.assertEqual(first["action"], joined["action"])
        fork = self.root / "fork/binary"
        sibling = self.root / "sibling/binary"
        self.assertTrue(os.access(sibling, os.X_OK))
        self.assertFalse(fork.samefile(sibling))
        self.assertEqual(fork.read_text(), "shared")
        fork.write_text("private")
        self.assertEqual(sibling.read_text(), "shared")
        another = self.root / "other"
        another.write_bytes(self.source.read_bytes())
        parent = self.invoke("parent", source=another)
        self.assertEqual(parent["status"], "hit")
        self.assertEqual(first["action"], parent["action"])
        self.assertEqual((self.root / "parent/binary").read_text(), "shared")
        self.assertEqual(self.calls.read_text().splitlines(), ["started"])

    def test_key_binds_inputs_environment_tool_platform_and_scope(self):
        keys = [self.invoke(0), self.invoke(1, scope="other"),
                self.invoke(2, platform="new"), self.invoke(3, env="x")]
        self.source.write_text("private")
        keys.append(self.invoke(4))
        self.source.chmod(0o700)
        keys.append(self.invoke(5))
        with self.tool.open("a") as f:
            f.write("# another version\n")
        keys.append(self.invoke(6))
        self.assertEqual(len({e["action"] for e in keys}), 7)
        self.assertEqual({e["status"] for e in keys}, {"executed"})
        self.assertEqual(len(list(self.cache.glob("*/objects/*"))), 4)
        self.assertEqual((self.root / "3/binary").read_text(), "sharedx")
        self.assertEqual((self.root / "4/binary").read_text(), "private")

    def test_adaptive_private_then_concurrent_and_warm(self):
        def cli(i):
            args = self.argv(i)
            args[3:3] = ["--adaptive", "--family", "//:app"]
            return args

        def call(i):
            return json.loads(subprocess.check_output(cli(i), timeout=10))

        for i in range(action._PRIVATE_AFTER):
            self.source.write_text(f"fork {i}")
            self.assertEqual(call(i)["status"], "executed")
        self.source.write_text("one-off")
        first = call("private")
        self.assertEqual(first["status"], "private")
        self.assertTrue(os.access(self.root / "private/binary", os.X_OK))
        self.assertEqual((self.root / "private/binary").read_text(), "one-off")
        self.assertEqual(len(list(self.cache.glob("*/actions/*"))), action._PRIVATE_AFTER)

        self.source.write_text("shared again")
        self.calls.unlink()
        self.calls.with_suffix(".hold").touch()
        with subprocess.Popen(cli("first"), stdout=subprocess.PIPE) as leader:
            until = time.monotonic() + 5
            while not self.calls.exists() and time.monotonic() < until:
                time.sleep(.01)
            follower = call("second")
            result = json.loads(leader.communicate(timeout=10)[0])
        self.assertEqual((result["status"], follower["status"]), ("executed", "joined"))
        self.assertEqual(call("late")["status"], "hit")
        self.assertEqual((self.root / "late/binary").read_text(), "shared again")
        self.assertEqual(self.calls.read_text(), "started\n")
        self.calls.with_suffix(".hold").unlink()
        self.source.write_text("probe after demand")
        self.assertEqual(call("again")["status"], "executed")

    def test_adaptive_never_skips_existing_hits(self):
        first = self.invoke(0)
        args = self.argv(1)
        args[3:3] = ["--adaptive", "--family", "//:lib"]
        second = json.loads(subprocess.check_output(args, timeout=10))
        self.assertEqual(second["action"], first["action"])
        self.assertEqual(second["status"], "hit")

    def test_adaptive_refuses_linked_hint(self):
        def cli(i):
            args = self.argv(i)
            args[3:3] = ["--adaptive", "--family", "//:app"]
            return args

        subprocess.check_output(cli(0), timeout=10)
        hint, = (p for p in self.cache.glob("*/traffic/*") if p.name != "active")
        outside = self.root / "other"
        outside.write_bytes(b"original")
        hint.unlink()
        hint.hardlink_to(outside)
        result = subprocess.run(cli(1), capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "1/binary").exists())
        self.assertEqual(outside.read_bytes(), b"original")

    def test_partial_failure_and_retry(self):
        fail = self.calls.with_suffix(".fail")
        fail.touch()
        self.failed(0)
        self.assertFalse(list(self.cache.glob("*/actions/*/entry")))
        self.assertFalse(list(self.cache.glob("*/objects/*")))
        fail.unlink()
        self.assertEqual(self.invoke(1)["status"], "executed")
        self.assertEqual(self.invoke(2)["status"], "hit")

    def test_corrupt_record_and_blob_fail_closed(self):
        self.invoke(0)
        manifest = next(self.cache.glob("*/actions/*/entry"))
        original = manifest.read_bytes()
        manifest.chmod(0o600)
        manifest.write_bytes(original.replace(b"493", b"420"))
        self.failed(1)
        manifest.write_bytes(original)
        blob = next(self.cache.glob("*/objects/*"))
        blob.chmod(0o600)
        blob.write_bytes(b"poison")
        self.failed(2)

    def test_private_permissions_no_traversal_and_no_output_symlink(self):
        self.cache.chmod(0o755)
        self.failed("public")
        self.cache.chmod(0o700)
        for logical in ("/absolute", "../out", "out", "out/nested", "a//b"):
            self.failed(0, logical=logical)
        link = self.root / "link"
        link.symlink_to(self.source)
        self.failed(0, source=link)
        self.tool.write_text("#!/bin/sh\nln -s src/data out\n")
        self.failed(1)
        self.assertFalse(list(self.cache.glob("*/actions/*/entry")))

    def test_disabled_runs_each_time(self):
        for i in range(2):
            self.assertEqual(self.invoke(i, disabled=True)["status"], "bypass")
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)
        self.assertFalse(list(self.cache.iterdir()))


if __name__ == "__main__":
    unittest.main()
