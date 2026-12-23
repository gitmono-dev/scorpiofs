#!/usr/bin/env python3
"""Offline evaluator for native stage1 private-worktree receipts.

Uses the standard library only. No compilation, checkout, credentials or
kernel privileges. Every timed pair must pass before statistics are written.
"""

from collections import Counter
import csv
import json
from pathlib import Path
import re
from statistics import median
import sys
from zipfile import ZipFile


BASE = "340b551ffc815586297faaba94d3f98e2c2dcb63"
ORDER = "t1 p1 a1 a2 p2 p3 a3 a4 p4 a5 p5 p6 a6 a7 p7 p8 a8 e1 c1 c2 e2 e3 c3 c4 e4 o1 s1 u1 u2 s2 u3 s3 s4 u4 n1 m1 m2 n2 h1 h2 b1 d1 d2 b2 d3 b3 b4 d4 z1 f1 r1 f2 r2 z2 r3 z3 f3 z4 r4 f4 r5 f5 z5 f6 z6 r6 q1 v1 v2 q2 v3 q3 q4 v4".split()
MODES = dict(
    p="project",
    a="adaptive",
    c="cells",
    e="exact",
    t="proof",
    s="project",
    u="adaptive",
    o="proof",
    n="project",
    m="adaptive",
    q="project",
    v="adaptive",
    h1="project",
    h2="adaptive",
    b="cells",
    d="adaptive",
    z="project",
    f="adaptive",
    r="adaptive",
)
PAIRS = dict(
    main=("p", "a", 8),
    templates=("e", "c", 4),
    shift=("s", "u", 4),
    novel=("n", "m", 2),
    recheck=("q", "v", 4),
    window=("b", "d", 4),
    live=("z", "r", 6),
    transport=("f", "r", 6),
    repeat=("z", "f", 6),
)
PEAKS = {"peak_bytes", "anon_bytes", "resident_bytes", "output_bytes"}
DURATIONS = ("wall_s", "synced_s", "build_s", "cpu_s", "post_s", "analysis_s", "window_s")
TOTALS = DURATIONS + (
    "peak_bytes",
    "anon_bytes",
    "read_bytes",
    "write_bytes",
    "io_bytes",
    "read_ops",
    "write_ops",
    "cargo_dirty",
    "cargo_steps",
    "bridge",
    "codegen",
    "frontends",
    "links",
    "admitted",
    "coalesced",
    "typed",
    "verified_green",
    "projected",
    "matched",
    "unexpected",
    "conservative",
    "cgu_old",
    "cgu_total",
    "resident_bytes",
    "to_ram_bytes",
    "checkpoint_bytes",
    "output_bytes",
    "export_bytes",
    "overlaps",
    "overlap_s",
    "checkpoint_s",
)
HEX = re.compile(r"[0-9a-f]{64}")


def require(value, reason):
    if not value:
        raise ValueError(reason)


def same(x, y, where):
    if x != y:
        raise ValueError(f"mismatch {where}")


def scenario(label):
    return "shift" if label[0] in "sou" else "novel" if label[0] in "nmqv" else "base"


def check_chain(archive):
    conf = json.loads(archive.read("fixture.json"))
    meta = conf["metadata"]
    history = conf["history"]
    same(meta["revision"], BASE, "reference commit")
    same(meta["cpus"], 16, "virtual CPUs")
    same(meta["units"], 344, "Cargo unit count")
    same(len(history), 21, "first parent chain")
    for i, row in enumerate(history):
        require(
            re.fullmatch("[a-f0-9]{40}", row["commit"])
            and re.fullmatch("[a-f0-9]{40}", row["tree"]),
            "history identity",
        )
        same(row["i"], i, "history order")
        same(row["parent"], history[i - 1]["commit"] if i else None, "missing parent")
    return meta, history


def sum_rows(rows):
    return {k: (max if k in PEAKS else sum)(r[k] for r in rows) for k in TOTALS}


def execution_count(groups):
    members = []
    count = 0
    for indices, status, *tail in groups:
        require(indices and status in ("executed", "hit", "waited") and tail, "batch result")
        members.extend(indices)
        count += int(status == "executed")
    same(sorted(members), list(range(16)), "omitted or repeated member")
    return count


