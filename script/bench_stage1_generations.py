#!/usr/bin/env python3
"""Run the matched Buck2 workload inside bench_stage1_layout --generations.

Only for an offline disposable Linux VM with the sealed stage1 seed. The
layout owner controls writer quiescence. The systemd scopes measure all
compiler children, while the enclosing process measures both file systems.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import time

from stage1_checkout import check
from worktree_generation import check_isolated


def mark():
    os.sync()
    io = list(map(int, Path("/sys/block/vda/stat").read_text().split()))
    return time.monotonic(), io[2] * 512, io[6] * 512, io[0], io[4]


def interval(a, b):
    keys = ("seconds", "read", "write", "read_ops", "write_ops")
    return dict(zip(keys, [y - x for x, y in zip(a, b, strict=True)], strict=True))


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def validate(rows, history):
    check(len(rows) == len(history) == 21, "incomplete stage1 run")
    check(
        len({k for r in rows[1:] for k in r["private_inputs"]}) == 320, "reused private input"
    )
    for i, r in enumerate(rows):
        check(
            r["i"] == i
            and r["commit"] == history[i]
            and len(set(r["leaf"])) == 16
            and len(set(r["private_inputs"])) == 16
            and r["revisions"] == [i] * 16,
            "wrong private workload",
        )
        index = r["index_bytes"]
        check(
            index["mode"] == "split" and index["files"] >= index["worktrees"] == 17,
            "unequal Git index policy",
        )
        check(
            [sum(d[j] for d in r["io_parts"].values()) for j in (0, 1)] == r["io"],
            "incomplete IO accounting",
        )
        if not i:
            check(r["dirty"] == ["rustc_driver"], "different starting compiler")
            continue
        d = r["transition"]
        p = r["propagation"]
        check(
            r["producer"] == "buck2"
            and d["rebased"] == 16
            and d["prior"] == rows[i - 1]["private_inputs"]
            and (d["tree"], d["revision"], d["previous"])
            == (r["tree"], history[i], history[i - 1]),
            "transition did not reach Buck2",
        )
        if i > 1:
            check(d["base"] == rows[i - 1]["transition"]["target"], "non-contiguous lower")
        check(
            set(p["materialized"]) == set(p["compiled"]) | set(p["restored"])
            and set(p["direct"]) | set(p["downstream"])
            == set(p["materialized"]) | set(p["pruned"])
            and set(p["compiled"]) == set(r["dirty"]) - {"rustc_driver"}
            and set(p["restored"]) == set(r["public_restored"]) - {"rustc_driver"},
            "public event accounting drift",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument(
        "--store", required=True, help="private store under the fixture's shared/"
    )
    args = parser.parse_args()
    root = Path.cwd()
    script = Path(__file__).resolve().parent
    kind = os.environ.get("SCORPIO_STAGE1_GENERATIONS")
    check(
        __debug__
        and kind in ("erofs", "layerfs")
        and os.environ["SCORPIO_STAGE1_TREES"] == "layout/wt",
        "invoke through the generation layout controller",
    )
    check_isolated(root / "lab/layout")
    check(
        re.fullmatch("[a-z]+[0-9]+", args.label) and re.fullmatch("[a-z0-9]+", args.store),
        "invalid trial label or store",
    )
    result = root / (args.label + ".times.json")
    work = root / "lab" / args.label
    store = root / "shared" / args.store
    check(
        not os.path.lexists(work)
        and not os.path.lexists(result)
        and store.resolve(strict=True) == store
        and store.is_dir()
        and store.stat().st_uid == os.getuid()
        and not store.stat().st_mode & 0o077,
        "existing output or invalid private action cache",
    )
    parent = subprocess.check_output(
        ["sudo", "-n", "readlink", "/proc/1/ns/mnt"], text=True
    ).strip()
    login = pwd.getpwuid(os.getuid())
    epoch = fingerprint(root / "bootstrap.sha256")
    plan = dict(
        label=args.label,
        rev="buck2",
        live=2048,
        store=args.store,
        wave="novel",
        kind=kind,
        index="split",
        phase="drain",
        links="exact",
        source="layout/wt",
        trace="no",
        bootstrap=epoch,
        scripts=fingerprint(root / "freeze.sha256"),
    )
    print(plan, flush=True)

    def launch(first, last):
        env = dict(
            HOME=login.pw_dir,
            PATH="/usr/bin:/bin",
            LANG="C.UTF-8",
            SCORPIO_PUBLIC_CACHE=store,
            SCORPIO_PUBLIC_EPOCH=epoch,
            SCORPIO_PUBLIC_SCOPE="rustc-shared-v1",
            SCORPIO_STAGE1_INDEX="split",
            SCORPIO_STAGE1_PHASE_IO="drain",
            SCORPIO_STAGE1_TREES="layout/wt",
            SCORPIO_PUBLIC_LINKS="exact",
            SCORPIO_PUBLIC="buck2",
            SCORPIO_PRIVATE_SCHEDULE="every",
            SCORPIO_LIVE_DRIVER_MIB=2048,
            SCORPIO_BOUNDARY="adaptive",
            SCORPIO_PARENT_MNT=parent,
            SCORPIO_LINK_SCRATCH="yes" if first else "no",
            SCORPIO_STAGE1_GENERATIONS=kind,
        )
        subprocess.run(
            [
                "sudo",
                "-n",
                "/usr/bin/systemd-run",
                "--quiet",
                "--scope",
                "-p",
                "IOAccounting=yes",
                "-p",
                "MemoryAccounting=yes",
                "/usr/sbin/runuser",
                "-u",
                login.pw_name,
                "--",
                "/usr/bin/env",
                *(f"{k}={v}" for k, v in env.items()),
                "/usr/bin/python3",
                "-B",
                script / "bench_stage1_waves.py",
                script,
                "novel",
                "new",
                args.label,
                str(first),
                str(last),
            ],
            check=True,
        )

    start = mark()
    launch(0, 0)
    first = mark()
    launch(1, 20)
    end = mark()
    rows = [read(work / f"{i}.json") for i in range(21)]
    validate(rows, read(script / "fixtures/stage1-chain.json"))
    times = dict(
        plan=plan,
        warm=interval(start, first),
        edits=interval(first, end),
        all=interval(start, end),
    )
    with result.open("x") as stream:
        json.dump(times, stream, sort_keys=True)
    print("ARM_OK", args.label, round(times["edits"]["seconds"], 3), flush=True)


if __name__ == "__main__":
    main()
