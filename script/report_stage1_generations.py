#!/usr/bin/env python3
"""Recheck a completed generation experiment and emit anonymous, numeric tables.

Run on the offline receipts, not on a live layout. Only the reviewed fields below
are exported. In particular do not copy mount options, process details, source
files, commands, credentials or absolute paths to the publication directory.
"""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
from statistics import median
import tempfile

from bench_stage1_generation_plan import HISTORY, fingerprint, plan, read
from stage1_link_witness import SCHEMA, audit
from stage1_checkout import check

SYSTEMS = ("ScorpioFS", "LayerFS")
STATES = ("fresh", "reuse")
COUNTERS = ("seconds", "read", "write", "read_ops", "write_ops")
TOTALS = (
    "total_seconds",
    "total_read",
    "total_write",
    "total_read_ops",
    "total_write_ops",
    "vm_peak",
    "scope_peak",
    "edit_scope_peak",
    "provision_seconds",
    "import_seconds",
    "worktrees_seconds",
    "anchor_seconds",
    "edits_seconds",
    "edits_read",
    "edits_write",
    "commands_seconds",
    "persist_seconds",
    "provision_write",
    "anchor_write",
    "persist_write",
    "prepare_read",
    "prepare_write",
    "update_seconds",
    "request_seconds",
    "seal_seconds",
    "switch_seconds",
    "index_seconds",
    "buck_seconds",
    "source_blocks",
    "refault_pages",
    "edit_cpu_us",
    "edit_sys_us",
    "edit_busy_ms",
    "action_store_blocks",
    "setup_seconds",
)
WAVES = (
    "seconds",
    "update_seconds",
    "request_seconds",
    "buck_seconds",
    "read",
    "write",
    "prepare_write",
    "prepare_read",
    "scope_peak_to_date",
)


