#!/usr/bin/env python3
"""Verify a sealed 16×20 crossover, then export only public measurements.

All sizes are bytes and all durations seconds unless a column says otherwise.
File contents, compiler environment, worktree paths and raw traces stay private.
"""

import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
import re
from statistics import median

DRIVER = "rustc_driver"
LAT = ["seconds", "read", "write", "read_ops", "write_ops"]
COST = LAT + [
    "vm_peak",
    "cgroup_peak",
    "anon_peak",
    "public",
    "downstream",
    "rustc",
    "with_analysis",
    "all_rustc",
    "all_with_analysis",
]
ID = re.compile("[a-z]+[1-9][0-9]*")
DIGEST = re.compile("[0-9a-f]{64}")
COMMIT = re.compile("[0-9a-f]{40}")
NAMES = re.compile("[A-Za-z_][a-zA-Z0-9_]*")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def data(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_points(rs, history, wave, proof):
    check(len(rs) == len(history) == 21, "incomplete history")
    seen = set()
    for i, r in enumerate(rs):
        check(i == r["i"] and r["schedule"] == "every", "rerun or missing edit")
        check(
            COMMIT.fullmatch(r["commit"]) and COMMIT.fullmatch(r["tree"]), "not a Git revision"
        )
        if wave == "fork":
            fork = r["fork"]
            check(
                fork["base"] == history[i]
                and fork["observed"]
                == (0 if not i else 1101 if i < 5 else 1105 if i < 16 else 1116),
                "wrong branch output",
            )
        else:
            check("fork" not in r and r["commit"] == history[i], "wrong Git revision")
        for label in ("private_inputs", "leaf"):
            values = r[label]
            check(
                len(set(values)) == len(values) == 16
                and all(DIGEST.fullmatch(v) for v in values),
                "incomplete private work",
            )
        check(
            DIGEST.fullmatch(r["driver"]) and DIGEST.fullmatch(r["projection"]),
            "no public receipt",
        )
        check(
            [proof["rustc-%d-%d" % (i, j)] for j in range(16)] == r["leaf"], "different binary"
        )
        check(seen.isdisjoint(r["private_inputs"]), "repeated private input")
        seen.update(r["private_inputs"])
        check(all(NAMES.fullmatch(v) for v in r["crates"]), "malformed crate name")
        check(
            all(r[k] >= 0 for k in ("wall", "checkout", "verify", "build", "anon"))
            and r["synced"] >= r["wall"],
            "bad clock",
        )
    check(len(seen) == 336, "missing edit")
    check(
        len(proof) == 358
        and [v for k, v in proof.items() if re.fullmatch(r"librustc_driver-[0-9a-f]+\.so", k)]
        == [rs[-1]["driver"]],
        "wrong final driver",
    )


def execution(r):
    """Separate actual compiler work, analysis probes and AC materialization."""
    direct = set(r["crates"])
    todo = r["dirty"] + r.get("public_restored", [])
    check(
        len(set(todo)) == len(todo) and all(NAMES.fullmatch(n) for n in todo),
        "duplicate or invalid action",
    )
    restored = set(r.get("public_restored", []))
    events = [e for e in r["events"] if e["event"] == "buck_public"]
    if r.get("producer") == "buck2":
        check(sorted(e["name"] for e in events) == sorted(todo), "compiler event mismatch")
        check(
            {e["name"] for e in events if e["cache"] == "restored"} == restored,
            "cache event mismatch",
        )
    else:
        check(not restored and not events, "undeclared restoration")
    ran = set(r["dirty"])
    screens = [e for e in r["events"] if e["event"] == "screen"]
    check(len(screens) == 1, "missing private compiler evidence")
    leaf = screens[0]["compiles"]
    analysis = screens[0]["analysis"]
    bridge = sum(e["event"] == "bridge" and e["status"] == "executed" for e in r["events"])
    count = len(ran) + leaf + bridge
    fields = dict(
        public=len(ran),
        ordinary=len(ran - {DRIVER}),
        direct=len((ran & direct) - {DRIVER}),
        downstream=len(ran - direct - {DRIVER}),
        link=int(DRIVER in ran),
        restored=len(restored),
        direct_hits=len((restored & direct) - {DRIVER}),
        down_hits=len(restored - direct - {DRIVER}),
        link_hits=int(DRIVER in restored),
        leaf=leaf,
        bridge=bridge,
        analysis=analysis,
        rustc=count,
        with_analysis=count + analysis,
        packed=sum(e.get("packed", 0) for e in events if e["cache"] == "published"),
        decoded=sum(e.get("packed", 0) for e in events if e["cache"] == "restored"),
        borrowed=sum(e.get("borrowed", 0) for e in events if e["cache"] == "published"),
        materialized=sum(e.get("materialized", 0) for e in events if e["cache"] == "restored"),
        pack_s=sum(e.get("pack_ns", 0) for e in events) * 1e-9,
    )
    check(
        sum(fields[k] for k in ("direct_hits", "down_hits", "link_hits")) == len(restored),
        "hit attribution",
    )
    return fields


def costs(times, name):
    x = times[name]
    check(all(x[k] >= 0 for k in LAT), "invalid interval")
    return {k: x[k] for k in LAT}


def conserve(total, parts):
    for k in LAT:
        check(
            abs(total[k] - sum(p[k] for p in parts)) < 1e-5, "non-additive device interval " + k
        )


def details(label, r, base):
    observed = execution(r)
    detail = dict(
        case=label,
        step=r["i"],
        commit=base,
        files=r["files"],
        crates=" ".join(r["crates"]),
        wall=r["wall"],
        synced=r["synced"],
        checkout=r["checkout"],
        build=r["build"],
        verify=r["verify"],
        read=r["io"][0],
        write=r["io"][1],
        cgroup_peak=r["mem"][0],
        anon_peak=r["anon"],
        cpu_s=r["activity"]["cpu_us"] * 1e-6,
        **observed,
    )
    parts = r.get("io_parts")
    if parts is not None:
        check(
            set(parts) == {"prepare", "run", "sync"}
            and [sum(x[i] for x in parts.values()) for i in range(2)] == r["io"],
            "I/O phase imbalance",
        )
    for phase in ["prepare", "run", "sync"]:
        for j, k in enumerate(["read", "write"]):
            detail[phase + "_" + k] = parts[phase][j] if parts else None
    return detail


def timing(t, rs, points):
    edits = costs(t, "edits")
    warm = costs(t, "warm")
    full = costs(t, "all")
    conserve(full, [warm, edits])
    check(
        all(t[k]["samples"] > 0 for k in ("edits_memory", "warm_memory")),
        "memory sample missing",
    )
    counts = execution(rs[1])
    anchor = execution(rs[0])
    return dict(
        **full,
        warm_rustc=anchor["rustc"],
        warm_analysis=anchor["analysis"],
        all_rustc=anchor["rustc"] + sum(r["rustc"] for r in points),
        all_with_analysis=anchor["with_analysis"] + sum(r["with_analysis"] for r in points),
        **{"warm_" + k: v for k, v in warm.items()},
        **{"edits_" + k: v for k, v in edits.items()},
        vm_peak=max(t[k]["vm_used_peak"] for k in ("warm_memory", "edits_memory")),
        vm_edit_peak=t["edits_memory"]["vm_used_peak"],
        cgroup_peak=max(r["mem"][0] for r in rs),
        cgroup_edit_peak=max(r["mem"][0] for r in rs[1:]),
        anon_peak=max(r["anon"] for r in rs),
        anon_edit_peak=max(r["anon"] for r in rs[1:]),
        **{
            k: sum(r[k] for r in points)
            for k in ["wall", "synced", "checkout", "build", "verify", "cpu_s", *counts]
        },
        edit_round_read=sum(r["read"] for r in points),
        edit_round_write=sum(r["write"] for r in points),
    )


def filesystem(info, kind, points):
    config = info["config"]
    check(
        info["complete"] and not info["provision_only"] and len(config["mounts"]) == 16,
        "not a complete native trial",
    )
    check(
        config["kind"] == ("layerfs" if kind == "layerwb" else kind)
        and config["writeback"] == (kind == "layerwb"),
        "wrong mount policy",
    )
    fs, src = {
        "layerfs": ("fuse", "layerfs"),
        "layerwb": ("fuse", "layerfs"),
        "scorpio": ("fuse", "scorpiofs-v3"),
        "full": ("fuse", "scorpiofs-v3"),
        "git": ("ext4", None),
        "overlay": ("overlay", None),
        "erofs": ("overlay", "overlay"),
    }[kind]
    for a, b, flags in config["mounts"]:
        check(a == fs and (src is None or b == src) and "rw" in flags.split(","), "wrong mount")
    if kind == "erofs":
        native = config["erofs"]
        fs, device, flags = native["lower"]
        pair = native["devices"]
        check(
            fs == "erofs"
            and len(pair) == 2
            and len(set(pair)) == 2
            and device == pair[1]
            and all(re.fullmatch("/dev/loop[0-9]+", p) for p in pair)
            and {"ro", "nosuid", "nodev", "noexec"} <= set(flags.split(",")),
            "wrong EROFS lower",
        )
        for option in ["lowerdir", "upperdir", "workdir"]:
            paths = []
            for _, _, flags in config["mounts"]:
                selected = [
                    x.partition("=")[2] for x in flags.split(",") if x.startswith(option + "=")
                ]
                check(
                    len(selected) == 1
                    and selected[0].startswith("/")
                    and ":" not in selected[0],
                    "missing OverlayFS directory",
                )
                paths.extend(selected)
            check(
                len(set(paths)) == (1 if option == "lowerdir" else 16), "wrong sharing topology"
            )
    if kind in ("layerfs", "layerwb"):
        check(
            config["pin"]["source"] == "1a8d46c24de70d217fa95e510c85beb2575ecfc6"
            and "sqlite" in config["store"]
            and "linux-host" in config["store"],
            "wrong LayerFS",
        )
    if kind in ("scorpio", "full"):
        check(
            info["mst_final"]["views"] == 16
            and info["mst_ready"]["snapshot"] == info["mst_final"]["snapshot"],
            "source drift",
        )
    for stage in ("total", "commands", "import", "worktrees", "provision", "persist"):
        costs(info, stage)
    conserve(info["provision"], [info["import"], info["worktrees"]])
    conserve(info["total"], [info["provision"], info["commands"], info["persist"]])
    out = {
        s + "_" + k: info[s][k]
        for s in ("import", "worktrees", "provision", "commands", "persist", "total")
        for k in LAT
    }
    out.update(
        {
            stage + "_" + op: sum(r[stage + "_" + op] for r in points)
            for stage in ("prepare", "run", "sync")
            for op in ("read", "write")
        }
    )
    blocks = info["bytes"]
    check(
        set(blocks) == {"seed", "checkouts", "upper", "store", "control", "auxiliary"}
        and all(type(v) is int and v >= 0 and v % 512 == 0 for v in blocks.values()),
        "invalid footprint",
    )
    out.update(
        footprint=sum(blocks.values()),
        **{"allocated_" + k: v for k, v in blocks.items()},
        control=info["bytes"]["control"],
        vm_total_peak=info["memory"]["vm_used_peak"],
        service_rss=max(
            info["memory"]["layerfs_rss_peak"], info["memory"].get("scorpio_rss_peak", 0)
        ),
        source_rss=info["memory"].get("source_rss_peak", 0),
    )
    return out


def frozen_inputs(root):
    """Verify only positively selected local files. Never trust paths in a manifest."""
    names = {
        "protocol.json",
        "bootstrap.sha256",
        "layer-pin.json",
        "scorpio-pin.json",
        "commits.json",
        "fork.json",
    }
    items = {}
    for line in (root / "freeze.sha256").read_text(encoding="utf-8").splitlines():
        digest, sep, name = line.partition("  ")
        check(sep and DIGEST.fullmatch(digest) and name not in items, "bad freeze list")
        items[name] = digest
    check(
        all(items.get(name) == sha(root / name) for name in names), "input changed after freeze"
    )
    pins = data(root / "scorpio-pin.json")
    check(
        all(items.get(n) == pins[n] for n in ["scorpio", "snapshot_source"]),
        "different native binary",
    )
    return items


def native_repair(root):
    """A failed FUSE read can require a corrective build before its first sample."""
    seal = root / "repair.sha256"
    if not seal.exists():
        return None
    items = {}
    for line in seal.read_text(encoding="utf-8").splitlines():
        digest, sep, name = line.partition("  ")
        check(sep and DIGEST.fullmatch(digest) and name not in items, "bad repair list")
        items[name] = digest
    before = data(root / "scorpio-pin.json")
    after = data(root / "repair-pin.json")
    check(
        all(items[k] == sha(root / k) for k in ("freeze.sha256", "repair-pin.json"))
        and items["repair-v1/scorpio"] == after["scorpio"]
        and after["predecessor"] == before["scorpio"] != after["scorpio"]
        and COMMIT.fullmatch(after["commit"])
        and DIGEST.fullmatch(after["source_files_sha256"])
        and items["repair-v1/snapshot_source"]
        == before["snapshot_source"]
        == after["snapshot_source"],
        "wrong native correction",
    )
    return sha(seal)


def check_pin(root, info, layout, repair=None):
    selected = native_repair(root) if layout == "scorpio" else None
    check(selected == repair, "wrong remedy for source layout")
    if layout in {"layerfs", "layerwb", "scorpio", "full"}:
        k = "layer" if layout.startswith("layer") else "scorpio"
        if selected:
            k = "repair"
        expected = data(root / (k + "-pin.json"))
        reported = info["config"]["pin"]
        check(expected.items() <= reported.items(), "layout binary or source pin changed")


def read_case(root, args, history, version, bootstrap, trace=False, *, storage_validator=None):
    label, producer, live, store, wave, fmt, phase, traced, links, layout = args
    check(ID.fullmatch(label) and wave in ("novel", "shift", "fork"), "unexpected replay label")
    receipt = data(root / "receipts" / (label + ".done.json"))
    check(receipt["case"] == args and receipt["freeze"] == version, "case drift")
    stamp = root / (label + ".times.json")
    proof_path = root / "proof" / (label + ".proof.json")
    check(
        sha(stamp) == receipt["times"] and sha(proof_path) == receipt["proof"], "case tampering"
    )
    t = data(stamp)
    check(
        t["plan"]
        == dict(
            links=links,
            label=label,
            rev=producer,
            live=int(live),
            store=store,
            wave=wave,
            index=fmt,
            phase=phase,
            trace=traced,
            source=("wt" if layout == "steady" else "layout/wt"),
            bootstrap=bootstrap,
            scripts=version,
        ),
        "wrong experiment",
    )
    proof = data(proof_path)
    rs = []
    for i in range(21):
        p = root / "lab" / label / (str(i) + ".json")
        check(sha(p) == proof[p.name], "round record changed")
        rs.append(data(p))
    validate_points(rs, history, wave, proof)
    identity = fingerprint(
        [
            [
                r[k]
                for k in (
                    "commit",
                    "tree",
                    "projection",
                    "driver",
                    "private_inputs",
                    "revisions",
                    "leaf",
                )
            ]
            + [sorted(r["dirty"] + r.get("public_restored", []))]
            for r in rs
        ]
    )
    public = fingerprint(
        [[r[k] for k in ("commit", "tree", "projection", "driver")] for r in rs]
    )
    points = [details(label, r, history[r["i"]]) for r in rs[1:]]
    base = label.rstrip("0123456789")
    result = dict(
        case=label,
        variant=base,
        block=int(label[len(base) :]),
        wave=wave,
        identity=identity,
        public_identity=public,
        **timing(t, rs, points),
    )
    check(
        result["public"] == receipt["executions"] and result["restored"] == receipt["restored"],
        "other compiler invocation",
    )
    check(
        all(r["i"] == 0 or r.get("producer", "cargo") == producer for r in rs),
        "unexpected actual engine",
    )
    if layout != "steady":
        path = root / (label + ".layout.json")
        check(sha(path) == receipt["layout"], "layout changed")
        info = data(path)
        check(info["label"] == label, "mixed layout receipts")
        if storage_validator is None:
            check_pin(root, info, layout, receipt.get("native_repair"))
        else:
            storage_validator(root, info, layout, receipt)
        result.update(filesystem(info, layout, points))
    if traced == "trace":
        counts = data(root / "receipts" / (label + ".counts.json"))
        check(
            trace
            and counts["count"] == result["with_analysis"] == sum(counts["names"].values())
            and counts["public"] == result["public"]
            and counts["restored"] == result["restored"],
            "process counter failed",
        )
    elif not trace:
        check(traced == "no", "unexpected tracer")
    crate = []
    for r in rs[1:]:
        events = {e["name"]: e for e in r["events"] if e["event"] == "buck_public"}
        for name in sorted(r["dirty"] + r.get("public_restored", [])):
            role = (
                "link"
                if name == DRIVER
                else ("direct" if name in r["crates"] else "downstream")
            )
            action = "compile" if name in r["dirty"] else "restore"
            e = events.get(name, {})
            crate.append(
                dict(
                    case=label,
                    step=r["i"],
                    crate=name,
                    role=role,
                    action=action,
                    cache=e.get("cache", "none"),
                    packed=e.get("packed", 0),
                    materialized=e.get("materialized", 0),
                    borrowed=e.get("borrowed", 0),
                    ns=e.get("elapsed_ns", 0),
                    archive=e.get("archive", ""),
                    metadata=e.get("metadata", ""),
                )
            )
    return result, points, crate


def delta(old, new):
    """Percent change in paired costs. Preserve each pair, including regressions."""
    return (new / old - 1) * 100 if old else None


def desc(numbers):
    xs = [x for x in numbers if x is not None]
    return dict(median=median(xs), lo=min(xs), hi=max(xs), n=len(xs)) if xs else None


def grouped(records):
    choices = defaultdict(dict)
    for row in records:
        tag = row["variant"]
        block = row["block"]
        check(block not in choices[tag], "duplicate case")
        choices[tag][block] = row
    return choices


def combine(left, right):
    check(
        left["block"] == right["block"]
        and left["public_identity"] == right["public_identity"]
        and left["identity"] != right["identity"]
        and left["wave"] == "shift"
        and right["wave"] == "novel",
        "not a new reader",
    )
    result = {}
    for field in COST + ["edits_" + key for key in LAT] + ["wall", "restored"]:
        a, b = left[field], right[field]
        result[field] = max(a, b) if field.endswith("_peak") else a + b
    return result


def paired(arms, old, new, keys):
    common = sorted(set(arms[old]) & set(arms[new]))
    output = []
    for block in common:
        a, b = arms[old][block], arms[new][block]
        if "identity" in a and "identity" in b:
            check(a["identity"] == b["identity"], "unmatched outcomes")
        for k in keys:
            output.append(
                dict(
                    baseline=old,
                    variant=new,
                    block=block,
                    metric=k,
                    old=a[k],
                    new=b[k],
                    change_pct=delta(a[k], b[k]),
                )
            )
    return output


def analysis(rows, layouts):
    arms = grouped(rows)
    for alias, left, right in [
        ("two_prior", "priorpub", "prior"),
        ("two_new", "publish", "hit"),
    ]:
        arms[alias] = {
            i: combine(a, arms[right][i]) for i, a in arms[left].items() if i in arms[right]
        }
    allkeys = COST + ["wall", "restored", "edits_seconds", "edits_read", "edits_write"]
    pairs = []
    for old, new in (
        ("prior", "live"),
        ("live", "direct"),
        ("direct", "split"),
        ("split", "library"),
        ("library", "hit"),
        ("split", "hit"),
        ("prior", "direct"),
        ("prior", "split"),
        ("prior", "hit"),
        ("priorpub", "publish"),
        ("legacyfork", "reusefork"),
        ("two_prior", "two_new"),
    ):
        pairs += paired(arms, old, new, allkeys)
    source = grouped(layouts)
    extra = ["total_" + k for k in LAT] + [
        "provision_write",
        "import_write",
        "worktrees_write",
        "commands_write",
        "edit_round_write",
        "prepare_write",
        "run_write",
        "sync_write",
        "persist_write",
        "footprint",
        "vm_total_peak",
    ]
    for old in ("git", "lfs", "lwb", "ovl"):
        for new in (
            ("ovl", "lfs", "lwb", "scv")
            if old == "git"
            else ("lwb", "ovl", "scv")
            if old == "lfs"
            else ("ovl", "scv")
            if old == "lwb"
            else ("scv",)
        ):
            pairs += paired(source, old, new, allkeys + extra)
    return pairs


def summarize(rows):
    acc = {}
    for name, group in grouped(rows).items():
        first = next(iter(group.values()))
        acc[name] = {
            k: desc([r[k] for r in group.values()])
            for k, v in first.items()
            if type(v) in (int, float) and k != "block"
        }
    return acc


def write_csv(path, values):
    if not values:
        return
    with path.open("x", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, list(values[0]))
        w.writeheader()
        w.writerows(values)


def collect(root, partial=False):
    frozen_inputs(root)
    proto = data(root / "protocol.json")
    check(proto["rounds"] == 20 and proto["worktrees"] == 16, "bad protocol")
    history = data(root / "commits.json")
    check(
        history == data(Path(__file__).with_name("fixtures") / "stage1-chain.json"),
        "foreign commits",
    )
    version = sha(root / "freeze.sha256")
    bootstrap = sha(root / "bootstrap.sha256")
    datasets = dict(main=[], horizontal=[], checks=[], rounds=[], actions=[])
    seen = set()
    identity = {}
    public = None
    missing = []
    for group in ["main", "horizontal", "checks"]:
        for block in proto[group] if group != "checks" else [proto[group]]:
            for args in block:
                name = args[0]
                check(ID.fullmatch(name) and name not in seen, "ambiguous trial")
                seen.add(name)
                if not (root / "receipts" / (name + ".done.json")).is_file():
                    missing.append(name)
                    continue
                summary, rounds, actions = read_case(
                    root, args, history, version, bootstrap, group == "checks"
                )
                key = summary["wave"]
                value = summary["identity"]
                check(value == identity.setdefault(key, value), "mismatched inputs or outputs")
                if key != "fork":
                    if public is None:
                        public = summary["public_identity"]
                    check(public == summary["public_identity"], "different public result")
                datasets[group].append(summary)
                datasets["rounds"].extend(rounds)
                datasets["actions"].extend(actions)
    check(not missing or partial, "missing protocol arms " + str(missing[:8]))
    pairs = analysis(datasets["main"], datasets["horizontal"])
    datasets["paired"] = pairs
    summary = dict(
        version=version,
        native_repair=native_repair(root),
        bootstrap=bootstrap,
        protocol=sha(root / "protocol.json"),
        missing=missing,
        main=summarize(datasets["main"]),
        horizontal=summarize(datasets["horizontal"]),
    )
    return datasets, summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument(
        "--partial", action="store_true", help="inspect only, mark the missing cases"
    )
    args = ap.parse_args()
    check(not args.dest.exists(), "existing export")
    datasets, summary = collect(args.root, args.partial)
    args.dest.mkdir(mode=0o700)
    for name, rows in datasets.items():
        write_csv(args.dest / (name + ".csv"), rows)
    (args.dest / "summary.json").write_text(
        json.dumps(summary, sort_keys=True, indent=1) + "\n"
    )
    print({k: len(v) for k, v in datasets.items()}, "missing", len(summary["missing"]))


if __name__ == "__main__":
    main()
