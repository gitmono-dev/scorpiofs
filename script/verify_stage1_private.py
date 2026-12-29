#!/usr/bin/env python3
"""Verify byte equivalence per commit before reporting stage1 replay counters."""

import json
import sys
from pathlib import Path
from statistics import mean


def measure(folder, chain):
    if not __debug__:
        raise SystemExit("Assertions required")
    rounds = []
    for i, commit in enumerate(chain):
        d = json.loads((folder / f"{i}.json").read_bytes())
        assert d["i"] == i and d["commit"] == commit
        assert len(set(d["leaf"])) == len(d["leaf"]) == len(d["revisions"]) == 16
        owners = [v for v in d["executed"] if type(v) is int]
        assert len(owners) == len(set(owners)) and all(0 <= n < 16 for n in owners)
        assert len(d["executed"]) == d["sessions"]
        assert d["sessions"] - len(owners) == d["executed"].count("driver") <= 1
        # Skipped actions return a previous receipt. Count only new runner events.
        d["compiles"] = sum(d["status"][v] in ("executed", "private") for v in owners)
        d["hits"] = sum(d["status"][v] in ("hit", "joined", "replayed") for v in owners)
        assert d["compiles"] + d["hits"] == len(owners)
        d["skipped"] = 16 - len(owners)
        d["targets"] = len(d["dirty"])
        d["read_GiB"], d["write_GiB"] = [v / 2**30 for v in d["io"]]
        assert min(d["io"]) >= 0 and 0 < d["build"] <= d["wall"] <= d["synced"]
        if i:
            d["edits"] = sum(
                x != y for x, y in zip(rounds[-1]["revisions"], d["revisions"], strict=True)
            )
        rounds.append(d)
    return rounds


def compare(folders):
    commits = Path(__file__).with_name("fixtures") / "stage1-chain.json"
    chain = json.loads(commits.read_bytes())
    assert len(chain) == 21
    reference = None
    totals = []
    for folder in folders:
        rounds = measure(folder, chain)
        current = [
            [
                d[k]
                for k in (
                    "tree",
                    "projection",
                    "crates",
                    "files",
                    "dirty",
                    "revisions",
                    "driver",
                    "leaf",
                )
            ]
            for d in rounds
        ]
        if reference is None:
            reference = current
        if reference != current:
            mismatch = [i for i, line in enumerate(current) if line != reference[i]]
            raise ValueError(f"{folder}: mismatched inputs, targets or outputs at {mismatch}")
        data = rounds[1:]
        fields = [
            "wall",
            "build",
            "synced",
            "read_GiB",
            "write_GiB",
            "edits",
            "targets",
            "compiles",
            "hits",
            "skipped",
        ]
        row = {k: sum(d[k] for d in data) for k in fields}
        row["peak_GiB"] = max(d["mem"][0] for d in data) / 2**30
        row["anon_sampled_GiB"] = max(d["anon"] for d in data) / 2**30
        totals.append(row)
    for p, d in zip(folders, totals):
        print(p.name, json.dumps(d))
    if len(folders) == 4:
        print("mean for outer two then inner two (specify ABBA order)")
        print(
            json.dumps(
                {k: [mean([totals[i][k], totals[3 - i][k]]) for i in (0, 1)] for k in totals[0]}
            )
        )


if __name__ == "__main__":
    if not sys.argv[1:]:
        raise SystemExit("usage: verify_stage1_private.py LAB/LABEL ...")
    compare(list(map(Path, sys.argv[1:])))
