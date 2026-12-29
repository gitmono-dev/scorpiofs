#!/usr/bin/env python3
"""Validate a separate storage comparison without altering the frozen primary samples."""

import argparse
from pathlib import Path
import json

from bench_stage1_storage_plan import plan
from report_stage1_public import (
    COMMIT,
    DIGEST,
    check,
    data,
    frozen_inputs,
    native_repair,
    read_case,
    sha,
    write_csv,
)
from stage1_pressure import COUNTERS, IO, LEVELS, STEPS


def pressure_metrics(info, kind):
    m = info["pressure"]
    check(m["page_size"] > 0 and set(m["levels"]) == set(STEPS), "missing pressure snapshots")
    for level in m["levels"].values():
        check(
            set(level) == set(LEVELS)
            and all(type(x) is int and x >= 0 for x in level.values()),
            "bad page levels",
        )
    phases = m["phases"]
    check(set(phases) == {*STEPS[1:], "total"}, "incomplete pressure phases")
    service = "layerfs" if kind == "layerfs" else "scorpio"
    names = (
        set() if kind == "erofs" else {service} if service == "layerfs" else {service, "source"}
    )
    for k, phase in phases.items():
        g = phase["guest"]
        check(
            set(g) == set(COUNTERS) and all(type(x) is int and x >= 0 for x in g.values()),
            "bad kernel counters",
        )
        expected = names if k in ("commands", "persist") else set()
        check(set(phase["services"]) == expected, "service drift")
        for io in phase["services"].values():
            check(
                io is None
                or (set(io) == set(IO) and all(type(x) is int and x >= 0 for x in io.values())),
                "bad service counters",
            )
    for key in COUNTERS:
        check(
            sum(phases[k]["guest"][key] for k in STEPS[1:]) == phases["total"]["guest"][key],
            "kernel counters do not reconcile",
        )
    out = dict(page_size=m["page_size"])
    for stage in ("worktrees", "commands", "total"):
        out.update({stage + "_" + k: v for k, v in phases[stage]["guest"].items()})
    io = phases["commands"]["services"].get(service)
    out["service_io_available"] = int(io is not None)
    out.update({"service_" + k: io[k] if io is not None else "" for k in IO})
    for stage in ("worktrees", "commands"):
        out.update({stage + "_" + k: v for k, v in m["levels"][stage].items()})
    for step in ("mst_ready", "mst_final"):
        values = info[step]["source"] if service == "scorpio" and kind != "erofs" else {}
        for k in (
            "objects",
            "object_items",
            "content_bytes",
            "unique_objects",
            "unique_bytes",
            "chunk",
            "meta",
        ):
            out[step + "_" + k] = values[k] if values else ""
        if values:
            freq = values["freq"]
            check(
                sum(freq.values()) == values["unique_objects"]
                and sum(int(k) * n for k, n in freq.items()) == values["object_items"],
                "MST/2 totals drifted",
            )
        out[step + "_sixteen"] = values["freq"].get("16", 0) if values else ""
    return out


def checksums(root):
    frozen_inputs(root)
    native_repair(root)
    manifest = root / "pressure.sha256"
    checks = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, sep, name = line.partition("  ")
        check(sep and DIGEST.fullmatch(digest) and name not in checks, "bad storage seal")
        checks[name] = digest
    for f in (
        "freeze.sha256",
        "repair.sha256",
        "window-pin.json",
        "shelf-pin.json",
        "lean-pin.json",
        "layer-pin.json",
        "storage-plan.json",
    ):
        check(checks.get(f) == sha(root / f), "storage seal drift")
    repair = data(root / "repair-pin.json")
    previous = repair
    for name in ("window", "shelf", "lean"):
        pin = data(root / (name + "-pin.json"))
        check(
            COMMIT.fullmatch(pin["commit"])
            and DIGEST.fullmatch(pin["source_files_sha256"])
            and pin["predecessor"] == previous["scorpio"] != pin["scorpio"]
            and checks[name + "-v1/scorpio"] == pin["scorpio"]
            and checks[name + "-v1/snapshot_source"]
            == pin["snapshot_source"]
            == repair["snapshot_source"],
            "changed executable",
        )
        previous = pin
    return sha(manifest)


def check_storage(item, seal, snapshot):
    def validate(root, info, layout, receipt):
        config = info["config"]
        pin = data(root / (item["binary"] + "-pin.json"))
        check(
            pin.items() <= config["pin"].items() and receipt["storage"] == seal,
            "unknown toolchain",
        )
        check(
            config.get("async_hints", False) == item["deferred"]
            and config["refresh_workers"] == item["workers"],
            "wrong storage policy",
        )
        if layout == "scorpio":
            check(info["mst_ready"]["snapshot"] == snapshot, "different source snapshot")

    return validate


def collect(root, mode="all"):
    check(mode in ("core", "all", "partial"), "invalid collection mode")
    seal = checksums(root)
    protocol = plan()
    check(data(root / "storage-plan.json") == protocol, "unplanned layout comparison")
    history = data(root / "commits.json")
    check(
        history == data(Path(__file__).with_name("fixtures") / "stage1-chain.json"),
        "different commits",
    )
    version = sha(root / "freeze.sha256")
    bootstrap = sha(root / "bootstrap.sha256")
    original = next(
        row for row in data(root / "protocol.json")["horizontal"][0] if row[0] == "scv1"
    )
    control = read_case(root, original, history, version, bootstrap)[0]
    snapshot = data(root / "scv1.layout.json")["mst_ready"]["snapshot"]
    rows, rounds, tags = [], [], []
    groups = protocol["groups"][:4] if mode == "core" else protocol["groups"]
    for group in groups:
        for item in group:
            args = item["case"]
            name = args[0]
            if mode == "partial" and not (root / "receipts" / (name + ".done.json")).is_file():
                continue
            check(name not in tags, "duplicate trial")
            tags.append(name)
            row, points, _ = read_case(
                root,
                args,
                history,
                version,
                bootstrap,
                storage_validator=check_storage(item, seal, snapshot),
            )
            info = data(root / (name + ".layout.json"))
            check(
                row["identity"] == control["identity"]
                and row["restored"] == 224
                and row["public"] == 0
                and row["leaf"] == 320,
                "different work",
            )
            row.update(
                client=item["binary"],
                async_hints=int(item["deferred"]),
                refresh_workers=item["workers"],
            )
            row.update(pressure_metrics(info, args[-1]))
            rows.append(row)
            rounds.extend(points)
    if mode != "partial":
        receipt = data(root / ("pressure-" + mode + ".json"))
        check(
            receipt == dict(seal=seal, plan=sha(root / "storage-plan.json"), results=tags),
            "missing storage trials",
        )
    return rows, rounds


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("output", type=Path)
    ap.add_argument("--mode", choices=["core", "all", "partial"], default="all")
    args = ap.parse_args()
    rows, points = collect(args.root, args.mode)
    check(rows, "no verified trials")
    args.output.mkdir()
    write_csv(args.output / "storage.csv", rows)
    write_csv(args.output / "storage-rounds.csv", points)
    print(
        json.dumps(dict(trials=len(rows), rounds=len(points), complete=args.mode != "partial"))
    )
