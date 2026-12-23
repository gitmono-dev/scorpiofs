#!/usr/bin/env python3
"""Summarize successful execve calls for just the compiler in this fixture."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

START = re.compile(r"^\s*(\d+)\s+(?:\d\d:\d\d:\d\d\.\d+\s+)?(.*)$")
EXEC = re.compile(r'execve\("([^"]+)",\s*\[')
CRATE = re.compile(r'"--crate-name",\s*"([\w-]+)"')
OK = re.compile(r"\)\s+= 0\s*$")


def launches(f):
    pending = {}
    for line in f:
        m = START.match(line)
        if m is None:
            continue
        pid, call = m.groups()
        if call.startswith("<... execve resumed>"):
            if pid not in pending:
                raise ValueError("resumed an unknown call")
            call = pending.pop(pid) + call[len("<... execve resumed>") :]
        if not call.startswith("execve("):
            continue
        if "<unfinished ...>" in call:
            if pid in pending:
                raise ValueError("unterminated earlier call")
            pending[pid] = call.split("<unfinished ...>")[0]
            continue
        if not OK.search(call):
            continue
        cmd = EXEC.match(call)
        if cmd is None:
            raise ValueError("truncated exec call")
        yield cmd[1], call
    if pending:
        raise ValueError("incomplete trace")


def classify(path):
    compiler = json.loads(Path("live.json").read_bytes())[0]
    cfg = json.loads(Path("stage.json").read_bytes())["env"]
    path_roles = {cfg[k]: k for k in ("RUSTC_WRAPPER", "RUSTC", "RUSTC_REAL")}
    path_roles[compiler] = "compiler"
    units = Counter()
    roles = Counter()
    engines = Counter()
    other = Counter()
    with path.open("r", encoding="utf8", errors="replace") as f:
        for cmd, line in launches(f):
            name = cmd.rsplit("/", 1)[-1]
            if cmd != compiler:
                if name == "rustc":
                    engines[path_roles.get(cmd, "other_rustc")] += 1
                continue
            engines["compiler"] += 1
            crate = CRATE.search(line)
            if not crate:
                label = next(
                    (
                        v
                        for v in ("-vV", "--version", "--print", "-Vv", "-V")
                        if '"' + v + '"' in line
                    ),
                    "other",
                )
                other[label] += 1
                continue
            k = crate[1]
            if k == "witness":
                role = "thir" if "-Zunpretty=thir-flat" in line else "metadata"
            elif k == "scorpio_leaf":
                role = "codegen"
            elif k == "rustc_main":
                role = "bridge"
            elif k == "___" or "--print" in line:
                role = "discovery"
            else:
                role = "public"
                units[k] += 1
            roles[role] += 1
    with path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return dict(
        engines=dict(engines),
        roles=dict(roles),
        other=dict(other),
        units=dict(units),
        trace_sha=sha,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("file", nargs="+", type=Path)
    args = ap.parse_args()
    print(json.dumps({p.stem: classify(p) for p in args.file}, sort_keys=True, indent=1))


if __name__ == "__main__":
    main()