def metrics(row, label):
    i = row["i"]
    mode = row["strategy"]
    ev = row["events"]

    def named(kind):
        return [e for e in ev if e["event"] == kind]

    same(row["sessions"], len(ev) + len(row["executed"]), "runner logs")
    require(row["executed"] in ([], ["driver"]), "unexpected producer")
    same(len(named("activate")), 1, "activation")
    done = named("activate")[0]
    require(
        done["status"] == "verified" and done["count"] == 16 and done["imports"] > 0, "gate"
    )
    same(len(named("bridge")), len(row["executed"]), "public driver bridge")
    same(len(row["cargo_fresh_names"]), row["fresh"], "Cargo observations")
    same(len(row["dirty"]) + row["fresh"], 314 * len(row["executed"]), "Cargo inventory")
    same(len(row["status"]), 16, "leaf statuses")
    for e in ev:
        require(e["end_ns"] >= e["start_ns"] > 0, "inverted action")
    screen = {}
    translated = []
    ruling = row.get("ruling") or ""
    graph = row.get("forecast") or {}
    place = row.get("placement") or {}
    if mode == "project":
        for kind in ("hook", "link"):
            calls = named(kind)
            same(
                {t["member"] for t in calls}, {f"wt-{j}" for j in range(16)}, kind + " members"
            )
            same(len(calls), 16, kind + " invocations")
            require(all(t["status"] == "executed" for t in calls), "unexpected exact reuse")
        codegen, links = 16, 16
        require(not graph and not place, "baseline contamination")
    else:
        same(len(named("screen")), 1, "analysis")
        same(len(named("combine")), 1, "link stage")
        screen = named("screen")[0]
        combine = named("combine")[0]
        same(combine["direct"], mode == "proof", "oracle path")
        codegen = execution_count(screen["batches"])
        links = execution_count(combine["batches"])
        same(codegen, screen["compiles"], "compiler invocations")
        same(links, combine["links"], "actual links")
        same(len(screen["compile_ns"]), codegen, "compiler samples")
        translated = screen["translated"]
        same(sorted(set(translated)), translated, "translated indices")
        same(len(translated), screen["admitted"], "admission")
        require(
            set(translated) <= set(range(16)) and screen["typed"] >= len(translated),
            "over-admission",
        )
        require(not translated or screen["analysis"] == 2, "missing type evidence")
        if mode == "proof":
            same((codegen, links), (16, 16), "uncached proof")
        elif mode == "exact":
            same((codegen, links, screen["analysis"]), (16, 16, 0), "batched exact")
        if i:
            require(graph and bool(place) == (mode == "adaptive"), "missing diagnostics")
            predicted = set(graph["projected"])
            actual = set(graph["matched"])
            same(actual, set(row["dirty"]) - {"rustc_driver"}, "observed crate")
            same(set(graph["unexpected"]), actual - predicted, "unexpected recompilation")
            same(set(graph["conservative"]), predicted - actual, "conservative prediction")
            green = set(graph["confirmed"])
            require(
                green <= set(graph["potential"])
                and green <= set(row["cargo_fresh_names"])
                and green.isdisjoint(actual | predicted),
                "invalid confirmed green",
            )
            require(
                all(0 <= a <= b and size > 0 for a, b, size in graph["cgu"].values()),
                "CGU counts",
            )
    if not i:
        require(not graph and not place, "warm policy leakage")
    require(row["synced"] >= row["wall"] >= row["build"] > 0, "time")
    require(row["mem"][0] > 0 and row["anon"] >= 0 and min(row["io"]) >= 0, "resources")
    group = "trace" if label[0] == "h" else "oracle"
    side = "validation"
    for name, (left, right, _) in PAIRS.items():
        if label[0] in (left, right):
            group = name
            side = "reference" if label[0] == left else "candidate"
    output = row.get("output_state") or {}
    if label[0] in "zfr":
        group = "followup"
        side = {"z": "reference", "f": "standard", "r": "live"}[label[0]]
    if i and label[0] == "r":
        require(0 < output["used"] < output["limit"] == 1536 * 2**20, "bad live output")
        require(bool(output["exported"]) == (i == 20), "unexpected publication")
    else:
        require(not output, "unexpected RAM output")
    return dict(
        trial=label,
        output_bytes=output.get("used", 0),
        export_bytes=output.get("exported", 0),
        overlaps=int(output.get("overlapped_ns", 0) > 0),
        overlap_s=output.get("overlapped_ns", 0) / 1e9,
        checkpoint_s=output.get("elapsed_ns", 0) / 1e9,
        comparison=group,
        pair=int(label[1:]) if side != "validation" else "",
        side=side,
        measured=int(i > 0 and side != "validation"),
        profile=scenario(label),
        mode=mode,
        round=i,
        commit=row["commit"],
        files=row["files"],
        source_crates=len(row["crates"]),
        ruling=ruling,
        wall_s=row["wall"],
        synced_s=row["synced"],
        build_s=row["build"],
        post_s=row.get("post_s", 0),
        cpu_s=row["activity"]["cpu_us"] / 1e6,
        analysis_s=screen.get("analysis_ns", 0) / 1e9,
        window_s=(place.get("setup_ns", 0) + place.get("close_ns", 0)) / 1e9,
        peak_bytes=row["mem"][0],
        anon_bytes=row["anon"],
        read_bytes=row["io"][0],
        write_bytes=row["io"][1],
        io_bytes=sum(row["io"]),
        read_ops=row["activity"]["read_ops"],
        write_ops=row["activity"]["write_ops"],
        cargo_dirty=len(row["dirty"]),
        cargo_steps=len(row["executed"]),
        bridge=len(named("bridge")),
        codegen=codegen,
        frontends=screen.get("analysis", 0),
        links=links,
        admitted=len(translated),
        coalesced=row["status"].count("coalesced"),
        typed=screen.get("typed", 0),
        verified_green=len(graph.get("confirmed", [])),
        projected=len(graph.get("projected", [])),
        matched=len(graph.get("matched", [])),
        unexpected=len(graph.get("unexpected", [])),
        conservative=len(graph.get("conservative", [])),
        cgu_old=sum(v[0] for v in graph.get("cgu", {}).values()),
        cgu_total=sum(v[1] for v in graph.get("cgu", {}).values()),
        resident_bytes=place.get("after", 0),
        to_ram_bytes=place.get("copied", 0),
        checkpoint_bytes=place.get("checkpoint", 0),
    )


