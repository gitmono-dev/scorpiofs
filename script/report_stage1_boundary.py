#!/usr/bin/env python3
"""Audit a frozen replay. Require all matched cells before printing comparisons."""

import argparse
from collections import Counter
import csv
import json
from math import exp, log
from pathlib import Path
from statistics import mean, median


ORDER = "o1 s1 p2 p3 s2 p4 s3 s4 p5 s5 p6 p7 s6 d1".split()
PAIRS = [("s" + str(i), "p" + str(i + 1)) for i in range(1, 7)]
EVERY_ORDER = "o2 p8 s7 s8 p9 s9 p10 p11 s10".split()
EVERY_PAIRS = [("s" + str(i), "p" + str(i + 1)) for i in range(7, 11)]
PACKED_ORDER = "s11 p12 r1 r2 p13 s12".split()
KINDS = {"r": "project", "p": "project", "d": "direct", "s": "stock", "o": "audit"}
SUM = (
    "wall",
    "build",
    "verify",
    "checkout",
    "synced",
    "user",
    "kernel",
    "cpu",
    "read",
    "write",
    "read_ops",
    "write_ops",
    "io_ms",
    "public_targets",
    "public_rounds",
    "cold_leaf",
    "private_compiles",
    "bridge_compiles",
    "links",
    "cache_hits",
    "skipped",
    "edits",
    "unique_private",
    "unique_joint",
    "total_compiles",
    "changed_wall",
    "unchanged_wall",
    "changed_cpu",
    "unchanged_cpu",
    "before_bridge",
)
PEAK = ("memory", "anon")
COMPARE = ("tree", "commit", "private_inputs", "dirty", "driver", "revisions", "files", "crates")


def check(value, what):
    if not value:
        raise ValueError(what)


def rounds(folder, label, chain):
    arm = KINDS[label[0]]
    prior = []
    result = []
    for i, rev in enumerate(chain):
        d = json.loads((folder / label / f"{i}.json").read_bytes())
        check(
            (label.startswith("r")) == bool(d.get("packed_size")),
            (label, i, "mislabelled storage"),
        )
        check((d["strategy"], d["i"], d["commit"]) == (arm, i, rev), (label, i, "order"))
        for k in ("private_inputs", "leaf"):
            check(len(d[k]) == len(set(d[k])) == 16, (label, i, k))
        check(len(d["status"]) == len(d["actions"]) == 16, (label, i, "receipts"))
        runners = d["executed"]
        e = d["events"]
        check(len(runners) + len(e) == d["sessions"], (label, i, "unexpected runner"))
        owners = [n for n in runners if type(n) is int]
        check(
            len(set(owners)) == len(owners) and all(0 <= n < 16 for n in owners),
            "duplicate owner",
        )
        check(runners.count("driver") == len(runners) - len(owners) <= 1, "duplicated producer")
        if d["dirty"]:
            check("driver" in runners, "no producer for Cargo events")
        check(
            0 < d["build"] <= d["wall"] <= d["synced"] and min(d["io"]) >= 0,
            "clock or counter reset",
        )
        before = 0
        if arm == "stock":
            check(not e, "unexpected split in baseline")
            statuses = Counter(d["status"][j] for j in owners)
            compiles = statuses["executed"] + statuses["private"]
            hits = sum(statuses[k] for k in ("hit", "joined", "replayed"))
            links = compiles
            bridges = 0
            cold = compiles
            demand = 0
            checked = 0
            stamp = ""
            count = len(owners)
        else:
            check(not owners, "mixed entry modes")
            grouped = {
                k: [x for x in e if x["event"] == k]
                for k in ("bridge", "activate", "hook", "link")
            }
            check(sum(map(len, grouped.values())) == len(e), "bad event kind")
            (activation,) = grouped["activate"]
            check(
                activation["count"] == 16 and activation["status"] == "verified",
                "missing validation",
            )
            demand = activation["imports"]
            check(demand > 0, "empty demand")
            checked = 16
            stamp = activation["bridge"]
            bridges = len(grouped["bridge"])
            check(bridges == runners.count("driver"), "mismatched bridge")
            if bridges:
                check(grouped["bridge"][0]["bridge"] == stamp, "publication mismatch")
                before = sum(
                    x["end_ns"] <= grouped["bridge"][0]["start_ns"]
                    for x in grouped["hook"]
                    if x["status"] == "executed"
                )
            for k in ("hook", "link"):
                names = [x["member"] for x in grouped[k]]
                check(len(set(names)) == len(names) <= 16, "duplicate private action")
                check(
                    all(x["status"] in ("hit", "joined", "executed") for x in grouped[k]),
                    "unrecognized action",
                )
            compiles = sum(x["status"] == "executed" for x in grouped["hook"])
            links = sum(x["status"] == "executed" for x in grouped["link"])
            count = len(grouped["hook"])
            hits = count - compiles
            cold = 0
            if arm == "audit":
                check(compiles == links == 16, "reference must be fresh")
        check(compiles + hits == count, "skipped receipt counted twice")
        a = d["activity"]
        cpu = a["cpu_us"] / 1e6
        fields = {k: d[k] for k in ("wall", "build", "checkout", "verify", "synced")}
        row = dict(
            run=label,
            mode=arm,
            packed_bytes=d.get("packed_size") or 0,
            step=i,
            commit=rev,
            driver=d["driver"],
            **fields,
            public_targets=len(d["dirty"]),
            public_rounds=int(bool(d["dirty"])),
            read=d["io"][0] / 2**30,
            write=d["io"][1] / 2**30,
            read_ops=a["read_ops"],
            write_ops=a["write_ops"],
            io_ms=a["io_ms"],
            memory=d["mem"][0] / 2**30,
            anon=d["anon"] / 2**30,
            user=a["user_us"] / 1e6,
            kernel=a["sys_us"] / 1e6,
            cpu=cpu,
            cold_leaf=cold,
            private_compiles=compiles,
            bridge_compiles=bridges,
            total_compiles=compiles + bridges,
            links=links,
            cache_hits=hits,
            skipped=16 - count,
            imports=demand,
            verified=checked,
            bridge=stamp,
            before_bridge=before,
            changed_wall=d["wall"] if d["dirty"] else 0,
            unchanged_wall=0 if d["dirty"] else d["wall"],
            changed_cpu=cpu if d["dirty"] else 0,
            unchanged_cpu=0 if d["dirty"] else cpu,
        )
        prior.append(d)
        if i:
            row["edits"] = sum(
                x != y
                for x, y in zip(prior[i - 1]["private_inputs"], d["private_inputs"], strict=True)
            )
            row["unique_private"] = sum(
                not any(x["private_inputs"][j] == v for x in prior[:-1])
                for j, v in enumerate(d["private_inputs"])
            )
            row["unique_joint"] = sum(
                not any(
                    x["private_inputs"][j] == v and x["driver"] == d["driver"] for x in prior[:-1]
                )
                for j, v in enumerate(d["private_inputs"])
            )
            result.append(row)
    return prior, result


