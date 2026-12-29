#!/usr/bin/env python3
"""Compare two ways to verify and detach a trusted Linux build seed."""
import argparse
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time

from build_policy import private_dir
from build_view import copy_seed, seal
from update_worktrees import disk


def counters():
    raw = Path("/proc/self/io").read_text().splitlines()
    return {k: int(v) for k, v in (line.split(":") for line in raw)
            if k in ("rchar", "wchar", "read_bytes", "write_bytes", "syscr", "syscw")}


def measure(base, artifact, expected, parent, rounds, jobs):
    private_dir(parent)
    if parent.resolve().is_relative_to(base.resolve()) or base.is_symlink():
        raise ValueError("use separate source and scratch directories")
    if not re.fullmatch("[0-9a-f]{64}", expected) or not 1 <= rounds <= 25:
        raise ValueError("expected a SHA-256 seal and 1 to 25 rounds")
    rows = []
    for n in range(rounds):
        methods = ("cp", "stream") if n % 2 == 0 else ("stream", "cp")
        for method in methods:
            with tempfile.TemporaryDirectory(dir=parent) as tmp:
                dest = Path(tmp) / "out"
                before = counters()
                start = time.monotonic()
                if method == "cp":
                    if seal(base, artifact, jobs) != expected:
                        raise ValueError("untrusted build output")
                    subprocess.run(["cp", "-a", "--reflink=auto", "--", base, dest], check=True)
                else:
                    copy_seed(base, dest, artifact, expected)
                allocated = disk(dest)
                elapsed = time.monotonic() - start
                delta = {k: v - before[k] for k, v in counters().items()}
                # Check the result outside the measured copy window.
                if (seal(dest, artifact, jobs) != expected
                        or (dest / artifact).samefile(base / artifact)):
                    raise ValueError("invalid or aliased copy")
                rows.append(dict(method=method, trial=n + 1, seconds=elapsed,
                                 allocated=allocated, **delta))
    if seal(base, artifact, jobs) != expected:
        raise ValueError("seed changed during benchmark")
    medians = {method: {k: statistics.median(row[k] for row in rows if row["method"] == method)
                        for k in ("seconds", "allocated", *delta)}
               for method in ("cp", "stream")}
    return dict(rows=rows, medians=medians)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--expected-seal", required=True)
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--verify-jobs", type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("run as an ordinary user")
    print(json.dumps(measure(args.base, args.artifact, args.expected_seal,
                             args.parent, args.rounds, args.verify_jobs)))
