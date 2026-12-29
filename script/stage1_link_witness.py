"""Audit independently compiled rustc archives AFTER timing, never for lookup.

Incremental rustc assigns a new seven-character invocation_temp to CGU objects.
Both the GNU archive name table and rustc's lib.rmeta-link member contain these
temporary basenames. The link action must still key on the exact files. This
module compares two successful builds and records every actual key separately.
It cannot be imported by the producer or used to authorize a cache hit.
"""

import json
import mmap
from pathlib import Path
import re
import tempfile

import stage1_object as ar
from stage1_catalog import ordered
from stage1_checkout import check
from stage1_units import graph_inputs, resolve

SCHEMA = "stage1-invocation-proof-v1"
DRIVER = "rustc_driver"


def read(path):
    return json.loads(path.read_bytes())


def suffixes(blob, stem):
    """Locate generated name tokens only in the two expected name lists."""
    check(re.fullmatch(r"[a-z0-9_]+-[a-f0-9]{16}", stem), "unexpected rlib stem")
    check(blob[:8] == b"!<arch>\n", "non-GNU archive")
    pos = 8
    sections = {}
    for key in (b"/", b"//", b"lib.rmeta/", b"lib.rmeta-link/"):
        header = blob[pos : pos + 60]
        check(
            len(header) == 60
            and header[:16].rstrip() == key
            and header[-2:] == b"\x60\n"
            and header[48:58].strip().isdigit(),
            "unexpected rlib structure",
        )
        size = int(header[48:58])
        start = pos + 60
        pos = start + size + (size % 2)
        check(size > 0 and pos <= len(blob), "invalid archive size")
        if key in (b"//", b"lib.rmeta-link/"):
            check(size <= ar.MAX_INDEX, "oversized name list")
            sections[key] = (start, blob[start : start + size])

    pattern = re.compile(re.escape(stem.encode()) + rb"\.[0-9a-z]{25}\.([0-9a-z]{7})\.rcgu\.o")
    slots = []
    groups = []
    tokens = set()
    for base, region in sections.values():
        names = []
        for m in pattern.finditer(region):
            slots.append(base + m.start(1))
            names.append(m.group())
            tokens.add(m.group(1))
        groups.append(names)
    names, linked = groups
    check(
        0 < len(names) <= 4096
        and len(names) == len(set(names))
        and names == linked
        and len(tokens) == 1,
        "inconsistent temporary names",
    )
    table = b"".join(n + b"/\n" for n in names)
    # rustc_codegen_llvm also carries ordinary C++ wrappers. Validate
    # those names and compare all their bytes, without any ignored slots.
    tail = sections[b"//"][1].removeprefix(table)
    check(
        sections[b"//"][1].startswith(table)
        and re.fullmatch(rb"(?:[a-f0-9]{16}-[A-Za-z0-9_]+\.o/\n)*\n?", tail)
        and sections[b"lib.rmeta-link/"][1].startswith(b"\x7fELF"),
        "unrecognized name sections",
    )
    offset = 0
    wrappers = [x for x in tail.split(b"/\n") if x not in (b"", b"\n")]
    for n in names + wrappers:
        header = blob[pos : pos + 60]
        check(
            len(header) == 60
            and header[-2:] == b"\x60\n"
            and header[48:58].strip().isdigit()
            and header[:16].rstrip() == b"/" + str(offset).encode(),
            "unexpected object member",
        )
        size = int(header[48:58])
        pos += 60 + size + (size % 2)
        offset += len(n) + 2
        check(size > 0 and pos <= len(blob), "invalid object member size")
    check(pos == len(blob), "unexpected member after codegen units")
    return slots, tokens.pop().decode("ascii")