def check_run(label, pack, history, catalog):
    rows = pack["rows"]
    mode = MODES.get(label) or MODES[label[0]]
    same(len(rows), 21, "rounds")
    pending = set()
    prev = catalog["signature"]
    for i, row in enumerate(rows):
        same(row["strategy"], mode, "strategy")
        same(row["arm"], "new", "graph")
        same(row["schedule"], "every", "edit schedule")
        same(row["revisions"], [i] * 16, "per-worktree changes")
        same(row["i"], i, "round order")
        same(row["files"], len(history[i]["paths"]), "complete changes")
        for k in ("commit", "tree"):
            same(row[k], history[i][k], k)
        same(row["link_scratch"], bool(i), "link scratch")
        for key in ("private_inputs", "leaf", "actions"):
            require(
                len(row[key]) == len(set(row[key])) == 16
                and all(HEX.fullmatch(h) for h in row[key]),
                "member identity",
            )
        graph = row.get("forecast")
        if graph:
            same(graph["old"], prev, "dep-info continuity")
            prev = graph["current"]
        placement = row.get("placement") or {}
        for name in placement.get("moved", []):
            require(name not in pending, "re-admitted live state")
            pending.add(name)
        same(
            pending,
            set(placement.get("resident", [])) | set(placement.get("flushed", [])),
            "nonresident checkpoint",
        )
        for name in placement.get("flushed", []):
            pending.remove(name)
    require(not pending, "missing checkpoint")
    same(
        len({v for row in rows for v in row["private_inputs"]}), 336, "distinct private source"
    )
    output = [metrics(row, label) for row in rows]
    total = sum_rows(output[1:])
    same((total["bridge"], total["cargo_dirty"]), (11, 224), "producer health")
    for field, key in (
        ("wall", "wall_s"),
        ("io", "write_bytes"),
        ("hook", "codegen"),
        ("link", "links"),
        ("bridge", "bridge"),
        ("public", "cargo_dirty"),
        ("analyses", "frontends"),
        ("cgu", "cgu_old"),
        ("green", "verified_green"),
        ("checkpoint", "checkpoint_bytes"),
        ("family", "admitted"),
        ("unexpected", "unexpected"),
    ):
        if field in pack["passed"]:
            same(pack["passed"][field], total[key], "trial receipt " + field)
    return output, total


