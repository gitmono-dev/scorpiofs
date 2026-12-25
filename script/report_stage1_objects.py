#!/usr/bin/env python3
"""Audit object reuse candidates over the predecessor in each step, separately from actual cache hits."""

import csv
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys


def member_stats(value):
    # Avoid filename matching: Rust can change a member name with the enclosing crate.
    result = []
    for name, (n, h) in value["members"].items():
        if name.endswith(".rcgu.o"):
            if not (isinstance(n, int) and n > 0 and re.fullmatch(r"[0-9a-f]{64}", h)):
                raise ValueError("invalid codegen member")
            result.append((n, h))
    return result


def candidate(old, new):
    lhs, rhs = member_stats(old), member_stats(new)
    overlap = Counter(lhs) & Counter(rhs)
    return dict(
        same_metadata=int(old["rmeta"] == new["rmeta"]),
        same_archive=int(old["archive"] == new["archive"]),
        same_sequence=int(bool(rhs) and lhs == rhs),
        objects=len(rhs),
        equal_objects=sum(overlap.values()),
        bytes=sum(n for n, _ in rhs),
        equal_bytes=sum(n * t for (n, _), t in overlap.items()),
    )


def audit(path, history):
    prior = {}
    for i, rev in enumerate(history):
        point = json.loads((path / f"{i}.json").read_bytes())
        raw = (path / f"{i}.audit").read_bytes()
        current = json.loads(raw)
        if point["i"] != i or point["commit"] != rev or len(rev) != 40:
            raise ValueError("other history")
        if i:
            direct = set(point["forecast"]["direct"])
            if set(current) != (set(point["dirty"]) - {"rustc_driver"}):
                raise ValueError("incomplete evidence")
            for name, v in sorted(current.items()):
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name not in prior:
                    raise ValueError("unknown unit")
                prev = prior[name]
                yield dict(
                    step=i,
                    commit=rev,
                    crate=name,
                    role="direct" if name in direct else "downstream",
                    archive=v["archive"],
                    metadata=v["rmeta"],
                    previous_metadata=prev["rmeta"],
                    **candidate(prev, v),
                    evidence=hashlib.sha256(raw).hexdigest(),
                )
        prior.update(current)


def extract(path, history, dest):
    rows = list(audit(path, history))
    with dest.open("x", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    by_role = Counter(d["role"] for d in rows)
    summary = {
        k: sum(r[k] for r in rows if r["role"] == "downstream")
        for k in (
            "same_metadata",
            "same_sequence",
            "same_archive",
            "objects",
            "equal_objects",
            "bytes",
            "equal_bytes",
        )
    }
    print(dict(by_role), summary)


if __name__ == "__main__":
    extract(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes()), Path(sys.argv[3]))
