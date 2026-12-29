"""Local Buck2 integration. Pass BUCK2=/absolute/path/to/buck2 if needed."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

BUCK2 = os.environ.get("BUCK2") or shutil.which("buck2")


@unittest.skipUnless(BUCK2, "requires a local Buck2 binary")
class GroupTest(unittest.TestCase):
    def test_explicit_shared_plan_and_private_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copyfile(
                Path(__file__).with_name("scorpio_action.bzl"), root / "scorpio_action.bzl"
            )
            (root / ".buckroot").touch()
            (root / ".buckconfig").write_text("[cells]\n  root = .\n")
            (root / "runner.py").write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "def arg(n): return Path(sys.argv[sys.argv.index('--'+n)+1])\n"
                "plan=arg('plan')\n"
                "with Path('events').open('a') as f: f.write(plan.name+'\\n')\n"
                "arg('output').write_bytes(plan.read_bytes())\n"
            )
            (root / "BUCK").write_text(
                'load("//:scorpio_action.bzl", "scorpio_rustc_group")\n'
                'scorpio_rustc_group(name="app", runner="runner.py", modules=[], '
                'members={"base":"common.json", "fork":"common.json", '
                '"private":"private.json"})\n'
            )
            (root / "common.json").write_text('{"id":42}')
            cmd = [
                str(Path(BUCK2).resolve()),
                "build",
                "--no-buckd",
                "--show-full-output",
                "//:app-base",
                "//:app-fork",
                "//:app-private",
            ]
            for private in (42, 43):
                # Even byte-identical files at distinct paths stay separate.
                (root / "private.json").write_text('{"id":%s}' % private)
                (root / "events").write_text("")
                result = subprocess.run(
                    cmd,
                    cwd=root,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])
                counts = (root / "events").read_text().splitlines()
                if private == 42:
                    self.assertCountEqual(counts, ["common.json", "private.json"])
                else:
                    self.assertEqual(counts.count("private.json"), 1)
                    self.assertLessEqual(counts.count("common.json"), 1)
                values = {}
                for line in result.stdout.splitlines():
                    if "//:app-" in line:
                        name, path = line.split(maxsplit=1)
                        values[name.split("-")[-1]] = json.loads(Path(path).read_bytes())["id"]
                self.assertEqual(values, dict(base=42, fork=42, private=private))


if __name__ == "__main__":
    unittest.main()
