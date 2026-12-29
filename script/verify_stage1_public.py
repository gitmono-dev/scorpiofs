#!/usr/bin/env python3
"""Execute every final stage1 compiler after the isolated timing runs.

Use the prepared offline fixture's cargo, standard library sources and
backtrace snapshot. Build target std once using the reference stage1 compiler.
Run host build scripts using its matched bootstrap engine.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tarfile
import tempfile

from stage1_public import digest, require

PROGRAM = """fn main() {
    let total: u64 = (1..=1000).sum();
    assert_eq!(total, 500500);
    println!("{total}");
}
"""
HOST = """#!/usr/bin/python3
import os,sys
args=sys.argv[2:]
if '--target' not in args and '--crate-name' in args and '--print' not in args and any(a.endswith('.rs')for a in args):
    host=os.environ['HOST_ENGINE']
    os.execv(host,[host,*args])
os.execv(sys.argv[1],sys.argv[1:])
"""


def data(p):
    return json.loads(p.read_bytes())


def library(home, tag, scratch):
    proof = data(home / "proof" / (tag + ".proof.json"))
    record = home / "lab" / tag / "20.json"
    require(digest(record) == proof["20.json"], "round changed")
    r = data(record)
    libs = [p for p, d in proof.items() if p.endswith(".so") and d == r["driver"]]
    require(
        len(libs) == 1
        and re.fullmatch(r"librustc_driver-[a-f0-9]+\.so", libs[0])
        and re.fullmatch(r"[a-f0-9]{64}", r["driver"]),
        "unexpected final image",
    )
    folder = scratch / "images" / r["driver"]
    lib = folder / libs[0]
    if not lib.exists():
        folder.mkdir(parents=True, mode=0o700)
        with lib.open("xb") as f:
            sp.run(
                ["zstd", "-q", "-dc", "--", home / "proof" / (r["driver"] + ".so.zst")],
                stdout=f,
                check=True,
            )
            os.fchmod(f.fileno(), 0o500)
    require(digest(lib) == r["driver"], "unexpected expanded image")
    return lib, r


def prepare(home, tools, tag, stage):
    env = stage["env"]
    src = Path(env["PWD"])
    triple = env["CFG_COMPILER_HOST_TRIPLE"]
    engine = src.parent / "out/engine/bin"
    require(
        env["CARGO_NET_OFFLINE"] == "true" and engine / "rustc" == Path(env["RUSTC_REAL"]),
        "offline seed required",
    )
    lib, r = library(home, tag, tools)
    require(
        r["commit"] == data(home / "commits.json")[-1] and "fork" not in r,
        "use a clean control",
    )
    require(
        sp.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
        == r["commit"],
        "unexpected source",
    )
    sp.run(["git", "diff", "--quiet", "HEAD", "--", "library"], cwd=src, check=True)
    prefix = tools / "reference"
    ref = prefix / "bin/rustc"
    ref.parent.mkdir(parents=True)
    original = home / "lab" / tag / "rustc-20-15"
    require(digest(original) == r["leaf"][15], "bad bootstrap reference")
    shutil.copy(original, ref)
    libdir = prefix / "lib"
    libdir.mkdir()
    shutil.copy(lib, libdir / lib.name)
    source = libdir / "rustlib/src/rust/library"
    source.parent.mkdir(parents=True)
    shutil.copytree(src / "library", source, symlinks=True)
    backtrace = source / "backtrace"
    require(
        backtrace.resolve(strict=True) == backtrace and backtrace.is_dir(),
        "unexpected backtrace source",
    )
    with tarfile.open(home / "backtrace.tar") as tf:
        tf.extractall(backtrace, filter="data")
    app = tools / "app"
    (app / "src").mkdir(parents=True)
    (app / "Cargo.toml").write_text(
        '[package]\nname="scorpio_checker"\nversion="0.1.0"\nedition="2021"\n'
    )
    (app / "src/main.rs").write_text(PROGRAM)
    (app / "bad.rs").write_text('fn main() { let _n: u64 = "wrong"; }\n')
    wrap = tools / "host-engine"
    wrap.write_text(HOST)
    wrap.chmod(0o700)
    process = {
        k: env[k]
        for k in (
            "PATH",
            "CARGO_HOME",
            "HOME",
            "LANG",
            "CARGO_NET_OFFLINE",
            "RUSTC_BOOTSTRAP",
            "CARGO_TERM_COLOR",
        )
    }
    process.update(
        RUSTC=str(ref),
        LD_LIBRARY_PATH=str(libdir) + ":" + env["LD_LIBRARY_PATH"],
        CARGO_TARGET_DIR=str(tools / "target"),
        CARGO_PROFILE_DEV_DEBUG="0",
        CARGO_INCREMENTAL="0",
        RUSTC_WRAPPER=str(wrap),
        HOST_ENGINE=str(engine / "rustc"),
    )
    sp.run(
        [engine / "cargo", "build", "--offline", "-Zbuild-std", "--target", triple, "-j", "3"],
        env=process,
        cwd=app,
        check=True,
        timeout=1200,
    )
    exe = tools / "target" / triple / "debug/scorpio_checker"
    require(
        sp.check_output([exe], env=process, cwd=app).strip() == b"500500",
        "bad standard library",
    )
    standard = libdir / "rustlib" / triple / "lib"
    standard.mkdir(parents=True)
    for rlib in (exe.parent / "deps").glob("*.rlib"):
        shutil.copy(rlib, standard / rlib.name)
    require(list(standard.glob("libstd-*.rlib")), "target std missing")
    print("TARGET_STD_OK", triple, digest(exe), flush=True)


def run_all(home, tools, tag, env, jobs):
    lib, r = library(home, tag, tools)
    app = tools / "app"
    prefix = tools / "reference"
    triple = env["CFG_COMPILER_HOST_TRIPLE"]
    current = {k: env[k] for k in ("PATH", "HOME", "LANG")}
    current["LD_LIBRARY_PATH"] = str(lib.parent) + ":" + env["LD_LIBRARY_PATH"]

    def check(i):
        binary = home / "lab" / tag / ("rustc-20-" + str(i))
        require(
            binary.resolve(strict=True) == binary and digest(binary) == r["leaf"][i],
            "changed compiler",
        )
        # Verify the loader resolved this case's image, including the fork's
        # changed library. Never count a fallback to the original sysroot.
        listing = sp.check_output(
            ["/lib64/ld-linux-x86-64.so.2", "--list", binary],
            env=current,
            cwd=app,
            text=True,
            timeout=30,
        )
        require(
            any(
                line.split()[:3] == [lib.name, "=>", str(lib)] for line in listing.splitlines()
            ),
            "unexpected dynamic library",
        )

        def capture(*args):
            return sp.check_output([binary, *args], cwd=app, env=current, timeout=90)

        with tempfile.TemporaryDirectory(dir=tools) as tmp:
            output = Path(tmp) / "program"
            marker = capture("--scorpio-workspace")
            version = capture("--version")
            targets = capture("--print", "target-list")
            cfg = capture("--sysroot", prefix, "--target", triple, "--print", "cfg")
            require(
                marker
                and version.startswith(b"rustc ")
                and triple.encode() in targets.splitlines()
                and b'target_os="linux"' in cfg,
                "bad target",
            )
            bad = sp.run(
                [
                    binary,
                    "--sysroot",
                    prefix,
                    "--target",
                    triple,
                    "--error-format=json",
                    "--emit=metadata",
                    "bad.rs",
                    "-o",
                    str(output) + ".rmeta",
                ],
                cwd=app,
                env=current,
                capture_output=True,
                timeout=90,
            )
            require(
                bad.returncode == 1
                and any(
                    (json.loads(line).get("code") or {}).get("code") == "E0308"
                    for line in bad.stderr.splitlines()
                    if line.startswith(b"{")
                ),
                "no expected type error",
            )
            capture("--sysroot", prefix, "--target", triple, "src/main.rs", "-o", output)
            require(
                sp.check_output([output], env=current, cwd=app, timeout=15).strip()
                == b"500500",
                "wrong result",
            )
            return dict(
                index=i,
                leaf=r["leaf"][i],
                marker=hashlib.sha256(marker).hexdigest(),
                status=hashlib.sha256(version + targets + cfg).hexdigest(),
                program=digest(output),
            )

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        passes = list(pool.map(check, range(16)))
    require(
        len({x["marker"] for x in passes}) == 16 and len({x["status"] for x in passes}) == 1,
        "private result collision or target drift",
    )
    return dict(label=tag, driver=digest(lib), members=passes)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--include-independent", action="store_true")
    mode.add_argument("--storage", choices=["core", "all"])
    mode.add_argument("--kernel", action="store_true")
    mode.add_argument("--publish", action="store_true")
    ap.add_argument("--dest", type=Path, required=True)
    args = ap.parse_args()
    home = Path.cwd()
    require(
        os.getuid() != 0 and not args.dest.exists() and home.resolve(strict=True) == home,
        "fresh unprivileged verification required",
    )
    p = data(home / "protocol.json")
    tags = [row[0] for k in ("main", "horizontal") for part in p[k] for row in part] + [
        r[0] for r in p["checks"]
    ]
    if args.include_independent:
        tags += ["separateold1", "separatehit1"]
    if args.kernel or args.publish:
        family = "publish" if args.publish else "kernel"
        receipt = data(home / (family + "-all.json"))
        protocol = home / (family + "-plan.json")
        require(
            receipt["seal"] == digest(home / (family + ".sha256"))
            and receipt["plan"] == digest(protocol),
            "changed comparison plan",
        )
        tags = [r["case"][0] for group in data(protocol)["groups"] for r in group]
        require(tags and tags == receipt["results"], "missing comparison cases")
    if args.storage:
        receipt = data(home / f"pressure-{args.storage}.json")
        storage = home / "storage-plan.json"
        require(
            receipt["seal"] == digest(home / "pressure.sha256")
            and receipt["plan"] == digest(storage),
            "changed storage plan",
        )
        groups = data(storage)["groups"]
        tags = [
            r["case"][0]
            for group in groups[: 4 if args.storage == "core" else len(groups)]
            for r in group
        ]
        require(tags and tags == receipt["results"], "missing storage cases")
    require(
        len(tags) == len(set(tags)) and all(re.fullmatch("[a-z]+[0-9]+", t) for t in tags),
        "unsafe label",
    )
    stage = data(home / "stage.json")
    result = []
    with tempfile.TemporaryDirectory(dir=home) as temp:
        tools = Path(temp)
        prepare(home, tools, "prior1", stage)
        for tag in tags:
            row = run_all(home, tools, tag, stage["env"], args.jobs)
            if result:
                require(
                    row["members"][0]["status"] == result[0]["members"][0]["status"],
                    "different configuration",
                )
            result.append(row)
            print("PROGRAMS_OK", tag, len(result) * 16, flush=True)
    with args.dest.open("x") as f:
        json.dump(result, f, sort_keys=True)


if __name__ == "__main__":
    main()
