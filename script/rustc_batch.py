#!/usr/bin/env python3
"""Buck2 local session entry point for explicit Rust edit plans."""
import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_action import SmallActions
from crate_session import CrateStore, RustcSession


def run(plan, store, output, adaptive, before=None, after=None):
    """Export each executable and its dependency receipt after a verified run."""
    if plan["version"] != 1 or not plan["edits"] or os.path.lexists(output):
        raise ValueError("expected a version 1 plan, nonempty edits and fresh output")
    recipe = dict(plan["recipe"])
    src = Path(recipe.pop("src"))
    out = Path(recipe.pop("out"))
    session = RustcSession(store, src, out, adaptive=adaptive, **recipe)
    with ExitStack() as stack:
        scratch = stack.enter_context(tempfile.TemporaryDirectory(dir=output.parent))
        writer = stack.enter_context(ThreadPoolExecutor(1))
        if adaptive and store.hot:
            session.small = stack.enter_context(SmallActions(store.root, hot=store.hot))
        pending = {}
        def schedule(lib, dep):
            if store.hot and dep["key"] not in pending:
                pending[dep["key"]] = writer.submit(store.persist, lib, dep)

        archive = Path(scratch) / "result.zip"
        manifest = []
        with zipfile.ZipFile(archive, "x") as z:
            for i, edit in enumerate(plan["edits"]):
                if before:
                    before(i)
                exe = Path(scratch) / str(i)
                inputs = {k: v.encode() for k, v in edit["common"].items()}
                lib, receipt = session.build(inputs, edit["leaf"].encode(), exe,
                                             on_dependency=schedule)
                check = edit["check"]
                env = dict(session.env, **check.get("env", {}))
                env["LD_LIBRARY_PATH"] = str(lib.parent) + ":" + plan["runtime_lib"]
                result = subprocess.run([exe.resolve(), *check["args"]], cwd=src,
                                        capture_output=True, env=env, check=True)
                if (not result.stdout.startswith(check["stdout_prefix"].encode())
                        or result.stderr != check["stderr"].encode()):
                    raise ValueError(f"incorrect executable for edit {i}")
                with exe.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != receipt["leaf"]["sha256"]:
                        raise ValueError("executable changed after validation")
                z.write(exe, f"bin/{i}")
                manifest.append(receipt)
                if after:
                    after(i, exe, lib, receipt, result)
            z.writestr("manifest.json", json.dumps(manifest))
        # Only release a receipt after its dependency survives tmpfs teardown.
        for job in pending.values():
            job.result()
        archive.replace(output)


def main(before=None, after=None):
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "output", "cache"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--scope", required=True)
    p.add_argument("--platform", required=True)
    p.add_argument("--crate-tmpfs", type=Path)
    p.add_argument("--crate-casfs", type=Path)
    p.add_argument("--policy", choices=("adaptive", "always"), default="always")
    args = p.parse_args()
    store = CrateStore(args.cache, args.scope, args.platform, tmpfs=args.crate_tmpfs,
                       casfs=args.crate_casfs)
    run(json.loads(args.plan.read_bytes()), store, args.output,
        args.policy == "adaptive", before, after)


if __name__ == "__main__":
    main()
