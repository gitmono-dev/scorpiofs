#!/usr/bin/env python3
"""Independent intervention on the stage1 replay, separate from the real chain.

In a disposable bare clone only, derive a private branch from the twenty
fixture trees, with a single exported probe in a public dependency. Check the
value exported by every resulting driver, independent of the private hooks.
"""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def require(ok, message):
    if not ok:
        raise ValueError(message)


INPUT = "compiler/rustc_trait_selection/src/lib.rs"
SYMBOL = "scorpio_fork_observe_v1"
INJECT = """
/// Distinguish the private build in the isolated stage1 replay.
#[doc(hidden)]
#[unsafe(no_mangle)]
pub extern "C" fn scorpio_fork_observe_v1() -> u32 { return VALUE; }
"""


def value(i):
    if not 0 <= i <= 20:
        raise ValueError("invalid wave")
    return 0 if not i else 1101 if i < 5 else 1105 if i < 16 else 1116


def git(db, *args, env=None, data=None):
    return subprocess.check_output(["git", "--git-dir", db, *args], env=env, input=data).strip()


def generate(db, history):
    require(
        db.is_absolute() and db.resolve(strict=True) == db and db.name == "rust.git",
        "expected a dedicated bare fixture",
    )
    require(git(db, "rev-parse", "--is-bare-repository") == b"true", "bare fixture required")
    require(
        len(history) == 21
        and git(db, "rev-list", "--first-parent", "--reverse", "--max-count=21", history[-1])
        .decode()
        .splitlines()
        == history,
        "unexpected baseline",
    )
    private = [history[0]]
    with tempfile.TemporaryDirectory() as temp:
        env = dict(
            PATH="/usr/bin:/bin",
            HOME=temp,
            GIT_INDEX_FILE=str(Path(temp) / "index"),
            GIT_AUTHOR_NAME="ScorpioFS local fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="ScorpioFS local fixture",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
            GIT_AUTHOR_DATE="2001-01-01T00:00:00+0000",
            GIT_COMMITTER_DATE="2001-01-01T00:00:00+0000",
        )
        for i, base in enumerate(history[1:], 1):
            content = subprocess.check_output(
                ["git", "--git-dir", db, "show", base + ":" + INPUT]
            )
            require(SYMBOL.encode() not in content, "ambiguous intervention")
            extra = INJECT.replace("VALUE", str(value(i))).encode()
            blob = git(
                db, "hash-object", "-w", "--stdin", env=env, data=content + extra
            ).decode()
            git(db, "read-tree", base, env=env)
            git(db, "update-index", "--add", "--cacheinfo", "100644", blob, INPUT, env=env)
            tree = git(db, "write-tree", env=env).decode()
            ref = git(
                db,
                "commit-tree",
                tree,
                "-p",
                private[-1],
                "-m",
                "private overlay on " + base,
                env=env,
            ).decode()
            require(
                git(db, "diff", "--name-only", base, ref) == INPUT.encode(),
                "overlay touched an unrelated path",
            )
            private.append(ref)
    return private


CHECK = """
import ctypes, os, sys
lib=ctypes.CDLL(sys.argv[1], mode=os.RTLD_NOLOAD)
fn=getattr(lib, sys.argv[2], None)
if fn is None:
    print(0)
else:
    fn.argtypes=[]
    fn.restype=ctypes.c_uint32
    print(fn())
"""


def validate(work, row):
    i = row["i"]
    (lib,) = [
        Path(line.split()[1])
        for line in (work / f"{i}.out").read_text().splitlines()
        if "//:wt__driver " in line
    ]
    require(lib.resolve(strict=True).is_relative_to(work / "cell/buck-out"), "nonlocal library")
    stage = json.loads(Path("stage.json").read_bytes())["env"]
    runtime = (
        Path(stage["PWD"]).parent / "out" / stage["CFG_COMPILER_HOST_TRIPLE"] / "stage1/lib"
    )
    require(not set(": \t\n").intersection(str(lib)), "ambiguous local probe path")
    # Load the generated library at process startup for its initial-exec TLS.
    env = dict(
        PATH="/usr/bin:/bin",
        LANG="C.UTF-8",
        LD_BIND_NOW="1",
        LD_PRELOAD=str(lib),
        LD_LIBRARY_PATH=f"{lib.parent}:{runtime}:" + stage["LD_LIBRARY_PATH"],
    )
    before = time.monotonic_ns()
    got = int(
        subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", CHECK, lib, SYMBOL], env=env, text=True
        )
    )
    require(got == value(i), "wrong or stale fork implementation")
    return dict(observed=got, probe_ns=time.monotonic_ns() - before)


def run(scripts, private, *args):
    # Only substitute the fixture and the private inputs, leaving each
    # revision's checkout validation, actions and timekeeping untouched.
    scripts = scripts.resolve(strict=True)
    sys.path.insert(0, str(scripts))
    import bench_stage1_private as bench
    import bench_stage1_waves as waves
    import stage1_hook

    for mod in [bench, waves, stage1_hook]:
        require(Path(mod.__file__).resolve().parent == scripts, "mixed script revisions")
    original = bench.read
    save = bench.save
    reference = original("commits.json")
    require(reference == original(scripts / "fixtures/stage1-chain.json"), "unexpected base")
    require(len(private) == 21 and private[0] == reference[0], "unexpected test branch")

    def read(path):
        if Path(path).name == "stage1-chain.json":
            return private
        return original(path)

    def record(path, row):
        if path.stem.isdecimal() and "driver" in row:
            row["fork"] = dict(base=reference[row["i"]], **validate(path.parent, row))
        save(path, row)

    bench.read = read
    bench.save = record
    stage1_hook.workload = lambda j, i: waves.generate(j, i, "novel")
    sys.argv = [bench.__file__, *args]
    bench.main()


def main():
    if not __debug__:
        raise SystemExit("assertions required")
    if sys.argv[1] == "create":
        _, _, repo, file = sys.argv
        history = json.loads(Path("commits.json").read_bytes())
        branch = generate(Path(repo), history)
        with Path(file).open("x") as fp:
            json.dump(branch, fp)
        print("created local overlay", hashlib.sha256(Path(file).read_bytes()).hexdigest())
    else:
        _, scripts, file, *args = sys.argv
        run(Path(scripts), json.loads(Path(file).read_bytes()), *args)


if __name__ == "__main__":
    main()
