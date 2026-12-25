#!/usr/bin/env python3
"""Partition branch invalidation by own source and resolved Buck2 inputs.

Never infer freshness from file names or API strings. Match every actual hit
to a published result with the same key and verified output fingerprints. Do
not export scoped keys, host paths, raw command lines or input environments.
"""

import argparse
from collections import Counter
from pathlib import Path
import json

from report_stage1_public import (
    DIGEST,
    DRIVER,
    NAMES,
    check,
    collect,
    data,
    execution,
    sha,
    validate_points,
    write_csv,
)


def signature(event):
    archive, meta = event["archive"], event.get("metadata")
    check(
        DIGEST.fullmatch(archive) and DIGEST.fullmatch(event["key"]), "missing action receipt"
    )
    if event["name"] == DRIVER:
        check(meta is None, "unexpected driver metadata")
    else:
        check(
            meta and DIGEST.fullmatch(meta) and DIGEST.fullmatch(event["source"]),
            "missing Rust fingerprints",
        )
    return event["name"], archive, meta


def events(root, label):
    # Exclude the independent anchor. Read only the same files as collect().
    result = {}
    for i in range(1, 21):
        row = data(root / "lab" / label / f"{i}.json")
        check(i == row["i"], "wrong step")
        for e in row["events"]:
            if e["event"] != "buck_public":
                continue
            name = e["name"]
            point = i, name
            check(NAMES.fullmatch(name) and point not in result, "duplicate crate")
            check(e["cache"] in {"published", "restored", "disabled"}, "unknown disposition")
            signature(e)
            check(
                (name in row["public_restored"]) == (e["cache"] == "restored"),
                "counter mismatch",
            )
            role = (
                "link"
                if name == DRIVER
                else ("direct" if name in row["crates"] else "downstream")
            )
            result[point] = dict(e, role=role)
    return result


def publication(records):
    result = {}
    for pos, e in records.items():
        check(e["cache"] == "published" and e["key"] not in result, "not a fresh publication")
        result[e["key"]] = pos, signature(e)
    return result


def partition(reference, branch, *, exact):
    index = publication(reference)
    check(reference and branch, "empty public graph")
    if exact:
        check(reference.keys() == branch.keys(), "different shared frontier")
    rows = []
    for point in sorted(branch):
        e = branch[point]
        old = reference.get(point)
        linked = e["name"] == DRIVER
        hit = e["cache"] == "restored"
        found = index.get(e["key"])
        check(hit == (found is not None), "unexplained public hit or miss")
        if hit:
            check(found[1] == signature(e), "wrong cached artifact")
        else:
            check(e["cache"] == "published", "not a cold result")
        same = None if linked or not old else old["source"] == e["source"]
        if old and old["key"] == e["key"]:
            check(same is not False and hit, "source was ignored")
        if exact:
            check(
                hit and found[0] == point and same is not False,
                "not an exact cross-worktree reuse",
            )
        if linked:
            cause = "link_hit" if hit else "link_rebuilt"
        elif hit:
            cause = "restored"
        elif old is None:
            cause = "additional_action"
        elif same:
            cause = "same_source_different_inputs"
        else:
            cause = "changed_package"
        rows.append(
            dict(
                step=point[0],
                crate=point[1],
                role=e["role"],
                reason=cause,
                same_package=int(same) if same is not None else None,
                same_metadata=int(old["metadata"] == e["metadata"])
                if old and not linked
                else None,
                same_archive=int(old["archive"] == e["archive"]) if old else None,
                inputs=e["inputs"],
                supplier_step=found[0][0] if hit else None,
            )
        )
    return rows


def compare(root, provider, reader, fork):
    source = events(root, provider)
    replay = partition(source, events(root, reader), exact=True)
    rows = partition(source, events(root, fork), exact=False)
    tally = Counter(r["reason"] for r in rows)
    missing = sorted(set(source) - {(r["step"], r["crate"]) for r in rows})
    return dict(
        same_history=len(replay),
        branches=len(rows),
        by_reason=dict(tally),
        only_in_source=[[i, n] for i, n in missing],
    ), rows


def verify_private_pair(reference, old, hit, earlier):
    """Require the same public work, matching private results, and zero warm input overlap."""
    shared = ("tree", "commit", "driver", "projection", "crates", "files", "schedule")
    edits = set()
    for before, a, b in zip(reference, old, hit, strict=True):
        check(all(before[k] == a[k] == b[k] for k in shared), "changed public inputs")
        check(
            all(a[k] == b[k] for k in ("leaf", "private_inputs", "revisions")),
            "different private result",
        )
        check(
            sorted(a["dirty"])
            == sorted(b["public_restored"])
            == sorted(before["public_restored"])
            and not a.get("public_restored")
            and not b["dirty"],
            "wrong public frontier",
        )
        check(edits.isdisjoint(b["private_inputs"]), "repeated private source")
        edits.update(b["private_inputs"])
    check(edits.isdisjoint(earlier), "private input overlap")
    return len(edits)


