#!/usr/bin/env python3
"""Measure page sharing for identical Rust sources in private worktrees.

Independent of the build timers. In every group all readers remain alive and
hold all mappings until every smaps sample has been collected. This is a
selected source mapping diagnostic. PSS excludes filesystem daemon memory,
compressed backing pages and any non-mapped page cache.
"""

import argparse
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys

from bench_stage1_layout import Layout, ROOT
from stage1_checkout import check

FIELDS = ("Rss", "Pss", "Shared_Clean", "Private_Clean", "Shared_Dirty", "Private_Dirty")
HEADER = re.compile(
    r"^[0-9a-f]+-[0-9a-f]+ ([-rwxsp]+) ([0-9a-f]+) ([0-9a-f]+:[0-9a-f]+) ([0-9]+)\s+(.*)$"
)
NAME = re.compile(r"compiler/[a-zA-Z0-9_.\-/]+\.rs")


def sources(db, ref):
    output = subprocess.check_output(
        ["git", "--git-dir", db, "ls-tree", "-rlz", ref, "--", "compiler"]
    )
    candidates = []
    for row in output.split(b"\0"):
        if not row:
            continue
        info, path = row.split(b"\t", 1)
        mode, kind, oid, n = info.split()
        name = os.fsdecode(path)
        if mode == b"100644" and kind == b"blob" and NAME.fullmatch(name):
            candidates.append((int(n), name, oid))
    items = {}
    for size, name, oid in sorted(candidates, reverse=True):
        code = subprocess.check_output(["git", "--git-dir", db, "cat-file", "blob", oid])
        check(len(code) == size, "wrong source size")
        items[name] = [size, sha256(code).hexdigest()]
        if sum(v[0] for v in items.values()) >= 8 * 2**20:
            break
    check(
        len(items) >= 1 and sum(v[0] for v in items.values()) >= 8 * 2**20,
        "not enough Rust inputs",
    )
    return items


def mappings(text, items, page_kib):
    found = {}
    current = None
    for line in text.splitlines():
        if re.match(r"^[0-9a-f]+-", line):
            current = None
            m = HEADER.fullmatch(line)
            if not m:
                continue
            rel = m.group(5).partition("/compiler/")[2]
            path = "compiler/" + rel
            if not rel or path not in items:
                continue
            check(
                path not in found and m.group(1) == "r--p" and int(m.group(2), 16) == 0,
                "duplicate or modified file mapping",
            )
            current = dict(device=m.group(3), inode=int(m.group(4)))
            found[path] = current
        elif current is not None:
            k, _, v = line.partition(":")
            if k in FIELDS:
                check(k not in current and v.split()[1:] == ["kB"], "bad smaps counter")
                current[k] = int(v.split()[0])
    check(set(found) == set(items), "missing file mapping")
    for name, entry in found.items():
        size = items[name][0]
        rss = ((size + page_kib * 1024 - 1) // (page_kib * 1024)) * page_kib
        check(
            entry["Rss"] == rss
            and 0 < entry["Pss"] <= rss
            and sum(entry[k] for k in FIELDS[2:]) == rss
            and entry["inode"] > 0,
            "nonresident pages or inconsistent mapping stats",
        )
    return found


def reader(root):
    items = json.loads(sys.stdin.readline())
    hold = []
    try:
        for name, (size, digest) in items.items():
            path = root / name
            check(
                NAME.fullmatch(name)
                and ".." not in path.parts
                and path.resolve(strict=True) == path
                and path.stat().st_size == size,
                "unsafe input",
            )
            with path.open("rb") as f:
                m = mmap.mmap(f.fileno(), 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ)
            hold.append(m)
            check(sha256(m).hexdigest() == digest, "unmatched source")
        print("READY", flush=True)
        check(sys.stdin.readline() == "sample\n", "missing sample barrier")
        result = mappings(Path("/proc/self/smaps").read_text(), items, mmap.PAGESIZE // 1024)
        print(json.dumps(result, sort_keys=True), flush=True)
        check(sys.stdin.readline() == "exit\n", "early teardown")
    finally:
        for m in hold:
            m.close()


def receive(child):
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        check(selector.select(90), "reader timed out")
        line = child.stdout.readline()
        check(line and child.poll() is None, "reader exited before barrier")
        return line.strip()


def measure(paths, items):
    workers = []
    try:
        for path in paths:
            c = subprocess.Popen(
                [sys.executable, "-B", Path(__file__).resolve(), "--reader", path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            workers.append(c)
            c.stdin.write(json.dumps(items) + "\n")
            c.stdin.flush()
        for c in workers:
            check(receive(c) == "READY", "reader failed")
        for c in workers:
            c.stdin.write("sample\n")
            c.stdin.flush()
        records = [json.loads(receive(c)) for c in workers]
        check(all(c.poll() is None for c in workers), "lost an active reader")
        for c in workers:
            c.stdin.write("exit\n")
            c.stdin.flush()
        for c in workers:
            check(c.wait(timeout=30) == 0, "failed mmap child")
        totals = [
            {k: sum(fields[k] for fields in group.values()) for k in FIELDS}
            for group in records
        ]
        ids = [len({(r[name]["device"], r[name]["inode"]) for r in records}) for name in items]
        return dict(
            readers=len(workers),
            per_reader_kib=totals,
            total_kib={k: sum(t[k] for t in totals) for k in FIELDS},
            distinct_mappings_min=min(ids),
            distinct_mappings_max=max(ids),
        )
    finally:
        for c in workers:
            if c.poll() is None:
                c.kill()
                c.wait(timeout=30)
            c.stdin.close()
            c.stdout.close()


def profile(kind, items, ref):
    native = kind == "erofs"
    case = Layout(
        kind,
        False,
        Path("image-pin.json" if native else "layer-pin.json"),
        ref,
        native_dir="image-v1" if native else None,
    )
    try:
        case.prepare()
        case.activate(False)
        case.populate()
        os.sync()
        results = []
        for n in [1, 2, 16]:
            r = measure(case.paths[:n], items)
            results.append(r)
            print(
                "SOURCE_PAGES_OK",
                kind,
                n,
                r["total_kib"],
                r["distinct_mappings_min"],
                flush=True,
            )
        case.verify(ref)
        return dict(kind=kind, pin=case.meta["pin"], results=results)
    finally:
        case.unmount()
        if len(case.gitdirs) == len(case.paths):
            case.retire()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    args = ap.add_mutually_exclusive_group(required=True)
    args.add_argument("--reader", type=Path)
    args.add_argument("--dest", type=Path)
    a = ap.parse_args()
    if a.reader:
        reader(a.reader)
        return
    check(
        not a.dest.exists()
        and os.getuid() != 0
        and subprocess.check_output(
            ["sudo", "-n", "readlink", "/proc/1/ns/mnt"], text=True
        ).strip()
        != os.readlink("/proc/self/ns/mnt"),
        "private directory and namespace required",
    )
    commits = json.loads(
        Path(__file__).with_name("fixtures").joinpath("stage1-chain.json").read_bytes()
    )
    check(commits == json.loads(Path("commits.json").read_bytes()), "wrong source history")
    ref = commits[0]
    items = sources(ROOT.parent / "rust.git", ref)
    results = [profile(kind, items, ref) for kind in ("erofs", "layerfs")]
    v = dict(commit=ref, files=items, page_size=mmap.PAGESIZE, results=results)
    with a.dest.open("x") as f:
        json.dump(v, f, sort_keys=True)
    print("SOURCE_PAGES_COMPLETE", len(items), sum(i[0] for i in items.values()), flush=True)


if __name__ == "__main__":
    main()