def surface_model(steps, profiles):
    """Counterfactual key counts. These do not establish ABI compatibility."""
    check(len(steps) == len(profiles) == 21, "incomplete driver observations")
    stamps = []
    for d, profile in zip(steps, profiles, strict=True):
        check(
            all(d[k] == profile[k] for k in ("driver", "commit")) and d["i"] == profile["step"],
            "wrong chronological provider",
        )
        (event,) = [e for e in d["events"] if e["event"] == "activate"]
        check(event["imports"] == profile["negative"] + profile["demand"], "import count changed")
        stamps.append(event["bridge"])
    out = {}
    for key in ("driver", "metadata", "export_sha", "imports"):
        # Keep the compiler's object/recipe check in every alternative.
        per_member = [
            len(
                {
                    (p[key], s, d["private_inputs"][j])
                    for p, s, d in zip(profiles, stamps, steps, strict=True)
                }
            )
            - 1
            for j in range(16)
        ]
        changes = [q["step"] for p, q in zip(profiles, profiles[1:]) if p[key] != q[key]]
        out[key] = dict(changes=changes, misses=sum(per_member), members=per_member)
    return out


def subset_effect(gain, bridge):
    """Exact distribution of extra calls avoided for all nonempty subsets.

    DP multiplies product_j (1 + x * y**gain[j]). The x exponent counts
    participants, y's exponent counts saved private calls before charging the
    fixed producer-dependent observer. It models counts, not latency.
    """
    check(gain and min(gain) >= 0 and bridge >= 0, "invalid cost inputs")
    histogram = Counter({(0, 0): 1})
    for diff in gain:
        histogram.update({(n + 1, s + diff): c for (n, s), c in histogram.items()})
    result = []
    for size in range(1, len(gain) + 1):
        cells = {s - bridge: c for (n, s), c in histogram.items() if n == size}
        result.append(
            dict(
                size=size,
                total=sum(cells.values()),
                low=min(cells),
                high=max(cells),
                benefit=sum(c for s, c in cells.items() if s > 0),
                tie=cells.get(0, 0),
                cost=sum(c for s, c in cells.items() if s < 0),
            )
        )
    return result


