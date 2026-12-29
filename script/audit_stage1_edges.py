#!/usr/bin/env python3
"""Independently reconstruct metadata propagation across two stage1 histories.

Run locally inside the trusted fixture after a replay. Uses captured commands,
not executed commands, and writes only crate names and aggregate counts.
No compiler, Cargo or cache writer runs. Never export the command directory.
A shortest declared route is a witness, not proof that it is the only route.
"""

import argparse
from collections import Counter
import json
from pathlib import Path

from report_stage1_public import DRIVER, NAMES, check, data, sha, validate_points, write_csv
from stage1_catalog import ordered, trees
from stage1_object import key_for
from stage1_units import digest


def declared(jobs):
    """Direct --extern edges, distinct from rustc's transitive binary inputs."""
    paths = {
        str(Path(job["original"]).with_suffix(".rmeta")): name for name, job in jobs.items()
    }
    check(len(paths) == len(jobs), "ambiguous metadata path")
    out = {}
    for name, job in jobs.items():
        args = job["argv"]
        values = []
        for i, arg in enumerate(args):
            if arg == "--extern":
                check(i + 1 < len(args), "truncated extern")
                values.append(args[i + 1])
            elif arg.startswith("--extern="):
                values.append(arg[len("--extern=") :])
        imports = {v.partition("=")[2] for v in values}
        out[name] = {paths[p] for p in imports & paths.keys()}
        check(out[name] <= set(job["deps"]), "extern not covered by compiler trace")
    return out


def routes(graph, direct, source, metadata):
    """Return a deterministic shortest path via changed explicit metadata inputs."""
    check(
        graph.keys() == direct.keys() and source <= graph.keys() and metadata <= graph.keys(),
        "unknown crate in movement graph",
    )
    paths = {}
    for name in ordered(graph, graph):
        check(direct[name] <= graph[name], "undeclared active edge")
        if name in source:
            paths[name] = (name,)
            continue
        parents = [paths[p] for p in direct[name] & metadata if p in paths]
        if parents:
            paths[name] = min(parents, key=lambda x: (len(x), x)) + (name,)
    return paths


def hashes(jobs, actions, deps):
    return [
        (Path(jobs[p]["original"]).with_suffix(".rmeta").name, actions[p]["metadata"])
        for p in sorted(deps)
    ]


def verify_step(jobs, state, current):
    # Recheck *carried* actions too: an old result is only current when
    # the selected tree and every active metadata operand still reconstruct it.
    graph = {}
    for name, event in state.items():
        job = jobs[name]
        source = digest([[pkg, current[pkg]] for pkg in job["packages"]])
        check(event["source"] == source, "package tree drift")
        deps = state.keys() & set(job["deps"])
        check(event["inputs"] == len(deps), "different metadata arity")
        check(
            key_for(job, source, hashes(jobs, state, deps)) == event["key"],
            "action does not match its active .rmeta inputs",
        )
        graph[name] = deps
    return graph


def read_jobs(root, tag):
    base = root / "lab" / tag / "cell" / "commands"
    check(base.resolve(strict=True) == base, "foreign cell")
    jobs = {}
    for path in sorted(base.glob("*.json")):
        check(path.is_file() and not path.is_symlink(), "foreign command")
        job = data(path)
        name = job["name"]
        check(path.stem == name and NAMES.fullmatch(name) and name not in jobs, "wrong job")
        if name != DRIVER:
            jobs[name] = {k: v for k, v in job.items() if k != "cache_root"}
    check(
        jobs and all(set(x["deps"]) <= jobs.keys() for x in jobs.values()), "incomplete graph"
    )
    return jobs


def replay(root, tag, mode, history, jobs, src):
    proof_path = root / "proof" / (tag + ".proof.json")
    receipt = data(root / "receipts" / (tag + ".done.json"))
    check(receipt["proof"] == sha(proof_path), "wrong proof")
    proof = data(proof_path)
    reports = []
    for i in range(21):
        p = root / "lab" / tag / f"{i}.json"
        check(sha(p) == proof[p.name], "unverified point")
        reports.append(data(p))
    validate_points(reports, history, mode, proof)
    state = {}
    for r in reports[1:]:
        batch = [e for e in r["events"] if e["event"] == "buck_public" and e["name"] != DRIVER]
        active = {e["name"] for e in batch}
        check(len(active) == len(batch) and active <= jobs.keys(), "invalid action names")
        state.update((e["name"], e) for e in batch)
        check(len(state) == r["public_units"], "missing live provider")
        graph = verify_step(jobs, state, trees(src, r["commit"]))
        yield r["i"], active, graph, state.copy()


