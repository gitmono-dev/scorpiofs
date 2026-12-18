#!/usr/bin/env python3
"""Local Buck2 consumer for update_worktrees.py. No persistent daemon or CI credentials."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--results", type=Path, required=True,
                   help="private, fresh invocation directory outside the source")
    p.add_argument("targets", nargs="+")
    args = p.parse_args()
    idx = os.environ["SCORPIO_VIEW_INDEX"]
    if (not re.fullmatch("[0-9]{1,2}", idx) or not args.binary.is_absolute()
            or not all(re.fullmatch(r"//[A-Za-z0-9_./-]*:[A-Za-z0-9_.+-]+", t)
                       and ".." not in t.split("/") for t in args.targets)):
        p.error("expected numeric index, absolute buck2 path and explicit //pkg:target labels")
    results = args.results.resolve(strict=True)
    if (results.stat().st_uid != os.getuid() or results.stat().st_mode & 0o077
            or results.is_relative_to(Path.cwd())):
        p.error("expected a private result directory outside the source")
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME")
           if k in os.environ}
    attempt = "scorpio-" + uuid.uuid4().hex
    cmd = [args.binary, "--isolation-dir", attempt, "build", "--no-buckd",
           "--console=simple", "--show-json-output", "--", *args.targets]
    generated = Path("buck-out")
    # Never remove a checked-out or replayed buck-out, including a symlink.
    generated.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=results, prefix=".home-") as home:
            artifacts = json.loads(subprocess.check_output(cmd, env=dict(env, HOME=home)))
        if not artifacts or len(artifacts) != len(set(args.targets)):
            raise ValueError("expected one output for every target")
        root = (generated / attempt).resolve(strict=True)
        if not root.is_relative_to(Path.cwd()):
            raise ValueError("output root escaped the view")
        with tempfile.TemporaryDirectory(dir=results) as temp:
            dest = Path(temp) / "outputs"
            dest.mkdir()
            manifest = {}
            for i, (target, name) in enumerate(sorted(artifacts.items())):
                path = Path(name).resolve(strict=True)
                if not path.is_relative_to(root) or not path.is_file():
                    raise ValueError("expected a regular output under this isolation directory")
                copy = dest / str(i)
                shutil.copyfile(path, copy)
                with copy.open("rb") as f:
                    manifest[target] = dict(file=copy.name,
                                            sha256=hashlib.file_digest(f, "sha256").hexdigest())
            (dest / "manifest.json").write_text(json.dumps(dict(
                attempt=attempt, targets=manifest, worktree=int(idx))))
            dest.rename(results / idx)
    finally:
        # The output only existed in this disposable private view.
        shutil.rmtree(generated)


if __name__ == "__main__":
    main()
