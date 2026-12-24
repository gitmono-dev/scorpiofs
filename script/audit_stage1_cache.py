#!/usr/bin/env python3
"""Independently reconstruct the actual Buck2 results outside the timer.

Run from a trusted private Linux stage1 lab. The seed must be mounted at the
original absolute location and may not change while this check is running.
No compiler or cache writer is invoked. Expand only one library at a time.
"""

from collections import Counter
import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import tempfile

from report_stage1_objects import candidate
from report_stage1_public import data, check, DRIVER, ID, NAMES, sha, write_csv
from stage1_object import (
    FORMAT,
    HEX,
    LIMIT,
    MAX_INDEX,
    decode,
    files,
    native,
    references,
    sealed,
)


def view(binary, metadata):
    members = {
        f"{i}.rcgu.o": (n, hashlib.sha256(memoryview(binary)[start : start + n]).hexdigest())
        for i, (start, n) in enumerate(native(binary))
    }
    check(binary[:8] == b"!<arch>\n" and HEX.fullmatch(metadata), "bad Rust archive")
    return dict(members=members, rmeta=metadata, archive=hashlib.sha256(binary).hexdigest())


def extract(job, event, root, scratch, previous, original):
    key = event["key"]
    check(HEX.fullmatch(key) and HEX.fullmatch(event["metadata"]), "bad publication key")
    folder = files.private(files.private(root / key) / "ready")
    body = sealed(folder / "index", MAX_INDEX)
    record, checksum = json.loads(body)
    check(files.key(record) == checksum and record[:2] == [FORMAT, key], "bad manifest")
    info = record[2]
    payload = sealed(folder / "pack", 3 * LIMIT)
    check(
        info["sha256"] == event["archive"] and info["meta"] == event["metadata"],
        "wrong cached result",
    )
    check(event["packed"] == len(body) + len(payload), "packer length disagreement")
    path = Path(job["original"])
    check(
        path.resolve(strict=True) == path
        and path.is_relative_to(original)
        and path.suffix == ".rlib",
        "not a seed",
    )
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as seed:
        target = scratch / "library.rlib"
        meta, _ = decode(info, payload, seed, target)
        check(hashlib.sha256(meta).hexdigest() == event["metadata"], "metadata mismatch")
        if previous is None:
            m = path.with_suffix(".rmeta")
            check(m.resolve(strict=True) == m, "foreign seed metadata")
            previous = view(seed, sha(m))
        with (
            target.open("rb") as dest,
            mmap.mmap(dest.fileno(), 0, access=mmap.ACCESS_READ) as buf,
        ):
            next_value = view(buf, event["metadata"])
            check(next_value["archive"] == event["archive"], "unverified reconstructed archive")
            check(info["refs"] == references(seed, buf), "unconfirmed seed member")
        target.unlink()
    n = sum(size for start, size, origin in info["refs"])
    check(
        n == event["borrowed"] and len(info["refs"]) == event["parts"],
        "incorrect reused length",
    )
    return next_value, dict(
        archive=next_value["archive"],
        metadata=event["metadata"],
        previous_metadata=previous["rmeta"],
        **candidate(previous, next_value),
        evidence=hashlib.sha256(body).hexdigest(),
        borrowed_bytes=n,
        borrowed_objects=len(info["refs"]),
        packed_bytes=event["packed"],
        library_bytes=info["size"],
        metadata_bytes=info["msize"],
    )


def audit(label, cache, scratch):
    check(
        os.geteuid() != 0
        and ID.fullmatch(label)
        and cache.is_absolute()
        and cache.resolve(strict=True) == cache,
        "trusted lab only",
    )
    root = files.private(cache)
    prefix = Path(data(Path("stage.json"))["env"]["PWD"]).parent / "out"
    check(prefix.resolve(strict=True) == prefix, "unexpected toolchain view")
    history = data(Path("commits.json"))
    expected = data(Path(__file__).with_name("fixtures") / "stage1-chain.json")
    check(history == expected and len(history) == 21, "unexpected commit history")
    path = Path("lab") / label
    proof = data(Path("proof") / (label + ".proof.json"))
    previous = {}
    seen = set()
    results = []
    for i, rev in enumerate(history[1:], 1):
        p = path / f"{i}.json"
        check(sha(p) == proof[p.name], "changed build transcript")
        r = data(p)
        check(r["i"] == i and r["commit"] == rev and r["producer"] == "buck2", "wrong producer")
        events = [e for e in r["events"] if e["event"] == "buck_public"]
        check(
            sorted(e["name"] for e in events) == sorted(r["dirty"])
            and not r["public_restored"],
            "not a plain publisher",
        )
        for e in sorted(events, key=lambda v: v["name"]):
            name = e["name"]
            check(
                NAMES.fullmatch(name) and e["cache"] == "published" and e["key"] not in seen,
                "duplicate or missing result",
            )
            seen.add(e["key"])
            if name == DRIVER:
                continue
            job = data(path / "cell" / "commands" / (name + ".json"))
            check(job["name"] == name and Path(job["cache_root"]) == root, "foreign owner")
            current, result = extract(job, e, root, scratch, previous.get(name), prefix)
            previous[name] = current
            results.append(
                dict(
                    step=i,
                    commit=rev,
                    crate=name,
                    role="direct" if name in r["crates"] else "downstream",
                    **result,
                )
            )
    check({p.name for p in root.iterdir()} == seen, "unexpected extra publications")
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("label")
    ap.add_argument("cache", type=Path)
    ap.add_argument("destination", type=Path)
    args = ap.parse_args()
    check(not os.path.lexists(args.destination), "existing output")
    with tempfile.TemporaryDirectory() as temp:
        rows = audit(args.label, args.cache.resolve(strict=True), Path(temp))
    fields = (
        "same_archive",
        "same_metadata",
        "same_sequence",
        "objects",
        "equal_objects",
        "bytes",
        "equal_bytes",
        "borrowed_bytes",
        "borrowed_objects",
        "packed_bytes",
    )
    print(dict(Counter(r["role"] for r in rows)))
    print({k: sum(r[k] for r in rows if r["role"] == "downstream") for k in fields})
    write_csv(args.destination, rows)


if __name__ == "__main__":
    main()