def compare_step(i, batch, jobs, graph, direct, before, after):
    source = {k for k in graph if before[k]["source"] != after[k]["source"]}
    metadata = {k for k in graph if before[k]["metadata"] != after[k]["metadata"]}
    visible = {k: graph[k] & direct[k] for k in graph}
    path = routes(graph, visible, source, metadata)
    rows = []
    edges = []
    for c in sorted(batch):
        old, new = before[c], after[c]
        deps = graph[c]
        moved = deps & metadata
        explicit = moved & visible[c]
        restored = new["cache"] == "restored"
        check(
            old["cache"] == "published" and new["cache"] in ("published", "restored"),
            "unexpected publication",
        )
        check(
            restored == (old["key"] == new["key"]) == (c not in source and not moved),
            "unexplained cache result",
        )
        if restored:
            check(old["archive"] == new["archive"] and c not in metadata, "bad reuse")
        elif c not in source:
            # Substitute only the original upstream metadata *in memory*.
            # A digest comparison never authorizes a real build or restoration.
            check(
                moved
                and key_for(jobs[c], new["source"], hashes(jobs, before, deps)) == old["key"],
                "upstream metadata did not explain key divergence",
            )
        reason = (
            "restored"
            if restored
            else "changed_package"
            if c in source
            else "same_source_different_inputs"
        )
        chain = path.get(c, ())
        rows.append(
            dict(
                step=i,
                crate=c,
                reason=reason,
                inputs=len(deps),
                changed=len(moved),
                explicit_changed=len(explicit),
                output_changed=int(c in metadata),
                distance=len(chain) - 1 if chain else None,
                route=" ".join(chain),
            )
        )
        for p in sorted(deps):
            edges.append(
                dict(
                    step=i,
                    crate=c,
                    dependency=p,
                    explicit=int(p in visible[c]),
                    changed=int(p in moved),
                    source_changed=int(p in source),
                )
            )
    return rows, edges


def analyze(root, block):
    history = data(root / "commits.json")
    check(
        history == data(Path(__file__).with_name("fixtures") / "stage1-chain.json"),
        "foreign commits",
    )
    src = Path(data(root / "stage.json")["env"]["PWD"])
    old = f"publish{block}"
    new = f"reusefork{block}"
    jobs = read_jobs(root, old)
    check(jobs == read_jobs(root, new), "different compiler, scope or command")
    direct = declared(jobs)
    rows = []
    edges = []
    pair = (
        replay(root, old, "shift", history, jobs, src),
        replay(root, new, "fork", history, jobs, src),
    )
    for (i, batch, graph, before), (j, other, views, after) in zip(*pair, strict=True):
        check(i == j and batch == other and graph == views, "different active graphs")
        points, arcs = compare_step(i, batch, jobs, graph, direct, before, after)
        rows.extend(points)
        edges.extend(arcs)
    return rows, edges


def summarize(rows, edges):
    affected = [r for r in rows if r["reason"] == "same_source_different_inputs"]
    return dict(
        actions=len(rows) * 2,
        metadata_edges=len(edges),
        changed_inputs=len(affected),
        changed_outputs=sum(r["output_changed"] for r in affected),
        explicit=sum(bool(r["explicit_changed"]) for r in affected),
        distance=dict(Counter(str(r["distance"]) for r in affected)),
        by_reason=dict(Counter(r["reason"] for r in rows)),
        origins=sorted({r["route"].split()[0] for r in affected if r["route"]}),
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("destination", type=Path)
    ap.add_argument(
        "--blocks",
        type=int,
        choices=(2, 3, 4),
        default=4,
        help="Number of complete publication/fork pairs available for an exact repeat check",
    )
    args = ap.parse_args()
    root = args.root.resolve(strict=True)
    rows, edges = analyze(root, 1)
    for block in range(2, args.blocks + 1):
        check(analyze(root, block) == (rows, edges), "unstable dependency propagation")
    totals = dict(blocks=args.blocks, **summarize(rows, edges))
    args.destination.mkdir(mode=0o700)
    write_csv(args.destination / "metadata.csv", rows)
    write_csv(args.destination / "metadata-edges.csv", edges)
    with (args.destination / "metadata.json").open("x") as f:
        json.dump(totals, f, sort_keys=True)
    print("METADATA_OK", json.dumps(totals, sort_keys=True))


if __name__ == "__main__":
    main()