def contrast(before, after):
    """Median of pair-relative changes, with raw ratios and omission sensitivity."""
    result = {}
    for k in TOTALS:
        a = [r[k] for r in before]
        b = [r[k] for r in after]
        ratios = [100 * (y / x - 1) for x, y in zip(a, b, strict=True) if x > 0]
        rec = dict(
            old=median(a),
            new=median(b),
            delta=median([y - x for x, y in zip(a, b, strict=True)]),
            wins=sum(y < x for x, y in zip(a, b, strict=True)),
        )
        if len(ratios) == len(before):
            rec.update(pct=median(ratios), pairs=ratios, low=min(ratios), high=max(ratios))
            if len(ratios) > 1:
                leave = [median(ratios[:i] + ratios[i + 1 :]) for i in range(len(ratios))]
                rec.update(omit_low=min(leave), omit_high=max(leave))
        result[k] = rec
    return result


def paired_view(first, last, count, allrows, allstats):
    pairs = [(first + str(i), last + str(i)) for i in range(1, count + 1)]

    def diff(indices):
        return contrast(
            *[[sum_rows([allrows[p[j]][i] for i in indices]) for p in pairs] for j in range(2)]
        )

    result = contrast(*[[allstats[p[j]] for p in pairs] for j in range(2)])

    def compact(compare, keys):
        return {
            k: {
                name: v
                for name, v in compare[k].items()
                if name in ("old", "new", "pct", "wins", "delta")
            }
            for k in keys
        }

    keys = (
        "wall_s",
        "synced_s",
        "read_bytes",
        "write_bytes",
        "io_bytes",
        "cpu_s",
        "codegen",
        "frontends",
        "links",
        "verified_green",
        "cargo_dirty",
        "cgu_old",
        "cgu_total",
        "admitted",
    )

    def partition(indices):
        return compact(diff(indices), keys)

    warm = compact(diff([0]), (*keys, "peak_bytes", "anon_bytes"))
    phases = {
        k: dict(indices=ix, values=partition(ix))
        for k, ix in (
            ("public", [i for i in range(1, 21) if allrows[pairs[0][0]][i]["cargo_steps"]]),
            (
                "private",
                [i for i in range(1, 21) if not allrows[pairs[0][0]][i]["cargo_steps"]],
            ),
        )
    }
    if first == "s":
        for k, ix in (
            ("unseen", range(1, 8)),
            ("repeat", range(8, 15)),
            ("mixed", range(15, 21)),
        ):
            phases[k] = dict(indices=list(ix), values=partition(ix))
    return dict(
        pairs=pairs,
        totals=result,
        warm=warm,
        phases=phases,
        rounds=[partition([i]) for i in range(1, 21)],
    )


def verify_peers(runs):
    for name, rows in runs.items():
        base = runs[dict(base="p1", shift="s1", novel="n1")[scenario(name)]]
        proof = runs.get(dict(base="t1", shift="o1", novel=None)[scenario(name)])
        for i, x in enumerate(rows):
            source = base[i]
            label = f"{name}.{i}"
            for k in (
                "tree",
                "commit",
                "driver",
                "private_inputs",
                "projection",
                "dirty",
                "cargo_fresh_names",
                "revisions",
            ):
                same(x[k], source[k], f"{label} {k}")
            for k in ("driver", "dirty", "projection", "commit"):
                same(x[k], runs["p1"][i][k], f"{label} common {k}")
            if x["strategy"] == "proof":
                continue
            selected = next(
                (e["translated"] for e in x["events"] if e["event"] == "screen"), []
            )
            for j in range(16):
                if j in selected:
                    require(
                        proof is not None
                        and any(
                            j in e["translated"]
                            for e in proof[i]["events"]
                            if e["event"] == "screen"
                        ),
                        f"missing independent link {label}.{j}",
                    )
                ref = proof[i] if j in selected else source
                same(x["leaf"][j], ref["leaf"][j], f"driver program {label}.{j}")


def screen(row):
    return next(e for e in row["events"] if e["event"] == "screen")


