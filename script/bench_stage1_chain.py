#!/usr/bin/env python3
"""Offline stage1 compiler replay. Use only in an isolated benchmark VM."""

import hashlib
import json
import os
import re
import subprocess as sp
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path as P
from collections import Counter


def read(p):
    return json.loads(P(p).read_bytes())


def run(*a, cwd=None):
    return sp.check_output(a, cwd=cwd, text=True).strip()


def git(p, *a):
    return run("git", "-c", "core.preloadindex=false", *a, cwd=p)


def mono():
    return time.monotonic()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stats():
    b = list(map(int, P("/sys/block/vda/stat").read_text().split()))
    return [512 * b[2], 512 * b[6]]


def mem(cg):
    d = dict(i.split() for i in (cg / "memory.stat").read_text().splitlines())
    return [int((cg / "memory.peak").read_text()), int(d["anon"]), int(d["file"])]


def save(p, o):
    b = json.dumps(o, sort_keys=True).encode()
    if not p.exists() or p.read_bytes() != b:
        p.write_bytes(b)


def across(f):
    with ThreadPoolExecutor(16) as tp:
        return list(tp.map(f, range(16)))


def main():
    if not __debug__:
        raise SystemExit("Keep assertions enabled for the replay verifier")
    root = P.cwd().resolve()
    if len(sys.argv) != 5:
        raise SystemExit(
            "Run from a disposable, prepared VM lab: bench_stage1_chain.py {old|new} LABEL FIRST LAST"
        )
    stage = read("stage.json")
    env = stage["env"]
    src = P(env["PWD"])
    out = src.parent / "out"
    host = env["CFG_COMPILER_HOST_TRIPLE"]
    runtime = out / host / "stage1"
    args = read("live.json")
    (lib,) = [P(x.split("=", 1)[1]) for x in args if x.startswith("rustc_driver=")]
    (binary,) = [
        "rustc_main" + x.split("=", 1)[1] for x in args if x.startswith("extra-filename=")
    ]
    leaf = "compiler/rustc/src/main.rs"
    wts = [src] + [root / "lab/wt" / str(i) for i in range(1, 16)]
    # Pin the rollup's first-parent chain. Never mix independent path histories.
    history = read(P(__file__).with_name("fixtures") / "stage1-chain.json")
    assert (
        len(history) == 21
        and history
        == git(
            src, "rev-list", "--first-parent", "--reverse", "--max-count=21", history[-1]
        ).splitlines()
    )
    assert len({p.resolve(strict=True) for p in wts}) == 16
    assert all(
        P(git(p, "rev-parse", "--show-toplevel")) == p and (p / ".git").is_file() for p in wts
    )
    for p in wts:
        # Only the untracked projection marker belongs to this benchmark.
        assert not set(git(p, "ls-files", "--others").splitlines()) - {".scorpio-compiler-tree"}
        git(p, "diff", "--quiet", "HEAD")
        assert (
            not git(p, "ls-files", "--", ".scorpio-compiler-tree")
            and not (p / ".scorpio-compiler-tree").is_symlink()
        )

    cg = P("/sys/fs/cgroup") / P("/proc/self/cgroup").read_text().strip().split("::")[-1].lstrip(
        "/"
    )
    arm, label, a, b = sys.argv[1:]
    assert arm in ("old", "new") and re.fullmatch("[a-zA-Z0-9]+", label)
    assert 0 <= int(a) <= int(b) <= 20 and label != "wt"
    repo = P(__file__).resolve().parents[1]
    work = root / "lab" / label
    cell = work / "cell"
    cache = work / "cache"
    logs = cell / "logs"
    scope = "rustc-history"
    platform = sha((root / "live.json").read_bytes() + (root / "stage.json").read_bytes())
    mainname = ".scorpio-compiler-tree"
    check = dict(args=["--version"], stdout_prefix="rustc 1.98.0-dev", stderr="")
    runtime_lib = str(runtime / "lib") + ":" + env["LD_LIBRARY_PATH"]
    recipe = dict(
        src=str(src),
        out=str(out),
        producer=[
            "/usr/bin/python3",
            "x.py",
            "build",
            "--config",
            str(out / "engine/batch.toml"),
            "--build-dir",
            str(out),
            "--stage",
            "1",
            "-j",
            "5",
            "compiler/rustc",
        ],
        library=str(lib.relative_to(out)),
        leaf=leaf,
        argv=args,
        binary=binary,
        env={
            k: env[k]
            for k in [
                "PATH",
                "HOME",
                "LANG",
                "USER",
                "CARGO_HOME",
                "LD_LIBRARY_PATH",
                "TZ",
                "CARGO_NET_OFFLINE",
            ]
        },
        leaf_env={"RUSTC_BOOTSTRAP": "1"},
        strip_debug="/usr/bin/strip",
        common_files=[mainname],
        stage1_driver=dict(stage, profile=platform, strip_debug=True),
    )
    labels = ["wt-" + str(i) for i in range(16)]
    if int(a) == 0:
        work.mkdir(mode=0o700)
        cache.mkdir(mode=0o700)
        logs.mkdir(parents=True)
        for f in [
            "scorpio_action.bzl",
            "rustc_batch.py",
            "build_action.py",
            "crate_session.py",
            "stage1_driver.py",
            "crate_chunks.py",
        ]:
            rel = "script/" + f
            original = sp.check_output(["git", "show", "cf028f52:" + rel], cwd=repo)
            path = repo / rel
            assert path.read_bytes() == original or f == "scorpio_action.bzl"
            (cell / f).write_bytes(original if arm == "old" else path.read_bytes())
        (cell / "observe.py").write_text(
            "import os\nimport sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path(__file__).resolve().parent))\nfrom rustc_batch import main\nd=Path(__file__).resolve().parent/'logs'\nwith (d/str(os.getpid())).open(\"w\") as out:\n    os.dup2(out.fileno(),1)\n    main()\n"
        )
        (cell / ".buckconfig").write_text(
            "[cells]\n  root = .\n[scorpio]\n  cache = "
            + str(cache)
            + "\n  scope = "
            + scope
            + "\n  platform = "
            + platform
            + "\n  policy = adaptive\n"
        )
        (cell / ".buckroot").touch()
        if arm == "new":
            rule = (
                'load("//:scorpio_action.bzl","scorpio_rustc_group")\nscorpio_rustc_group(name="wt",members='
                + repr({str(i): "common.json" for i in range(16)})
                + ',runner="observe.py",stage1_driver=True,modules=["rustc_batch.py","build_action.py","crate_session.py","crate_chunks.py"])\n'
            )
        else:
            rule = 'load("//:scorpio_action.bzl","scorpio_rustc_session")\n'
            for n in labels:
                rule += (
                    'scorpio_rustc_session(name="'
                    + n
                    + '",plan="'
                    + n
                    + '.json",runner="observe.py",stage1_driver=True,modules=["rustc_batch.py","build_action.py","crate_session.py","crate_chunks.py"])\n'
                )
        (cell / "BUCK").write_text(rule)

    samples = []

    def sample():
        while True:
            samples.append(mem(cg)[1])
            time.sleep(0.1)

    threading.Thread(target=sample, daemon=True).start()
    for i in range(int(a), int(b) + 1):
        samples.clear()
        # Maintain exactly one chronological stream. Never reset between edits.
        rev = history[i]
        if i:
            assert git(src, "rev-parse", rev + "^1") == history[i - 1]
        t = git(src, "rev-parse", rev + "^{tree}")
        changed = git(src, "diff", "--name-only", history[i - 1], rev).splitlines() if i else []
        crates = sorted({p.split("/")[1] for p in changed if p.startswith("compiler/")})
        # This projection is specific to the pinned stage1 compiler graph with
        # external LLVM, prebuilt sysroot and fixed bootstrap environment.
        projection = git(
            src, "ls-tree", rev, "--", "compiler", "Cargo.lock", "Cargo.toml", "src/version"
        )

        def checkout(j):
            p = wts[j]
            if i:
                assert git(p, "rev-parse", "HEAD") == history[i - 1]
            git(p, "checkout", "-q", "--detach", rev)
            assert git(p, "rev-parse", "HEAD") == rev and git(p, "write-tree") == t
            git(p, "diff-files", "--quiet", "--ignore-submodules=all")
            return (p / leaf).read_bytes()

        os.sync()
        disk = stats()
        start = mono()
        leaves = across(checkout)
        assert len(set(leaves)) == 1
        # Force publication of the base .so without changing tracked bytes.
        if i == 0:
            (src / "compiler/rustc_driver/src/lib.rs").touch()
        edited = mono()
        public = {mainname: projection}
        (src / mainname).write_text(projection)
        plan = dict(
            version=1,
            recipe=recipe,
            local_replay=True,
            runtime_lib=runtime_lib,
            edits=[dict(common=public, leaf=leaves[0].decode(), check=check)],
        )
        for name in labels if arm == "old" else ["common"]:
            save(cell / (name + ".json"), plan)
        cmd = [
            root / "buck2",
            "--isolation-dir",
            "chain",
            "build",
            "--no-buckd",
            "--show-full-output",
            "-j",
            "16",
            *["//:" + n for n in labels],
        ]
        before = {f: f.stat().st_mtime_ns for f in logs.iterdir()}
        go = mono()
        with (work / (str(i) + ".err")).open("w") as f:
            stdout = sp.check_output(cmd, cwd=cell, text=True, stderr=f)
        built = mono()
        (work / (str(i) + ".out")).write_text(stdout)
        outputs = {
            line.split()[0].split(":")[-1]: P(line.split()[1])
            for line in stdout.splitlines()
            if len(line.split()) == 2 and "//:wt-" in line
        }
        assert set(labels) == set(outputs), stdout[-500:]
        archives = len({p.stat().st_ino for p in outputs.values()})
        assert all(p.resolve().is_relative_to(cell / "buck-out") for p in outputs.values())

        def extract(j):
            with zipfile.ZipFile(outputs[labels[j]]) as z:
                (rec,) = json.loads(z.read("manifest.json"))
                data = z.read("bin/0")
            assert sha(data) == rec["leaf"]["sha256"]
            dep = rec["dependency"]
            (dll,) = cache.glob("*/crates/" + dep["key"] + "/ready/" + dep["name"])
            p = work / ("rustc-" + str(i) + "-" + str(j))
            with p.open("xb") as dest:
                dest.write(data)
            p.chmod(0o700)
            e = dict(recipe["env"], LD_LIBRARY_PATH=str(dll.parent) + ":" + runtime_lib)
            return rec, p, e

        # A sibling fork can inherit another thread's write descriptor before
        # exec closes it. Close all 16 writers before starting any children.
        ready = across(extract)

        def verify(j):
            rec, p, e = ready[j]
            v = sp.check_output([p, "--version"], cwd=wts[j], env=e)
            assert v.startswith(b"rustc 1.98.0-dev"), v
            return rec

        receipts = across(verify)
        copies = [work / ("rustc-" + str(i) + "-" + str(j)) for j in range(16)]
        assert len({p.stat().st_ino for p in copies}) == 16 and all(
            p.stat().st_nlink == 1 and not p.is_symlink() for p in copies
        )
        checked = mono()
        os.sync()
        end = mono()
        io = [x - y for x, y in zip(stats(), disk)]
        items = [f for f in logs.iterdir() if before.get(f) != f.stat().st_mtime_ns]
        fresh = []
        dirty = []
        for f in items:
            for line in f.read_bytes().splitlines():
                if not line.startswith(b"{"):
                    continue
                e = json.loads(line)
                if e.get("reason") == "compiler-artifact":
                    (fresh if e["fresh"] else dirty).append(e["target"]["name"])
        for field in ("dependency", "leaf"):
            assert len({r[field]["sha256"] for r in receipts}) == 1
        rec = receipts[0]
        assert lib.exists()
        assert len(items) in (0, 16 if arm == "old" else 1)
        result = dict(
            arm=arm,
            archives=archives,
            i=i,
            commit=rev,
            tree=t,
            crates=crates,
            files=len(changed),
            projection=sha(projection.encode()),
            wall=checked - start,
            checkout=edited - start,
            build=built - go,
            verify=checked - built,
            synced=end - start,
            mem=mem(cg),
            anon=max(samples, default=0),
            io=io,
            sessions=len(items),
            dirty=sorted(dirty),
            fresh=len(fresh),
            leaf=rec["leaf"]["sha256"],
            driver=rec["dependency"]["sha256"],
            dependency_counts=Counter(r["dependency"]["status"] for r in receipts),
            leaf_counts=Counter(r["leaf"]["status"] for r in receipts),
        )
        save(work / (str(i) + ".json"), result)
        print(
            label,
            i,
            rev[:8],
            *(round(result[k], 3) for k in ["wall", "checkout", "build"]),
            len(items),
            len(dirty),
            [round(x / 2**20) for x in io],
            round(result["mem"][0] / 2**20),
            flush=True,
        )


if __name__ == "__main__":
    main()
