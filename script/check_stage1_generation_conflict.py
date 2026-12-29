#!/usr/bin/env python3
"""Untimed same-file rebase, post-index rollback and private isolation check.

Use only in the isolated offline stage1 benchmark VM. The measured workload
edits an entry point that never overlaps the public history. Exercise the
same SharedLower implementation here with a real public trait-selection edit.
"""

import argparse
import os
from pathlib import Path

from bench_stage1_layout import Layout
from stage1_checkout import check
from stage1_generations import Generations, read
from worktree_delta import git, text, view_id
from worktree_generation import lock, mkdir, record
from worktree_layers import Conflict, _encode

CHANGED = "compiler/rustc_trait_selection/src/error_reporting/traits/fulfillment_errors.rs"


class BeforePublish(Exception):
    """Fail after switching the group and updating all 16 Git refs."""


def exercise(case, start, target):
    root = case.base
    status = root / "active.json"
    original = read(status)
    reader = Generations(case.db, case.paths, "erofs")
    base = git(case.db, "cat-file", "blob", start + ":" + CHANGED)
    theirs = git(case.db, "cat-file", "blob", target + ":" + CHANGED)
    anchor = case.seed / CHANGED
    check(
        anchor.read_bytes() == base != theirs and os.statvfs(anchor).f_flag & os.ST_RDONLY,
        "missing immutable anchor or fixture change",
    )
    # The first real commit replaces this fallback arm. Add private code
    # on that line in exactly one of 16 otherwise disjoint private edits.
    lines = base.splitlines(keepends=True)
    check(
        b"implemented for" in lines[2334]
        and lines[2334] not in theirs.splitlines(keepends=True),
        "upstream fixture no longer has this hunk",
    )
    lines[2334] = lines[2334].rstrip(b"\n") + b" // conflict\n"
    overlap = b"".join(lines)
    suffixes = [f"\n// private edit in workspace {i}\n".encode() for i in range(16)]
    edits = [base + s for s in suffixes]
    edits[-1] = overlap + suffixes[-1]
    for path, body in zip(case.paths, edits, strict=True):
        (path / CHANGED).write_bytes(body)

    def verify(revision, contents, state):
        check(
            read(status) == state and anchor.read_bytes() == base,
            "unexpected active state or mutated anchor",
        )
        tree = text(case.db, "rev-parse", revision + "^{tree}")
        seen = set()
        for path, body in zip(case.paths, contents, strict=True):
            item = path / CHANGED
            check(
                item.read_bytes() == body
                and text(path, "rev-parse", "HEAD") == revision
                and text(path, "write-tree") == tree
                and text(
                    path,
                    "diff",
                    "--no-ext-diff",
                    "--ignore-submodules=all",
                    "--name-only",
                    "HEAD",
                ).splitlines()
                == [CHANGED]
                and not text(path, "ls-files", "--others"),
                "wrong edit, ref or index",
            )
            seen.add((item.stat().st_dev, item.stat().st_ino))
        check(len(seen) == 16, "private overlays alias")

    def patches():
        return [{CHANGED: _encode((0o644, body))} for body in edits]

    def fail():
        raise BeforePublish()

    with lock(root):
        verify(start, edits, original)
        reject = mkdir(root / "versions/g01")
        delta, _ = reader.request(reject, target)
        try:
            reader.lower.advance(case.db, reject, delta, patches(), fail)
        except Conflict as exc:
            check(exc.paths == [CHANGED], "wrong conflict path")
        else:
            raise AssertionError("accepted overlapping edit")
        verify(start, edits, original)
        check(not (reject / "delta").exists(), "started public writes despite conflict")
        print("CONFLICT_PRESERVED", len(case.paths), flush=True)
        edits[-1] = base + suffixes[-1]
        (case.paths[-1] / CHANGED).write_bytes(edits[-1])
        verify(start, edits, original)
        fault = mkdir(root / "versions/g02")
        delta, _ = reader.request(fault, target)
        try:
            reader.lower.advance(case.db, fault, delta, patches(), fail)
        except BeforePublish:
            pass
        else:
            raise AssertionError("missed injected failure")
        verify(start, edits, original)
        check(
            str(fault) not in Path("/proc/self/mountinfo").read_text(),
            "failed generation still mounted",
        )
        print("POST_INDEX_ROLLBACK", len(case.paths), flush=True)
        accepted = mkdir(root / "versions/g03")
        delta, _ = reader.request(accepted, target)
        current = dict(
            original, i=1, revision=target, view=view_id(target), snapshot=delta.target
        )
        result = reader.lower.advance(
            case.db, accepted, delta, patches(), lambda: record(status, current)
        )
        check(result["merged"] == result["rebased"] == 16, "incomplete rebase")
        check(os.statvfs(reader.lower.layers[0]).f_flag & os.ST_RDONLY, "delta is writable")
        contents = [theirs + s for s in suffixes]
        verify(target, contents, current)
        changed = case.paths[0] / CHANGED
        contents[0] += b"// only in workspace zero\n"
        changed.write_bytes(contents[0])
        verify(target, contents, current)
        print("REBASE_VERIFIED", result["merged"], "FOLLOWUP_ISOLATED", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-dir", required=True)
    args = parser.parse_args()
    chain = read(Path(__file__).with_name("fixtures") / "stage1-chain.json")
    check(chain == read(Path("commits.json")), "wrong source fixture")
    case = Layout(
        "erofs",
        False,
        Path(args.native_dir) / "pin.json",
        chain[0],
        native_dir=args.native_dir,
        generations=True,
        refresh_workers=16,
    )
    try:
        case.prepare()
        case.activate(False)
        case.populate()
        exercise(case, *chain[:2])
    finally:
        case.unmount()
        if len(case.gitdirs) == len(case.paths):
            case.retire()
    check(not case.base.exists(), "layout left behind")
    print("CLEAN")


if __name__ == "__main__":
    main()