def compare(a, b, stem):
    """Require literal equality outside those slots, including all .o bytes."""
    check(len(a) == len(b), "different archive sizes")
    slots, nonce = suffixes(a, stem)
    other, warm_nonce = suffixes(b, stem)
    check(slots == other, "different name layout")
    cursor = 0
    for start in slots:
        check(
            a[cursor:start] == b[cursor:start], "different bytes outside the invocation names"
        )
        cursor = start + 7
    check(a[cursor:] == b[cursor:], "different object code")
    return dict(members=len(slots) // 2, actual_nonce=nonce, reference_nonce=warm_nonce)


def entry(cache, key):
    check(ar.HEX.fullmatch(key), "invalid action key")
    folder = cache / key / "ready"
    check(folder.resolve(strict=True) == folder, "indirect action cache")
    body, tag = json.loads(ar.sealed(folder / "index", ar.MAX_INDEX))
    check(ar.files.key(body) == tag and body[:2] == [ar.FORMAT, key], "wrong cache key or tag")
    return body[2]


def unpack(cache, key, info, seed, dest):
    data = ar.sealed(cache / key / "ready/pack", 3 * ar.LIMIT)
    ar.decode(info, data, seed, dest)
    return dest.read_bytes()


def verify_archive(cache, ref, job, event):
    key = event["key"]
    actual = entry(cache, key)
    other = entry(ref, key)
    check(
        actual["sha256"] == event["archive"] and actual["meta"] == event["metadata"],
        "different emitted rlib or rmeta",
    )
    fields = {"packed", "sha256"}
    check(
        {k: v for k, v in actual.items() if k not in fields}
        == {k: v for k, v in other.items() if k not in fields},
        "different metadata, recipe or shared object ranges",
    )
    result = dict(
        key=key, actual=actual["sha256"], reference=other["sha256"], metadata=actual["meta"]
    )
    if cache != ref:
        anchor = Path(job["original"])
        check(
            anchor.is_absolute()
            and anchor.resolve(strict=True) == anchor
            and 0 < anchor.stat().st_size <= ar.LIMIT,
            "invalid rlib anchor",
        )
        with (
            tempfile.TemporaryDirectory(dir="/dev/shm") as tmp,
            anchor.open("rb") as stream,
            mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as seed,
        ):
            left = unpack(cache, key, actual, seed, Path(tmp) / "observed.rlib")
            right = unpack(ref, key, other, seed, Path(tmp) / "reference.rlib")
            result.update(compare(left, right, anchor.stem.removeprefix("lib")))
    return result


def driver_inputs(active, jobs, deps, field):
    names = ordered(deps, active)
    return [
        (Path(jobs[n]["original"]).with_suffix(ext).name, active[n][what])
        for ext, what in [(".rlib", field), (".rmeta", "metadata")]
        for n in names
    ]


def make(home, label, store, seed, rows, raw):
    """Only called by the offline operator after retiring all live mounts."""
    check(
        re.fullmatch("[a-z]+[0-9]+", label)
        and store in (label, seed)
        and re.fullmatch("[a-z]+", seed)
        and not (home / "lab/layout").exists(),
        "bad proof scope",
    )
    folder = home / "lab" / label / "cell/commands"
    jobs = {p.stem: read(p) for p in folder.glob("*.json")}
    deps = {k: set(job["deps"]) for k, job in jobs.items() if k != DRIVER}
    command = jobs[DRIVER]
    cache = home / "shared" / store
    ref = home / "shared" / seed
    check(all(job["cache_root"] == str(cache) for job in jobs.values()), "mixed caches")
    platform = ar.sha((home / "live.json").read_bytes() + (home / "stage.json").read_bytes())
    src = Path(read(home / "stage.json")["env"]["PWD"])
    sequence = resolve(read(home / "units.json"), src)
    active = {}
    steps = {}
    for row in rows[1:]:
        calls = {e["name"]: e for e in row["events"] if e["event"] == "buck_public"}
        if not calls:
            continue
        link = calls.pop(DRIVER)
        libs = {n: verify_archive(cache, ref, jobs[n], e) for n, e in calls.items()}
        active.update(libs)
        check(len(active) == link["inputs"], "missing driver inputs")
        source = graph_inputs(src, row["commit"], sequence, platform)[-1][1]
        actual = ar.key_for(command, source, driver_inputs(active, jobs, deps, "actual"))
        reference = ar.key_for(command, source, driver_inputs(active, jobs, deps, "reference"))
        check(
            link["key"] == actual
            and entry(cache, actual)["sha256"]
            == link["archive"]
            == entry(ref, reference)["sha256"],
            "exact driver input or output drift",
        )
        steps[str(row["i"])] = dict(
            source=source, actual=actual, reference=reference, output=link["archive"], libs=libs
        )
    return dict(schema=SCHEMA, label=label, raw=raw, steps=steps)


def verify(record, label, rows, raw, warm):
    """Check the recorded result against raw, immutable per-step evidence."""
    check(
        record["schema"] == SCHEMA and record["label"] == label and record["raw"] == raw,
        "stale link receipts",
    )
    verified = {}
    for row in rows[1:]:
        calls = {e["name"]: e for e in row["events"] if e["event"] == "buck_public"}
        if not calls:
            continue
        step = row["i"]
        proof = record["steps"][str(step)]
        link = calls.pop(DRIVER)
        check(
            proof["actual"] == link["key"]
            and proof["output"] == link["archive"]
            and ar.HEX.fullmatch(proof["reference"])
            and ar.HEX.fullmatch(proof["source"])
            and (not warm or proof["actual"] == proof["reference"])
            and set(calls) == set(proof["libs"]),
            "wrong link or library set",
        )
        refs = []
        for name, event in calls.items():
            lib = proof["libs"][name]
            check(
                lib["key"] == event["key"]
                and lib["metadata"] == event["metadata"]
                and lib["actual"] == event["archive"]
                and ar.HEX.fullmatch(lib["reference"]),
                "unverified emitted library",
            )
            if warm:
                check(lib["actual"] == lib["reference"], "warm library changed")
            else:
                x, y = lib["actual_nonce"], lib["reference_nonce"]
                check(
                    0 < lib["members"] <= 4096
                    and re.fullmatch("[a-z0-9]{7}", x)
                    and re.fullmatch("[a-z0-9]{7}", y)
                    and (x == y) == (lib["actual"] == lib["reference"]),
                    "wrong archive witness",
                )
            refs.append((name, lib["reference"]))
        # The full real keys stay in the raw record. The comparison binds the
        # exact key and output for the common, separately verified reference.
        verified[step] = (proof["source"], proof["reference"], proof["output"], sorted(refs))
    check(
        set(map(str, verified)) == set(record["steps"]) and len(verified) == 11,
        "not eleven links",
    )
    return verified


def produce(home, label, store, seed):
    from bench_stage1_generation_plan import signature
    from worktree_generation import record

    rows = [read(home / "lab" / label / f"{i}.json") for i in range(21)]
    proof = make(home, label, store, seed, rows, signature(rows))
    dest = home / "proof" / (label + ".links.json")
    check(not dest.exists(), "existing witness")
    record(dest, proof)


def audit(home, group, case, reference):
    """Compare the original observations and the separately proved links.

    Every trial keeps its original SHA-256 signature. Compare the complete
    non-link trace normally and the link's verified recipe and output through
    the common reference. Never replace the physical key in a measurement.
    """
    import bench_stage1_generation_plan as original

    label = case["label"]
    raw = original.audit(home, group, case, None)
    rows = [read(home / "lab" / label / f"{i}.json") for i in range(21)]
    proof = read(home / "proof" / (label + ".links.json"))
    links = verify(proof, label, rows, raw, group["state"] == "reuse")
    others = [
        dict(
            row,
            events=[
                e
                for e in row["events"]
                if not (e["event"] == "buck_public" and e["name"] == DRIVER)
            ],
        )
        for row in rows
    ]
    signatures = [
        ar.files.key([SCHEMA, base, links.get(i)])
        for i, base in enumerate(original.signature(others))
    ]
    check(
        reference is None or signatures == reference,
        "non-link or verified driver identity mismatch",
    )
    return signatures