def object_ledger(oracle, trial):
    """Count possible and realized reuse separately. The oracle compiles every
    translated member. Equal source keys must produce equal object bytes even
    across invocations. No guess made by the scheduler is used for this check.
    """
    witness = {}
    acquired = {}
    out = []
    known = {}
    for i, (ref, actual) in enumerate(zip(oracle, trial, strict=True)):
        proof = screen(ref)
        event = screen(actual)
        require(ref["strategy"] == "proof", "need independent compiler runs")
        rows = {}
        for batch, status, digest, key in proof["batches"]:
            require(len(batch) == 1 and status == "executed", "aliased reference")
            j = batch[0]
            if j in proof["translated"]:
                same(
                    known.setdefault(key, digest),
                    digest,
                    "same key, different independent object",
                )
                rows[j] = (key, digest)
        potential = set()
        for j, (key, _) in sorted(rows.items()):
            if key in witness:
                potential.add(j)
            else:
                witness[key] = (i, j)
        seen = set()
        record = Counter()
        for batch, status, digest, key in event["batches"]:
            chosen = batch[0] in event["translated"]
            require(all((j in event["translated"]) == chosen for j in batch), "mixed group")
            if not chosen:
                require(len(batch) == 1 and status == "executed", "unexpected fallback reuse")
                continue
            for j in batch:
                same(
                    rows.get(j),
                    (key, digest),
                    "typed action key or object differs from independent build",
                )
            if status == "executed":
                acquired[key] = (i, batch[0])
            else:
                require(key in acquired, "unbacked cache result")
            when, owner = acquired[key]
            for j in batch[int(status == "executed") :]:
                require(j in potential and j not in seen, "unearned reuse")
                seen.add(j)
                record["cross_workspace" if j != owner else "same_workspace"] += 1
                record["same_wave" if i == when else "past_wave"] += 1
        same(len(seen), 16 - event["compiles"], "realized codegen reduction")
        same(len(seen), event["avoided"], "admission reward")
        out.append(
            dict(
                round=i,
                possible=len(potential),
                realized=len(seen),
                missed=len(potential - seen),
                eligible=len(rows),
                actions=len(set(rows.values())),
                **{
                    k: record[k]
                    for k in ("cross_workspace", "same_workspace", "same_wave", "past_wave")
                },
            )
        )
    keys = (
        "possible",
        "realized",
        "missed",
        "eligible",
        "cross_workspace",
        "same_workspace",
        "same_wave",
        "past_wave",
    )
    return dict(
        totals={k: sum(r[k] for r in out[1:]) for k in keys},
        warm=out[0],
        canonical_keys=len(known),
        object_hashes=len(set(known.values())),
        rounds=out[1:],
    )


def catalog_rows(representative, catalog):
    counts = Counter()
    out = []
    for row in representative[1:]:
        g = row["forecast"]
        for name, item in sorted(catalog["nodes"].items()):
            rebuilt = name in row["dirty"]
            if not g["issued"]:
                status = "buck_cutoff"
            elif item["special"]:
                status = "special"
            elif name in g["confirmed"]:
                status = "confirmed"
            elif rebuilt:
                status = "compiled"
            else:
                status = "unconfirmed"
            units = g["cgu"].get(name)
            out.append(
                dict(
                    round=row["i"],
                    commit=row["commit"],
                    crate=name,
                    status=status,
                    direct=int(name in g["direct"]),
                    projected=int(name in g["projected"]),
                    actual=int(rebuilt),
                    fresh=int(name in row["cargo_fresh_names"]),
                    cgu_old=units[0] if units else "",
                    cgu_total=units[1] if units else "",
                    query_bytes=units[2] if units else "",
                )
            )
            counts[status] += 1
    return out, dict(counts)


def dependency_controls(rows, history, catalog, declared):
    """Ablate direct files vs directory + declared edges on observed Cargo calls only."""
    nodes = catalog["nodes"]
    normal = {k for k, node in nodes.items() if not node["special"]}
    edges = declared["edges"]
    same(set(edges), set(nodes), "declared vertices")
    for node, deps in edges.items():
        require(set(deps) <= set(nodes[node]["children"]), "missing declared edge")
    methods = ("all", "direct", "packages", "compiler")
    scores = {key: dict(tp=0, fp=0, fn=0, tn=0) for key in methods}
    decisions, retained = [], set(normal)
    for row, step in zip(rows[1:], history[1:], strict=True):
        info = row["forecast"]
        if not info["issued"]:
            continue
        actual = set(row["dirty"]) & normal
        same(set(info["matched"]) & normal, actual, "active non-fresh units")
        coverage = actual | (set(row["cargo_fresh_names"]) & normal)
        same(coverage, normal, "incomplete Cargo observations")
        verified = set(info["confirmed"])
        require(verified <= normal - actual, "unverified reuse")
        retained &= verified
        paths = step["paths"]
        seeds = {
            k for k, v in nodes.items() if any(p.startswith(v["package"] + "/") for p in paths)
        }
        affected = set(seeds)
        while True:
            more = {k for k, deps in edges.items() if affected.intersection(deps)} - affected
            if not more:
                break
            affected |= more
        choices = dict(
            all=normal,
            direct=set(info["direct"]) & normal,
            packages=affected & normal,
            compiler=set(info["projected"]) & normal,
        )
        for method, predicted in choices.items():
            s = scores[method]
            s["tp"] += len(predicted & actual)
            s["fp"] += len(predicted - actual)
            s["fn"] += len(actual - predicted)
            s["tn"] += len(normal - predicted - actual)
        decisions.append(
            dict(
                round=row["i"],
                actual=sorted(actual),
                packages=sorted(choices["packages"]),
                compiler=sorted(choices["compiler"]),
                direct=sorted(choices["direct"]),
            )
        )
    require(decisions, "no issued public actions")
    return dict(
        scores=scores,
        decisions=decisions,
        all_confirmed=sorted(retained),
        declared_edges=sum(map(len, edges.values())),
        combined_edges=sum(len(node["children"]) for node in nodes.values()),
    )


