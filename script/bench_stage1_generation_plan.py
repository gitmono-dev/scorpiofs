#!/usr/bin/env python3
"""Predeclare paired blocks, validate complete raw runs and verify binaries.

For the isolated generation experiment only. A fresh case has a new source
and an empty public cache, a reuse case has a prepared source and a complete
public cache. Every case starts with 16 new private worktrees and cold private
outputs. Do not compare the two strata as a causal cache experiment.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import tempfile

from bench_stage1_generations import fingerprint, read, validate
from stage1_checkout import check

HISTORY = Path(__file__).with_name("fixtures") / "stage1-chain.json"


def plan(seed):
    check(re.fullmatch("[a-z]+", seed), "expected a named warm store")
    groups = []
    # Fixed before measurement. Each order occurs three times per stratum,
    # each cache state runs first in three blocks. Never sort by wall time.
    for i, (reverse, prewarm) in enumerate(
        [
            (False, False),
            (True, True),
            (False, True),
            (True, False),
            (True, False),
            (False, True),
        ],
        1,
    ):
        for warm in [prewarm, not prewarm]:
            pair = []
            for layer in [warm != reverse, warm == reverse]:
                label = ("hot" if warm else "new") + ("lf" if layer else "sc") + str(i)
                pair.append(
                    dict(
                        label=label,
                        kind="layerfs" if layer else "erofs",
                        store=seed if warm else label,
                    )
                )
            groups.append(dict(block=i, state="reuse" if warm else "fresh", pair=pair))
    return dict(schema=1, chain=fingerprint(HISTORY), groups=groups)


def prove(home, label):
    check(re.fullmatch(r"[a-z]+[0-9]+", label), "unsafe case label")
    history = read(HISTORY)
    work = home / "lab" / label
    rows = [read(work / f"{i}.json") for i in range(len(history))]
    validate(rows, history)
    receipts = read(home / "proof" / (label + ".proof.json"))
    for i, row in enumerate(rows):
        name = f"{i}.json"
        check(fingerprint(work / name) == receipts[name], "changed evidence")
        check([receipts[f"rustc-{i}-{j}"] for j in range(16)] == row["leaf"], "wrong binary")
    layout = read(home / (label + ".layout.json"))
    clock = read(home / (label + ".times.json"))
    calibration = clock["plan"]
    cfg = layout["config"]
    check(
        layout["complete"]
        and not layout["provision_only"]
        and layout["label"] == label
        and calibration["label"] == label
        and len(cfg["mounts"]) == 16,
        "incomplete fixture",
    )
    layer = cfg["kind"] == "layerfs"
    check(
        cfg["kind"] in ("erofs", "layerfs")
        and not cfg["writeback"]
        and all(
            (m[:2] == ["fuse", "layerfs"] if layer else m[0] == "overlay")
            for m in cfg["mounts"]
        ),
        "wrong mount",
    )
    check(
        calibration["bootstrap"] == fingerprint(home / "bootstrap.sha256")
        and calibration["scripts"] == fingerprint(home / "freeze.sha256")
        and calibration["kind"] == cfg["kind"]
        and calibration["rev"] == "buck2"
        and calibration["index"] == "split"
        and calibration["wave"] == "novel",
        "toolchain or workload drift",
    )
    check(cfg["start"]["snapshot"] == rows[1]["transition"]["base"], "unproved first update")
    for k in ("seconds", "read", "write", "read_ops", "write_ops"):
        error = abs(
            layout["total"][k] - sum(layout[s][k] for s in ("provision", "commands", "persist"))
        )
        check(
            error < 1e-5 and 0 <= clock["edits"][k] <= layout["commands"][k], "counter mismatch"
        )
    measured = rows[1:]
    check(len({x for r in measured for x in r["leaf"]}) == 320, "repeated private result")
    for row in measured:
        for role, key in (("screen", "compiles"), ("combine", "links")):
            (event,) = [e for e in row["events"] if e["event"] == role]
            check(event["members"] == 16 and event[key] == 16, "wrong private action count")
        d = row["transition"]
        check(
            d["mst"]["requests"] == d["fetched"]["meta"]
            and d["mst"]["content_bytes"] == d["fetched"]["content_bytes"]
            and d["links"] + d["written"] >= 1,
            "missing source evidence",
        )
    return clock, layout, rows


def signature(rows):
    """What both file systems and execution orders must reproduce bit for bit."""
    result = []
    for row in rows:
        current = {
            k: row[k]
            for k in ("commit", "tree", "private_inputs", "leaf", "driver", "projection")
        }
        if row["i"]:
            d = row["transition"]
            p = row["propagation"]
            current.update(
                source={
                    k: d[k]
                    for k in (
                        "previous",
                        "base",
                        "target",
                        "changed",
                        "links",
                        "prior",
                        "fetched",
                    )
                },
                public={
                    k: p[k]
                    for k in (
                        "direct",
                        "downstream",
                        "pruned",
                        "materialized",
                        "binding",
                        "driver",
                    )
                },
                actions=sorted(
                    (e["name"], e["key"], e.get("metadata"))
                    for e in row["events"]
                    if e["event"] == "buck_public"
                ),
            )
        result.append(hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest())
    return result


def audit(home, group, case, reference):
    label = case["label"]
    clock, layout, rows = prove(home, label)
    warm = group["state"] == "reuse"
    check(
        layout["config"]["reuse_base"] == warm
        and layout["config"]["kind"] == case["kind"]
        and clock["plan"]["store"] == case["store"],
        "wrong assigned treatment",
    )
    compiled = sum(len(r["dirty"]) for r in rows[1:])
    restored = sum(len(r["public_restored"]) for r in rows[1:])
    check(
        (compiled == 0 and restored > 0 if warm else compiled > 0 and restored == 0),
        "unexpected public cache state",
    )
    seal = signature(rows)
    if reference is not None:
        check(len(reference) == len(seal), "wrong round count")
        for i, (a, b) in enumerate(zip(reference, seal, strict=True)):
            check(a == b, f"input, graph, action or binary mismatch at {label} step {i}")
    print("MATCH", label, compiled, restored, round(clock["edits"]["seconds"], 2), flush=True)
    return seal


def programs(home, cases, dest, jobs):
    from verify_stage1_public import prepare, run_all

    stage = read(home / "stage.json")
    output = []
    check(cases and not dest.exists(), "new verification output required")
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        tools = Path(tmp)
        prepare(home, tools, cases[0], stage)
        for label in cases:
            result = run_all(home, tools, label, stage["env"], jobs)
            if output:
                check(
                    result["members"] == output[0]["members"]
                    and result["driver"] == output[0]["driver"],
                    "different final program",
                )
            output.append(result)
            print("PROGRAMS_OK", label, len(output) * 16, flush=True)
    with dest.open("x") as stream:
        json.dump(output, stream, sort_keys=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "audit", "programs"))
    parser.add_argument("--seed", required=True)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    recipe = plan(args.seed)
    if args.operation == "plan":
        with args.dest.open("x") as stream:
            json.dump(recipe, stream, sort_keys=True)
        return
    home = Path.cwd()
    labels = []
    seal = None
    for group in recipe["groups"]:
        for case in group["pair"]:
            seal = audit(home, group, case, seal)
            labels.append(case["label"])
    if args.operation == "programs":
        programs(home, labels, args.dest, args.jobs)


if __name__ == "__main__":
    main()
