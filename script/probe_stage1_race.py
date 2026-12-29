#!/usr/bin/env python3
"""Prove that two independent instrumented Buck2 cells coalesce a cold miss.

Run in the same private Linux stage1 lab as probe_buck_public.py. Hold an
empty key's directory lock until /proc/locks sees both *real* waiters. No
runner is modified and no action timing here belongs to a speed comparison.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile
import time

from probe_buck_public import inputs, recipe, setup
from stage1_exec_trace import trace_count
from stage1_object import key_for
from stage1_public import digest, require


def blocked(records, device, inode):
    """Count blocked exclusive opens on exactly one lease, not all FLOCKs."""
    owners = set()
    for line in records:
        fields = line.split()
        if fields[1:5] != ["->", "FLOCK", "ADVISORY", "WRITE"]:
            continue
        major, minor, ino = fields[6].split(":")
        if (int(major, 16), int(minor, 16), int(ino)) == (
            os.major(device),
            os.minor(device),
            inode,
        ):
            owners.add(int(fields[5]))
    return len(owners)


def wait_both(lease, futures):
    st = lease.stat()
    deadline = time.monotonic() + 80
    while time.monotonic() < deadline:
        for f in futures:
            if f.done():
                raise RuntimeError(f"action did not wait: {f.result()!r}")
        n = blocked(Path("/proc/locks").read_text().splitlines(), st.st_dev, st.st_ino)
        if n == 2:
            require(not (lease / "ready").exists(), "unexpected preexisting result")
            return n
        time.sleep(0.025)
    raise TimeoutError("two independent compilers never requested the same cold result")


def private_output(path, isolation):
    """Buck may expose a stable path via internal links to action-specific outputs."""
    require(
        isolation.resolve(strict=True) == isolation
        and path.is_relative_to(isolation)
        and ".." not in path.parts,
        "foreign output path",
    )
    target = path.resolve(strict=True)
    require(target.is_relative_to(isolation) and target.is_file(), "foreign output")
    # Buck's local stash can hardlink one blob into several private layouts.
    # Count real directory entries under this isolation, never symlink aliases.
    st = target.stat()
    if st.st_nlink > 1:
        links = 0
        for parent, _, files in os.walk(isolation, followlinks=False):
            for name in files:
                here = (Path(parent) / name).lstat()
                if os.path.samestat(here, st):
                    links += 1
        require(links == st.st_nlink, "output linked outside its private root")
    return target


def worker(root, wave):
    """Only this subprocess is traced. Prepare the known-good seed outside it."""
    plan = json.loads((root / "test.json").read_bytes())
    names = {"cold": ["a", "b"], "warm": ["c"], "scope": ["d"], "edit": ["e"]}[wave]

    def build(name):
        cell = root / name
        command = [plan["buck"], "--isolation-dir", "probe-" + name]
        try:
            response = sp.check_output(
                [
                    *command,
                    "build",
                    "--show-full-output",
                    "//:g__driver",
                    "//:g__public_alpha",
                    "//:g__public_beta",
                    "-j",
                    "6",
                ],
                text=True,
                cwd=cell,
                timeout=150,
            )
            outputs = {
                k.split(":")[-1]: Path(v)
                for k, v in (row.split() for row in response.splitlines())
            }
            require(
                set(outputs) == {"g__driver", "g__public_alpha", "g__public_beta"},
                "unexpected Buck targets",
            )
            isolation = cell / "buck-out" / ("probe-" + name)
            program = private_output(outputs["g__driver"], isolation)
            actual = int(sp.check_output([program], text=True))
            require(actual == (16 if name == "e" else 15), "wrong native executable")
            events = [json.loads(p.read_bytes()) for p in (cell / "logs").iterdir()]
            require(
                sorted(e["name"] for e in events) == ["alpha", "beta"], "wrong action graph"
            )
            evidence = {}
            for e in events:
                p = outputs["g__public_" + e["name"]]
                require(
                    digest(private_output(p, isolation)) == e["archive"]
                    and digest(private_output(p.with_suffix(".rmeta"), isolation))
                    == e["metadata"],
                    "shared or mismatched artifact",
                )
                evidence[e["name"]] = {k: e[k] for k in ("archive", "metadata", "key", "cache")}
            return dict(cell=name, value=actual, program=digest(program), actions=evidence)
        finally:
            sp.run([*command, "kill"], cwd=cell, timeout=40, check=False)

    waits = 0
    if wave == "cold":
        lease = root / "cache" / plan["key"]
        lease.mkdir(mode=0o700)
        with ThreadPoolExecutor(2) as pool:
            fd = os.open(lease, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                jobs = [pool.submit(build, name) for name in names]
                waits = wait_both(lease, jobs)
            finally:
                os.close(fd)
            completed = [f.result() for f in jobs]
    else:
        completed = [build(names[0])]
    with (root / (wave + ".json")).open("x") as f:
        json.dump(dict(waiters=waits, jobs=completed), f)


def configure(root, name, profile, keys, scope="first"):
    cell = root / name
    shutil.copytree(root / "template", cell)
    for c in ("alpha", "beta"):
        file = cell / "commands" / (c + ".json")
        job = json.loads(file.read_bytes())
        job.update(
            cache_root=str(root / "cache"), domain=hashlib.sha256(scope.encode()).hexdigest()
        )
        file.write_text(json.dumps(job, sort_keys=True))
        if c == "alpha":
            key = key_for(job, keys[0], [])
    nodes = [
        ("alpha", "alpha-0000000000000000", keys[0], []),
        ("beta", "beta-0000000000000001", keys[1], ["alpha"]),
    ]
    (cell / "BUCK").write_text(
        'load("//:scorpio_stage1.bzl", "scorpio_stage1_graph")\n'
        'scorpio_stage1_graph(name="g", units=[(0, "probe", [])], library="main", '
        'members={}, runner="link_probe.py", public=' + repr((profile, nodes)) + ")\n"
    )
    return key


def execute(root, src, out, stage):
    buck = Path("buck2").resolve(strict=True)
    env, cmd = setup(root / "template", src, stage)
    profile = digest(Path(cmd[0]))
    keys = inputs(src, 7, 2, 1)
    recipe(root / "template", src, out, env, cmd, profile)
    # Name the probe's deliberately private executable link in execve evidence.
    link = root / "template/commands/rustc_driver.json"
    j = json.loads(link.read_bytes())
    j["argv"][1:1] = ["--crate-name", "main"]
    link.write_text(json.dumps(j, sort_keys=True))
    (root / "cache").mkdir(mode=0o700)
    shared = {configure(root, n, profile, keys) for n in "abc"}
    require(len(shared) == 1, "output root in key")
    key = shared.pop()
    require(configure(root, "d", profile, keys, "another") != key, "domain ignored")
    (root / "test.json").write_text(json.dumps(dict(buck=str(buck), key=key)))
    results = {}
    for wave, expect in [
        ("cold", dict(alpha=1, beta=1, main=2)),
        ("warm", dict(main=1)),
        ("scope", dict(alpha=1, beta=1, main=1)),
        ("edit", dict(beta=1, main=1)),
    ]:
        if wave == "edit":
            changed = inputs(src, 7, 2, 2)
            require(changed[0] == keys[0] and changed[1] != keys[1], "wrong input change")
            require(configure(root, "e", profile, changed) == key, "changed unrelated input")
        trace = root / (wave + ".exec")
        sp.run(
            [
                "/usr/bin/strace",
                "--seccomp-bpf",
                "-f",
                "-qq",
                "-tt",
                "-e",
                "trace=execve",
                "-s",
                "250",
                "-o",
                str(trace),
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "--worker",
                str(root),
                wave,
            ],
            check=True,
            timeout=280,
        )
        with trace.open() as f:
            actual = trace_count(f, cmd[0])
        require(actual == Counter(expect), f"wrong rustc count: {actual}")
        r = json.loads((root / (wave + ".json")).read_bytes())
        r["execve"] = dict(actual)
        results[wave] = r
    a, b = results["cold"]["jobs"]
    c, d, e = (results[w]["jobs"][0] for w in ("warm", "scope", "edit"))
    require(results["cold"]["waiters"] == 2, "did not overlap")
    for name in ("alpha", "beta"):
        pair = [t["actions"][name] for t in (a, b)]
        require(sorted(r["cache"] for r in pair) == ["published", "restored"], "duplicate miss")
        first = a["actions"][name]
        require(
            all(
                len({t["actions"][name][k] for t in (a, b, c)}) == 1
                for k in ("archive", "metadata", "key")
            ),
            "wrong receipt",
        )
        require(c["actions"][name]["cache"] == "restored", "no warm hit")
        fresh = d["actions"][name]
        require(fresh["cache"] == "published" and fresh["key"] != first["key"], "scope leak")
    require(
        e["actions"]["alpha"] == c["actions"]["alpha"]
        and e["actions"]["beta"]["cache"] == "published"
        and e["actions"]["beta"]["key"] != c["actions"]["beta"]["key"],
        "bad private invalidation",
    )
    return results


def main(dest):
    stage = json.loads(Path("stage.json").read_bytes())["env"]
    view = Path(stage["PWD"]).parent
    with (
        tempfile.TemporaryDirectory(dir=Path.cwd()) as home,
        tempfile.TemporaryDirectory(dir=view) as src,
        tempfile.TemporaryDirectory(dir=view / "out") as out,
    ):
        result = execute(Path(home), Path(src), Path(out), stage)
    with Path(dest).open("x") as f:
        json.dump(result, f, sort_keys=True)
    print("PUBLIC_RACE_OK", {k: v["execve"] for k, v in result.items()})


if __name__ == "__main__":
    if sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]), sys.argv[3])
    else:
        main(sys.argv[1])
