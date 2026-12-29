#!/usr/bin/env python3
"""Validate a same-input experiment that starts with an empty action cache."""

from pathlib import Path
import argparse
import json

from bench_stage1_publish_plan import plan
from report_stage1_public import (
    DIGEST,
    check,
    data,
    read_case,
    sha,
    write_csv,
)
from report_stage1_kernel import sealed, validate_run
from report_stage1_storage import pressure_metrics


def published(root, record, expected):
    name = record["case"][3]
    directory = root / "receipts"
    ready = directory / (name + ".cache.json")
    empty = directory / (name + ".empty.json")
    check(
        record["cache"] == sha(ready) and record["empty"] == sha(empty),
        "unverified cache inventory",
    )
    check(
        data(empty) == dict(case=record["case"][0], items=0, scope=name),
        "not a fresh action namespace",
    )
    contents = data(ready)
    check(len(contents) == 224 and set(contents) == expected, "wrong final action set")
    size = 0
    for key, pair in contents.items():
        check(DIGEST.fullmatch(key) and len(pair) == 2, "invalid entry")
        for length, digest in pair:
            check(
                type(length) is int and length > 0 and DIGEST.fullmatch(digest),
                "unsealed action file",
            )
            size += length
    return size


def collect(root, partial=False):
    shared, snapshot, image = sealed(root)
    manifest = root / "publish.sha256"
    proof = sha(manifest)
    tools = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, sep, key = line.partition("  ")
        check(sep and DIGEST.fullmatch(digest) and key not in tools, "bad publication seal")
        tools[key] = digest
    check(
        tools["kernel.sha256"] == shared
        and tools["publish-plan.json"] == sha(root / "publish-plan.json"),
        "wrong measurement tools",
    )
    version = sha(root / "freeze.sha256")
    bootstrap = sha(root / "bootstrap.sha256")
    history = data(root / "commits.json")
    policy = plan()
    check(
        history == data(Path(__file__).with_name("fixtures") / "stage1-chain.json")
        and data(root / "publish-plan.json") == policy,
        "unplanned workload",
    )
    anchor = next(c for c in data(root / "protocol.json")["horizontal"][0] if c[0] == "scv1")
    control = read_case(root, anchor, history, version, bootstrap)[0]
    rows, points, tags = [], [], []
    for group in policy["groups"]:
        for item in group:
            args = item["case"]
            name = args[0]
            receipt = root / "receipts" / (name + ".done.json")
            if partial and not receipt.is_file():
                continue
            check(name not in tags, "duplicate execution")
            tags.append(name)
            r, steps, events = read_case(
                root,
                args,
                history,
                version,
                bootstrap,
                storage_validator=validate_run(item, shared, snapshot, image),
            )
            record = data(receipt)
            check(
                record["publication"] == proof
                and r["identity"] == control["identity"]
                and r["restored"] == 0
                and r["public"] == 224
                and r["leaf"] == 320
                and len(events) == 224
                and all(e["cache"] == "published" for e in events),
                "not the same workload or public actions were skipped",
            )
            keys = set()
            for i in range(1, 21):
                events = data(root / "lab" / name / (str(i) + ".json"))["events"]
                keys.update(e["key"] for e in events if e["event"] == "buck_public")
            r["cache_bytes"] = published(root, record, keys)
            info = data(root / (name + ".layout.json"))
            r.update(client=item["binary"], reuse_base=0)
            r.update(pressure_metrics(info, args[-1]))
            rows.append(r)
            points.extend(steps)
    if not partial:
        check(
            data(root / "publish-all.json")
            == dict(seal=proof, plan=sha(root / "publish-plan.json"), results=tags),
            "incomplete publication run",
        )
    return rows, points


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--partial", action="store_true")
    args = ap.parse_args()
    rows, points = collect(args.root, args.partial)
    check(rows, "no publication measurements")
    args.out.mkdir()
    write_csv(args.out / "publish.csv", rows)
    write_csv(args.out / "publish-rounds.csv", points)
    print(json.dumps(dict(trials=len(rows), rounds=len(points), complete=not args.partial)))
