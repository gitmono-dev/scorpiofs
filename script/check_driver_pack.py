#!/usr/bin/env python3
"""After timing, prove cold recovery using only declared Buck2 outputs."""

import json
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time

import build_action as ac
from stage1_hook import workload
from stage1_packed import unpack, require, FORMAT, LIBRARY


def check(run, last=20):
    require(0 <= last <= 20, "invalid final step")
    root = run / "cell/buck-out/privategraph/art/root/__wt__driver__"
    public = json.loads((run / "cell/public.json").read_bytes())
    steps = [json.loads((run / f"{i}.json").read_bytes()) for i in range(last + 1)]
    labels = {x["driver"]: x for x in steps}
    verified = {}
    for file in sorted(root.glob("*/driver.json")):
        if file.parent.name == "output_artifacts":
            continue
        dep = json.loads(file.read_bytes())
        digest = dep["sha256"]
        require(
            digest in labels and dep["encoding"] == FORMAT and LIBRARY.fullmatch(dep["name"]),
            "unexpected driver receipt",
        )
        row = labels[digest]
        artifact = root / dep["packed_sha256"][:16] / (dep["name"] + ".zst")
        require(
            artifact.is_file()
            and artifact.stat().st_size == dep["packed_size"] == row["packed_size"],
            "missing cold artifact",
        )
        with tempfile.TemporaryDirectory(dir=run) as scratch:
            fresh = Path(scratch) / dep["name"]
            start = time.monotonic()
            unpack(artifact, fresh, dep)
            elapsed = time.monotonic() - start
            require(ac.digest(fresh) == digest, "restored driver bytes differ")
            env = dict(
                public["env"],
                LD_LIBRARY_PATH=scratch + ":" + public["runtime_lib"],
                LD_BIND_NOW="1",
            )
            for member, revision in enumerate(row["revisions"]):
                exe = run / f"rustc-{row['i']}-{member}"
                require(ac.digest(exe) == row["leaf"][member], "lost executable")
                result = sp.check_output([exe, "--scorpio-workspace"], env=env)
                require(result == workload(member, revision)[1].encode(), "wrong private marker")
            require(
                sp.check_output([exe, "--version"], env=env).startswith(b"rustc 1.98.0-dev"),
                "wrong release",
            )
            verified[digest] = dict(
                step=row["i"],
                compressed=dep["packed_size"],
                size=dep["size"],
                restore_s=elapsed,
                programs=16,
            )
            print(digest[:10], verified[digest], flush=True)
    require(verified.keys() == labels.keys(), "incomplete cold restoration")
    (run / "cold.json").write_text(json.dumps(verified, indent=2) + "\n")
    print("recovered", len(verified), "libraries", flush=True)


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True), *[int(n) for n in sys.argv[2:]])