def economics(oracle, totals, pairs=PAIRS):
    """Count misses after the warm seed assuming no eviction or policy change."""
    joint = []
    private = []
    for member in range(16):
        states = [(d["driver"], d["private_inputs"][member]) for d in oracle]
        joint.append(len(set(states)) - 1)
        private.append(len({v for _, v in states}) - 1)
    bridges = totals[pairs[0][1]]["bridge_compiles"]
    gain = [x - y for x, y in zip(joint, private, strict=True)]
    for s, p in pairs:
        check(
            totals[s]["total_compiles"] == sum(joint),
            "joint model did not reproduce actual count",
        )
        check(
            totals[p]["private_compiles"] == sum(private),
            "private model did not reproduce actual count",
        )
        check(totals[p]["bridge_compiles"] == bridges, "different producer workload")
    return dict(
        joint=joint,
        private=private,
        per_member=gain,
        bridge=bridges,
        net=sum(gain) - bridges,
        subsets=subset_effect(gain, bridges),
    )


def paired(base, candidate):
    check(len(base) == len(candidate) > 0, "empty sample")
    row = dict(
        stock=mean(base),
        project=mean(candidate),
        wins=sum(b < a for a, b in zip(base, candidate)),
    )
    if min(*base, *candidate) > 0:
        changes = [100 * (y / x - 1) for x, y in zip(base, candidate)]
        differences = [log(y / x) for x, y in zip(base, candidate)]
        row.update(
            delta=100 * (row["project"] / row["stock"] - 1),
            ratios=changes,
            median=median(changes),
            geomean=100 * (exp(mean(differences)) - 1),
            low=min(changes),
            high=max(changes),
        )
        if len(base) > 1:
            omit = [
                100 * ((sum(candidate) - b) / (sum(base) - a) - 1)
                for a, b in zip(base, candidate, strict=True)
            ]
            row.update(omit_pair_low=min(omit), omit_pair_high=max(omit))
    elif mean(base) > 0:
        row["delta"] = 100 * (mean(candidate) / mean(base) - 1)
    return row


def compare(folder, every=False):
    order, pairs = (EVERY_ORDER, EVERY_PAIRS) if every else (ORDER, PAIRS)
    schedule = "every" if every else "rolling"
    chain = json.loads((Path(__file__).with_name("fixtures") / "stage1-chain.json").read_bytes())
    check(len(chain) == 21, "wrong history")
    detail = []
    totals = {}
    baseline = None
    oracle = None
    for label in order:
        full, rows = rounds(folder, label, chain)
        check(all(d.get("schedule", "rolling") == schedule for d in full), "mixed schedules")
        if every:
            check(
                all(d["revisions"] == [d["i"]] * 16 for d in full), "incomplete private rotation"
            )
            check(sum(r["unique_private"] for r in rows) == 320, "repeated private input")
        if oracle is None:
            oracle = full
        if label.startswith("s") and baseline is None:
            baseline = full
        for i, (want, got) in enumerate(zip(oracle, full, strict=True)):
            for k in COMPARE:
                check(want[k] == got[k], (label, i, k))
            oracle_leaf = baseline[i]["leaf"] if label.startswith("s") else want["leaf"]
            check(got["leaf"] == oracle_leaf, (label, i, "mismatched executable"))
        out = {k: sum(row[k] for row in rows) for k in SUM}
        out.update({k: max(row[k] for row in rows) for k in PEAK})
        out["bridge_versions"] = len({r["bridge"] for r in rows if r["bridge"]})
        out["drivers"] = len({r["driver"] for r in rows})
        totals[label] = out
        detail.extend(rows)
    metrics = {
        k: paired([totals[x][k] for x, y in pairs], [totals[y][k] for x, y in pairs])
        for k in SUM + PEAK
    }
    per_step = []
    for i in range(1, 21):
        rows = [row for row in detail if row["step"] == i]
        both = [
            dict((k, mean(row[k] for row in rows if row["mode"] == mode)) for k in SUM + PEAK)
            for mode in ("stock", "project")
        ]
        row = rows[0]
        per_step.append(
            dict(
                i=i,
                commit=row["commit"],
                n=row["public_targets"],
                edits=row["edits"],
                demand=max(r["imports"] for r in rows),
                pair=both,
            )
        )
    return dict(
        schedule=schedule,
        order=order,
        pairs=pairs,
        summary=metrics,
        runs=totals,
        report=per_step,
        economics=economics(oracle, totals, pairs),
    ), detail