def report(archive):
    meta, history = check_chain(archive)
    catalog = json.loads(archive.read("frontier.json"))
    same(meta["trial_order"], ORDER, "sealed order")
    same(len(catalog["nodes"]), 70, "bound crate count")
    executions = {}
    totals = {}
    raw = {}
    for label in ORDER:
        evidence = json.loads(archive.read(f"runs/{label}.json"))
        raw[label] = evidence["rows"]
        executions[label], totals[label] = check_run(label, evidence, history, catalog)
    verify_peers(raw)
    # Divergent forecasts are a result, not a basis for silently discarding pairs.
    anchor = raw["a1"]
    deviating = []
    for label, rows in raw.items():
        if rows[1]["strategy"] == "project":
            continue
        keys = ("direct", "projected", "confirmed", "matched", "unexpected", "conservative")
        if any(
            a["forecast"][k] != b["forecast"][k]
            for a, b in zip(rows[1:], anchor[1:], strict=True)
            for k in keys
        ):
            deviating.append(label)
    crate_rows, distribution = catalog_rows(anchor, catalog)
    declared = json.loads(archive.read("declared.json"))
    same(
        declared["units_sha256"],
        "28d3cce41a57f40edd4175836343af2af412071482179f8202031f959d83038c",
        "locked Cargo unit graph",
    )
    controls = dependency_controls(anchor, history, catalog, declared)
    results = {k: paired_view(*m, executions, totals) for k, m in PAIRS.items()}
    summary = dict(
        meta=meta,
        totals=totals,
        comparisons=results,
        history=history,
        crate_distribution=distribution,
        dependency_controls=controls,
        different_forecasts=deviating,
        denied=catalog["denied"],
        n_crates=len(catalog["nodes"]),
    )
    groups = {
        label: dict(rounds=len(observed), programs=len(observed) * 16)
        for label, observed in executions.items()
    }
    sharing = {
        label: object_ledger(raw["o1" if scenario(label) == "shift" else "t1"], rows)
        for label, rows in raw.items()
        if label[0] in ("a", "u", "c", "b", "d", "f", "r") or label == "h2"
    }
    summary.update(groups=groups, sharing=sharing)
    return summary, [row for lab in ORDER for row in executions[lab]], crate_rows


def csvfile(path, rows):
    with path.open("x", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    if len(sys.argv) != 3:
        raise SystemExit("report_compiler_reuse.py RECEIPTS.zip NEW_OUTPUT_DIR")
    out = Path(sys.argv[2])
    with ZipFile(sys.argv[1]) as z:
        require(len(set(z.namelist())) == len(z.namelist()), "duplicate input")
        require(z.testzip() is None, "damaged bundle")
        summary, rows, crates = report(z)
    out.mkdir()
    csvfile(out / "rounds.csv", rows)
    csvfile(out / "crates.csv", crates)
    (out / "summary.json").write_text(
        json.dumps(summary, sort_keys=True, indent=1) + "\n", encoding="utf8", newline="\n"
    )
    print(
        f"{len(rows)} records, {len(rows) * 16} program checks, {len(crates)} crate observations"
    )
    for name, section in summary["comparisons"].items():
        d = section["totals"]
        print(
            name,
            " ".join(
                f"{k} {d[k]['pct']:+.2f}%"
                for k in (
                    "wall_s",
                    "synced_s",
                    "peak_bytes",
                    "read_bytes",
                    "write_bytes",
                    "io_bytes",
                )
            ),
        )


if __name__ == "__main__":
    main()
