#!/usr/bin/env python3
"""Offline comparison of DSO identity, exported names and observed demand.

Run on a disposable Linux replay. Input files are trusted build outputs. The
export set metric deliberately ignores symbol order, addresses and function
sizes. It is a diagnostic, not a replacement for the link/activation gate.
"""

from contextlib import ExitStack
import hashlib
import json
import mmap
from pathlib import Path
import struct
import sys
import zipfile

from demand_elf import Provider, SYSTEM, need


def profile(data, demand, previous):
    binary = Provider(data)
    binary.check(binary.soname, demand)
    table = struct.unpack_from("<Q", data, 40)[0]
    width, n, idx = struct.unpack_from("<HHH", data, 58)
    need(width == 64 and 0 < idx < n, "unsupported section layout")

    def section(i):
        return struct.unpack_from("<IIQQQQIIQQ", data, table + width * i)

    def cstr(start, bound):
        stop = data.find(b"\0", start, bound)
        need(start <= stop, "missing terminator")
        return data[start:stop]

    *_, offset, length, link, info, align, step = section(idx)
    names = {}
    for i in range(n):
        sh = section(i)
        names[cstr(offset + sh[0], offset + length)] = sh
    sym = names[b".dynsym"]
    strs = names[b".dynstr"]
    meta = names[b".rustc"]
    need(sym[9] == 24 and sym[5] % 24 == 0, "unexpected dynamic symbol size")
    exports = set()
    for p in range(sym[4], sym[4] + sym[5], 24):
        pos, info, vis, ndx = struct.unpack_from("<IBBH", data, p)
        if ndx and info >> 4 in (1, 2, 10) and vis & 3 in (0, 3):
            exports.add(cstr(strs[4] + pos, strs[4] + strs[5]))
    need(
        all((n.encode() in exports) == (n not in SYSTEM) for n in demand),
        "section and program table disagree",
    )
    digest = hashlib.sha256()
    for name in sorted(exports):
        digest.update(name)
        digest.update(b"\0")
    result = dict(
        driver=hashlib.sha256(data).hexdigest(),
        metadata=hashlib.sha256(data[meta[4] : meta[4] + meta[5]]).hexdigest(),
        export_sha=digest.hexdigest(),
        count=len(exports),
        demand=len(set(demand) - SYSTEM),
        negative=len(set(demand) & SYSTEM),
        gained=len(exports - previous) if previous is not None else 0,
        lost=len(previous - exports) if previous is not None else 0,
    )
    return result, exports


def examine(steps, handles, leaves):
    last = None
    result = []
    prior = None
    for row in steps:
        demand = set()
        for key in row["actions"]:
            with zipfile.ZipFile(leaves[key]) as z:
                (rec,) = json.loads(z.read("manifest.json"))
                need(key == rec["leaf"]["key"], "driver and member mismatch")
                demand.update(rec["names"])
        with mmap.mmap(handles[row["driver"]].fileno(), 0, access=mmap.ACCESS_READ) as data:
            if row["driver"] == prior:
                live = Provider(data)
                live.check(live.soname, demand)
                item = dict(
                    result[-1],
                    gained=0,
                    lost=0,
                    demand=len(demand - SYSTEM),
                    negative=len(demand & SYSTEM),
                )
            else:
                item, last = profile(data, demand, last)
            need(item["driver"] == row["driver"], "driver corrupted")
        prior = row["driver"]
        result.append(
            dict(
                item,
                step=row["i"],
                commit=row["commit"],
                imports=hashlib.sha256("\n".join(sorted(demand)).encode()).hexdigest(),
            )
        )
    return result


def snapshot(run, file):
    """For retained, fully materialized Buck2 outputs before eviction."""
    with ExitStack() as stack:
        steps = [json.loads((run / f"{i}.json").read_bytes()) for i in range(21)]
        root = run / "cell/buck-out/privategraph/art/root"
        handles = {}
        leaves = {}
        for step in steps:
            files = list((root / "__wt__driver__" / step["driver"][:16]).glob("lib*.so"))
            if step["driver"] not in handles:
                (driver,) = files
                handles[step["driver"]] = stack.enter_context(driver.open("rb"))
        for f in root.glob("__wt__boundary__/*/*/unbound.zip"):
            if f.is_symlink():
                continue
            with zipfile.ZipFile(f) as z:
                (rec,) = json.loads(z.read("manifest.json"))
            leaves[rec["leaf"]["key"]] = f
        file.write_text(json.dumps(examine(steps, handles, leaves), indent=2))


if __name__ == "__main__":
    snapshot(Path(sys.argv[1]), Path(sys.argv[2]))