def compare_storage(folder):
    chain = json.loads((Path(__file__).with_name("fixtures") / "stage1-chain.json").read_bytes())
    oracle, _ = rounds(folder, "o1", chain)
    stock, _ = rounds(folder, "s1", chain)
    totals = {}
    detail = []
    recovery = {}
    for label in PACKED_ORDER:
        stages, rows = rounds(folder, label, chain)
        for i, (reference, actual) in enumerate(zip(oracle, stages, strict=True)):
            check(actual["schedule"] == "rolling", "invalid storage schedule")
            for k in COMPARE:
                check(reference[k] == actual[k], (label, i, k))
            check(
                actual["leaf"] == (stock[i] if label.startswith("s") else reference)["leaf"],
                (label, i, "program differs"),
            )
        out = {k: sum(row[k] for row in rows) for k in SUM}
        out.update({k: max(row[k] for row in rows) for k in PEAK})
        if label.startswith("r"):
            cold = json.loads((folder / label / "cold.json").read_bytes())
            check(set(cold) == {s["driver"] for s in stages}, "incomplete cold proof")
            for s in stages:
                d = cold[s["driver"]]
                check(
                    d["programs"] == 16 and d["compressed"] == s["packed_size"],
                    "missing cold check",
                )
            recovery[label] = cold
        totals[label] = out
        detail.extend(rows)
    kinds = {"stock": ["s11", "s12"], "plain": ["p12", "p13"], "packed": ["r1", "r2"]}
    for k in ["private_compiles", "bridge_compiles", "links"]:
        check(
            len({totals[n][k] for n in kinds["plain"] + kinds["packed"]}) == 1,
            "changes beyond storage: " + k,
        )

    def contrast(before, after):
        measured = {}
        for k in SUM + PEAK:
            value = paired(
                [totals[n][k] for n in kinds[before]], [totals[n][k] for n in kinds[after]]
            )
            value[before], value[after] = value.pop("stock"), value.pop("project")
            measured[k] = value
        return measured

    per_step = []
    for i in range(1, 21):
        step = [r for r in detail if r["step"] == i]
        both = [
            dict((k, mean(r[k] for r in step if r["run"] in kinds[mode])) for k in SUM + PEAK)
            for mode in ("plain", "packed")
        ]
        row = step[0]
        per_step.append(
            dict(
                i=i, commit=row["commit"], n=row["public_targets"], edits=row["edits"], pair=both
            )
        )
    return dict(
        order=PACKED_ORDER,
        runs=totals,
        arms=kinds,
        restores=recovery,
        report=per_step,
        summary=contrast("stock", "packed"),
        increment=contrast("plain", "packed"),
        uncompressed=contrast("stock", "plain"),
    ), detail


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path)
    parser.add_argument("output", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--packed", action="store_true", help="audit the two three-way storage comparisons"
    )
    group.add_argument(
        "--every", action="store_true", help="audit the separate 16/16 edit stress test"
    )
    parser.add_argument(
        "--exports", type=Path, help="add surface-key model for the direct reference"
    )
    options = parser.parse_args()
    report, detail = (
        compare_storage(options.lab) if options.packed else compare(options.lab, options.every)
    )
    if options.exports:
        check(not (options.every or options.packed), "only the rolling comparison uses D1")
        steps = [json.loads((options.lab / "d1" / f"{i}.json").read_bytes()) for i in range(21)]
        report["surface"] = surface_model(steps, json.loads(options.exports.read_bytes()))
    options.output.mkdir(exist_ok=True)
    (options.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    with (options.output / "rounds.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(detail[0]))
        w.writeheader()
        w.writerows(detail)
    for k in ["total_compiles", "links", "wall", "cpu", "memory", "read", "write"]:
        r = report["summary"][k]
        print(
            k,
            round(r["stock"], 4),
            round(r["packed" if options.packed else "project"], 4),
            round(r["delta"], 3),
            r["wins"],
        )


if __name__ == "__main__":
    main()