def digest_sequence(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def compare(pairs):
    """Preserve pairing. No speed ranking when a denominator is zero."""
    check(len(pairs) == 6, "need six complete blocks")
    check(all(a >= 0 and b >= 0 for a, b in pairs), "negative measurement")
    left, right = zip(*pairs, strict=True)
    result = dict(s=median(left), l=median(right), wins=sum(a < b for a, b in pairs))
    if min(right):
        changes = [100 * (a / b - 1) for a, b in pairs]
        result.update(change=median(changes), low=min(changes), high=max(changes))
    return result


def matrix(rows, fields):
    """Compute changes within the same state, block and measurement window."""
    by_pair = {(row["block"], row["system"]): row for row in rows}
    check(len(rows) == len(by_pair) == 12, "missing or duplicate member")
    check(len({(r["state"], r.get("step")) for r in rows}) == 1, "mixed treatments")
    return {
        field: compare(
            [tuple(by_pair[i, system][field] for system in SYSTEMS) for i in range(1, 7)]
        )
        for field in fields
    }


def history_row(r):
    p, d = r["propagation"], r["transition"]
    m, f = d["mst"], d["fetched"]
    direct = p["direct"]
    downstream = p["downstream"]
    check(all(re.fullmatch(r"[a-z0-9_]+", c) for c in direct + downstream), "crate name")
    check(
        len(set(direct + downstream)) == len(direct) + len(downstream)
        and m["objects"] == f["object_items"] + f["chunk"]
        and f["raw"] == 0
        and d["changed"]
        and d["merged"] == 0
        and r["files"] == len(d["changed"]),
        "unexpected input set or object accounting",
    )
    return dict(
        step=r["i"],
        parent=d["previous"],
        commit=r["commit"],
        tree=r["tree"],
        changed=r["files"],
        gitlinks=d["links"],
        files=r["files"] - d["links"],
        direct=len(direct),
        downstream=len(downstream),
        pruned=len(p["pruned"]),
        driver=int(p["driver"]),
        direct_crates=" ".join(direct),
        downstream_crates=" ".join(downstream),
        metadata_requests=f["meta"],
        object_items=f["object_items"],
        chunks=f["chunk"],
        content_bytes=f["content_bytes"],
        page_bytes=m["page_bytes"],
        pages=m["wire_pages"],
        directories=m["compared_directories"],
        skipped=m["skipped_subtrees"],
        entries=m["entries"],
        private_inputs_sha256=digest_sequence(r["private_inputs"]),
        private_outputs_sha256=digest_sequence(r["leaf"]),
        public_driver_sha256=r["driver"],
    )


def wave(r):
    d = r["transition"]
    p = r["propagation"]
    check(r["status"] == ["executed"] * 16, "missing private execution")
    check(
        len(r["dirty"]) + len(r["public_restored"])
        == len(p["materialized"]) + int(p["driver"]),
        "public driver accounting",
    )
    out = dict(
        step=r["i"],
        commit=r["commit"],
        seconds=r["synced"],
        update_seconds=d["elapsed"],
        request_seconds=d["request"],
        seal_seconds=d["seal"],
        switch_seconds=d["switch"],
        index_seconds=d["index"],
        retire_seconds=d.get("retire"),
        project_seconds=d.get("project"),
        buck_seconds=r["build"],
        verify_seconds=r["verify"],
        checkout_seconds=r["checkout"],
        scope_peak_to_date=r["mem"][0],
        read=r["io"][0],
        write=r["io"][1],
        private_rebased=d["rebased"],
        private_compiled=16,
        private_linked=16,
        public_compiled=len(r["dirty"]),
        public_restored=len(r["public_restored"]),
        proof_us=d["mst"]["proof_us"],
        lower_depth=d.get("depth"),
        folded_layers=d.get("consumed"),
        written_paths=d["written"],
    )
    check(out["seconds"] >= out["update_seconds"] + out["buck_seconds"], "nested timing")
    for key in ("prepare", "run", "sync"):
        out[key + "_read"], out[key + "_write"] = r["io_parts"][key]
    return out


def check_final(result, rows):
    end = rows[-1]
    members = result["members"]
    check(
        result["driver"] == end["driver"]
        and [m["index"] for m in members] == list(range(16))
        and [m["leaf"] for m in members] == end["leaf"]
        and len({m["marker"] for m in members}) == 16
        and len({m["status"] for m in members}) == 1
        and all(re.fullmatch("[0-9a-f]{64}", m["program"]) for m in members),
        "missing final compiler checks",
    )


def case_row(layout, clock, rows, waves, cache_bytes):
    output = {}
    for name in ("total", "import", "worktrees", "provision", "commands", "persist"):
        for key in COUNTERS:
            output[name + "_" + key] = layout[name][key]
    for name, phase in [("anchor", "warm"), ("edits", "edits")]:
        for key in COUNTERS:
            output[name + "_" + key] = clock[phase][key]
    for key in COUNTERS:
        check(
            abs(clock["all"][key] - clock["edits"][key] - clock["warm"][key]) < 1e-5,
            "inner counter",
        )
        check(clock["all"][key] <= layout["commands"][key] + 1e-5, "outer counter")
    for key in ("seconds", "read", "write"):
        check(sum(r[key] for r in waves) <= output["edits_" + key] + 1e-5, "wave boundary")
    mem = layout["memory"]
    pressure = layout["pressure"]["phases"]["total"]["guest"]
    check(pressure["pswpin"] == pressure["pswpout"] == 0, "swap during trial")
    check(mem["vm_used_peak"] > 0 and mem["samples"] > 0, "no VM sampling")
    usage = layout["bytes"]
    check(
        set(usage)
        == {
            "store",
            "changes",
            "sealed",
            "retained",
            "upper",
            "control",
            "checkouts",
            "seed",
            "auxiliary",
            "transport",
        },
        "unknown allocation component",
    )
    output.update(
        setup_seconds=layout.get("base_preparation", {}).get("seconds", 0),
        vm_peak=mem["vm_used_peak"],
        vm_samples=mem["samples"],
        scope_peak=max(r["mem"][0] for r in rows),
        edit_scope_peak=max(w["scope_peak_to_date"] for w in waves),
        refault_pages=pressure["workingset_refault_file"],
        major_faults=pressure["pgmajfault"],
        source_blocks=sum(usage.values()),
        action_store_blocks=cache_bytes,
    )
    for k in sorted(usage):
        output["source_" + k] = usage[k]
    for k in (
        "update_seconds",
        "request_seconds",
        "seal_seconds",
        "switch_seconds",
        "index_seconds",
        "buck_seconds",
        "prepare_read",
        "prepare_write",
        "public_compiled",
        "public_restored",
        "private_compiled",
        "private_linked",
        "private_rebased",
    ):
        output[k] = sum(w[k] for w in waves)
    return output


def collect(home):
    order = read(home / "comparison.json")
    check(order == plan("second"), "wrong predeclared order")
    run = read(home / "accepted.json")
    for key, name in dict(
        plan="comparison.json",
        seal="freeze.sha256",
        pins="release3/pin.json",
        bootstrap="bootstrap.sha256",
        seed="second.ready",
    ).items():
        check(run["protocol"][key] == fingerprint(home / name), "pin drift for " + key)
    check(read(home / "commits.json") == read(HISTORY), "history mismatch")
    labels = [c["label"] for g in order["groups"] for c in g["pair"]]
    check(labels == run["results"] and len(run["signature"]) == 21, "unfinished experiment")
    check(
        run["protocol"]["witness"] == SCHEMA and set(run["proofs"]) == set(labels),
        "unverified driver inputs",
    )
    programs = read(home / "final-functions.json")
    check([p["label"] for p in programs] == labels, "incomplete program verification")
    scorpio = read(home / "release3/pin.json")
    layer = read(home / "layer-pin.json")
    for ident in (scorpio["commit"], scorpio["nydus_source"], layer["source"]):
        check(re.fullmatch("[a-f0-9]{40}", ident), "invalid source pin")
    check(
        layer["version"] == "2.0.0" and scorpio["nydus_version"] == "3.0.0",
        "unexpected versions",
    )
    cases, rounds, common = [], [], []
    for group in order["groups"]:
        block, state = group["block"], group["state"]
        for pos, sample in enumerate(group["pair"], 1):
            label = sample["label"]
            links = home / "proof" / (label + ".links.json")
            check(fingerprint(links) == run["proofs"][label], "changed link receipt")
            audit(home, group, sample, run["signature"])
            stamps = read(links)["steps"]
            system = "LayerFS" if sample["kind"] == "layerfs" else "ScorpioFS"
            base = dict(
                trial=len(cases) + 1,
                case=label,
                block=block,
                state=state,
                position=pos,
                system=system,
            )
            layout = read(home / (label + ".layout.json"))
            cfg = layout["config"]
            check(
                cfg["generations"] == scorpio
                and cfg["pin"] == (layer if system == "LayerFS" else scorpio),
                "source drift",
            )
            check(("base_preparation" in layout) == (state == "reuse"), "wrong timing boundary")
            clock = read(home / (label + ".times.json"))
            rows = [read(home / "lab" / label / f"{i}.json") for i in range(21)]
            current = programs[len(cases)]
            check_final(current, rows)
            check(current["members"] == programs[0]["members"], "program mismatch")
            history = [history_row(r) for r in rows[1:]]
            if not common:
                common = history
            check(history == common, "source or artifact mismatch")
            waves = [wave(r) for r in rows[1:]]
            sizes = (home / (label + ".size")).read_text().splitlines()
            amount, path = sizes[0].split()
            check(path == "shared/" + sample["store"] and int(amount) > 0, "cache allocation")
            case = case_row(layout, clock, rows, waves, int(amount))
            check(
                case["private_rebased"]
                == case["private_compiled"]
                == case["private_linked"]
                == 320
                and (case["public_compiled"], case["public_restored"])
                == ((224, 0) if state == "fresh" else (0, 224)),
                "unmatched work",
            )
            for values in waves:
                act = rows[values["step"]]["activity"]
                values.update(
                    edit_cpu_us=act["cpu_us"],
                    edit_sys_us=act["sys_us"],
                    edit_busy_ms=act["io_ms"],
                )
                proof = stamps.get(str(values["step"]))
                libs = list(proof["libs"].values()) if proof else []
                values.update(
                    link_key=proof["actual"] if proof else "",
                    reference_link_key=proof["reference"] if proof else "",
                    rcgu_differences=sum(x["actual"] != x["reference"] for x in libs),
                    audited_members=sum(x.get("members", 0) for x in libs),
                )
            case.update(
                edit_cpu_us=sum(x["edit_cpu_us"] for x in waves),
                edit_sys_us=sum(x["edit_sys_us"] for x in waves),
                edit_busy_ms=sum(x["edit_busy_ms"] for x in waves),
                links_verified=len(stamps),
                link_keys_differing=sum(x["actual"] != x["reference"] for x in stamps.values()),
                rcgu_differences=sum(x["rcgu_differences"] for x in waves),
                audited_members=sum(x["audited_members"] for x in waves),
            )
            cases.append({**base, **case})
            rounds.extend({**base, **values} for values in waves)
    meta = dict(
        plan_sha256=run["protocol"]["plan"],
        seal_sha256=run["protocol"]["seal"],
        history_sha256=order["chain"],
        bootstrap_sha256=run["protocol"]["bootstrap"],
        link_witness=SCHEMA,
        proof_sha256=digest_sequence(run["proofs"]),
        stage1_signature=digest_sequence(run["signature"]),
        scorpio=scorpio["commit"],
        layerfs=layer["source"],
        nydus=scorpio["nydus_source"],
        anchor=common[0]["parent"],
        tip=common[-1]["commit"],
        cases=len(cases),
        edits=len(rounds),
        final_compilers=sum(len(p["members"]) for p in programs),
    )
    return meta, cases, rounds, common


def aggregate(cases, rounds):
    results = {}
    for state in STATES:
        samples = [c for c in cases if c["state"] == state]
        edits = [r for r in rounds if r["state"] == state]
        check(
            len(edits) == 240
            and sum(c["position"] == 1 and c["system"] == "ScorpioFS" for c in samples) == 3,
            "unbalanced sequence",
        )
        results[state] = dict(
            overall=matrix(samples, TOTALS),
            waves=[matrix([r for r in edits if r["step"] == n], WAVES) for n in range(1, 21)],
        )
    return results


def table(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def export(home, destination):
    meta, cases, rounds, chain = collect(home)
    results = aggregate(cases, rounds)
    check(not destination.exists(), "choose a new destination")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        target = Path(tmp) / "tables"
        target.mkdir()
        table(target / "trials.csv", cases)
        table(target / "rounds.csv", rounds)
        table(target / "history.csv", chain)
        with (target / "summary.json").open("x", encoding="utf-8") as f:
            json.dump(
                dict(protocol=meta, comparisons=results),
                f,
                allow_nan=False,
                sort_keys=True,
                indent=2,
            )
            f.write("\n")
        target.rename(destination)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("receipts", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    export(args.receipts, args.output)


if __name__ == "__main__":
    main()