def independent(root):
    """Audit the disjoint replay without adding a traced sample to timings."""
    control = data(root / "independent.complete.json")
    plan = sha(root / "disjoint.sha256")
    check(control["plan"] == plan, "independent seal drift")
    history = data(root / "commits.json")
    sets = []
    for tag, key, mode, live, cache, fmt, links in (
        ("separateold1", "baseline", "cargo", 0, "disabled", "none", "off"),
        ("separatehit1", "candidate", "buck2", 2048, "fastseed", "split", "exact"),
    ):
        t = data(root / (tag + ".times.json"))["plan"]
        check(
            t
            == dict(
                label=tag,
                rev=mode,
                store=cache,
                live=live,
                index=fmt,
                links=links,
                phase="off",
                wave="disjoint",
                trace="trace",
                scripts=plan,
                source="wt",
                bootstrap=sha(root / "bootstrap.sha256"),
            ),
            "wrong independent plan",
        )
        proof = data(root / "proof" / (tag + ".proof.json"))
        rows = []
        for i in range(21):
            p = root / "lab" / tag / f"{i}.json"
            check(sha(p) == proof[p.name], "unverified independent row")
            rows.append(data(p))
        validate_points(rows, history, "disjoint", proof)
        total = Counter()
        for row in rows[1:]:
            check(row.get("producer", "cargo") == mode, "incorrect independent engine")
            total.update(execution(row))
        counts = control[key]
        check(
            total["leaf"] == 320
            and total["public"] + total["restored"] == 224
            and counts["count"] == total["with_analysis"] == sum(counts["names"].values())
            and counts["public"] == total["public"]
            and counts["restored"] == total["restored"],
            "incorrect independent counts",
        )
        sets.append(rows[1:])
    # The main report already verified these trials. Compare against both
    # waves and the very same warm action population as the filesystem test.
    reference = [data(root / "lab/git1" / f"{i}.json") for i in range(1, 21)]
    used = {
        d
        for tag in ("publish1", "hit1")
        for i in range(1, 21)
        for d in data(root / "lab" / tag / f"{i}.json")["private_inputs"]
    }
    check(
        control["seed_overlap"] == control["novel_overlap"] == 0
        and verify_private_pair(reference, *sets, used) == control["disjoint"] == 320,
        "incomplete disjoint control",
    )
    ref = events(root, "git1")
    current = events(root, "separatehit1")
    check(len(ref) == 224 and ref.keys() == current.keys(), "different restored set")
    for point, e in current.items():
        old = ref[point]
        check(
            old["cache"] == e["cache"] == "restored"
            and old["key"] == e["key"]
            and signature(old) == signature(e),
            "not the same warm result",
        )
    return dict(
        private_sources=320,
        overlap=0,
        restored=len(ref),
        baseline=control["baseline"]["count"],
        candidate=control["candidate"]["count"],
    )


def summarize(root):
    datasets, summary = collect(root)
    check(not summary["missing"], "missing cases")
    blocks = {v["block"] for v in datasets["main"] if v["variant"] == "reusefork"}
    check(blocks == set(range(1, 5)), "unpaired branch block")
    all_rows = []
    first = None
    for block in sorted(blocks):
        result, rows = compare(
            root, "publish" + str(block), "hit" + str(block), "reusefork" + str(block)
        )
        if first is None:
            first = result, rows
        else:
            check((result, rows) == first, "different invalidation in a repeat")
        all_rows.extend(dict(block=block, **r) for r in rows)
    for block in (5, 6):
        a = events(root, "publish" + str(block))
        b = events(root, "hit" + str(block))
        check(
            len(partition(a, b, exact=True)) == first[0]["same_history"],
            "missing repeat action",
        )
    result = dict(blocks=len(blocks), **first[0])
    if (root / "independent.complete.json").is_file():
        result["independent"] = independent(root)
    return result, all_rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("destination", type=Path)
    args = ap.parse_args()
    summary, rows = summarize(args.root)
    args.destination.mkdir(mode=0o700)
    write_csv(args.destination / "cascade.csv", rows)
    with (args.destination / "cascade.json").open("x") as f:
        json.dump(summary, f, sort_keys=True)
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
