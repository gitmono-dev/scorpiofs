#!/usr/bin/env python3
"""A real two-crate Buck2 cutoff probe using the sealed host stage1 profile.

A changes its bundled C object without changing Rust metadata. B imports A.
The final program must link again while B remains fresh. A Rust constant edit
and an edit of B are negative controls. Run from the prepared VM lab.
"""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from rustc_frontier import records, side
from stage1_public import digest, require

LINK_RUNNER = """
import json
from pathlib import Path
import subprocess,sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from stage1_public import bind, digest
role, _, _, binary, receipt, job, *inputs = sys.argv[1:]
assert role == 'driver'
job = json.loads(Path(job).read_bytes())
target = Path(binary).absolute()
paths = [Path(f).absolute() for f in inputs]
args = bind(job, paths, target)
subprocess.run(args, cwd=job['env']['PWD'], env=job['env'], check=True)
Path(receipt).write_text(digest(target))
"""


def setup(cell, source, stage):
    cell.mkdir()
    script = Path(__file__).resolve().parent
    for name in [
        "scorpio_stage1.bzl",
        "stage1_public.py",
        "stage1_units.py",
        "rustc_frontier.py",
        "stage1_object.py",
        "build_action.py",
        "crate_session.py",
        "crate_chunks.py",
        "stage1_driver.py",
        "stage1_action.py",
    ]:
        shutil.copyfile(script / name, cell / name)
    (cell / ".buckroot").touch()
    (cell / ".buckconfig").write_text("[cells]\n root = .\n[project]\n ignore = logs\n")
    (cell / "driver.json").write_text("{}")
    (cell / "link_probe.py").write_text(LINK_RUNNER)
    for folder in ["logs", "commands"]:
        (cell / folder).mkdir()
    for c in ["alpha", "beta"]:
        (source / "compiler" / c).mkdir(parents=True)
    env = dict(
        PWD=str(source),
        RUSTC_REAL=stage["RUSTC_REAL"],
        LD_LIBRARY_PATH=stage["LD_LIBRARY_PATH"],
        LANG="C.UTF-8",
        PATH="/usr/bin:/bin",
        CARGO_NET_OFFLINE="true",
        RUSTC_STAGE="0",
        RUSTC_BOOTSTRAP="1",
    )
    return env, [env["RUSTC_REAL"], "--sysroot", stage["RUSTC_SYSROOT"]]


def inputs(source, value, factor, delta):
    folder = source / "compiler/alpha"
    (folder / "lib.rs").write_text(
        '#[link(name="fixture",kind="static")]\n'
        'unsafe extern "C" { fn native_value() -> u32; }\n'
        "pub fn value() -> u32 { unsafe { native_value() } }\n"
        f"pub const FACTOR:u32={factor};\n"
    )
    (folder / "native.c").write_text(f"unsigned native_value(void) {{ return {value}; }}\n")
    subprocess.run(["/usr/bin/cc", "-c", "native.c", "-o", "native.o"], cwd=folder, check=True)
    subprocess.run(["/usr/bin/ar", "rcsD", "libfixture.a", "native.o"], cwd=folder, check=True)
    (source / "compiler/beta/lib.rs").write_text(
        f"pub fn calculate()->u32 {{alpha::value()*alpha::FACTOR+{delta}}}\n"
    )
    (source / "main.rs").write_text('fn main(){ println!("{}", beta::calculate()); }\n')
    return [
        hashlib.sha256(
            (folder / "lib.rs").read_bytes() + (folder / "libfixture.a").read_bytes()
        ).hexdigest(),
        digest(source / "compiler/beta/lib.rs"),
    ]


def recipe(cell, src, out, env, command, profile):
    libs = []
    for i, c in enumerate(["alpha", "beta"]):
        folder = out / c
        folder.mkdir(parents=True)
        target = folder / f"lib{c}-{i:016x}.rlib"
        entry = f"compiler/{c}/lib.rs"
        args = [
            command[0],
            "--crate-name",
            c,
            "--edition=2024",
            entry,
            *command[1:],
            "--crate-type",
            "lib",
            "--emit=dep-info,metadata,link",
            "-Z",
            "binary-dep-depinfo",
            "-C",
            f"extra-filename=-{i:016x}",
            "--out-dir",
            str(folder),
        ]
        if not libs:
            args += ["-L", "native=" + str(src / "compiler/alpha")]
        else:
            args += [
                "-L",
                "dependency=" + str(libs[0].parent),
                "--extern",
                "alpha=" + str(libs[0].with_suffix(".rmeta")),
            ]
        subprocess.run(args, cwd=src, env=env, check=True)
        _, ext = records(side(target), src, env)
        job = dict(
            name=c,
            dependencies=list(map(str, libs)),
            original=str(target),
            argv=args,
            env=env,
            packages=["compiler/" + c],
            profile=profile,
            external=sorted(map(str, ext)),
        )
        (cell / "commands" / (c + ".json")).write_text(json.dumps(job))
        libs.append(target)
    args = [
        *command,
        "main.rs",
        "--edition=2024",
        "--out-dir",
        str(out),
        "--extern",
        "beta=" + str(libs[1]),
    ]
    for lib in libs:
        args.extend(["-L", "dependency=" + str(lib.parent)])
    job = dict(
        name="rustc_driver",
        dependencies=list(map(str, libs)),
        original=str(out / "main"),
        argv=args,
        env=env,
    )
    (cell / "commands/rustc_driver.json").write_text(json.dumps(job))


def probe(buck, stage, home, src, out):
    cell = home / "cell"
    env, command = setup(cell, src, stage)
    profile = digest(Path(command[0]))
    built = []
    args = [buck, "--isolation-dir", "scorpio-proof"]
    cases = [
        (7, 2, 1, ["alpha", "beta"]),
        (7, 2, 1, []),
        (11, 2, 1, ["alpha"]),
        (11, 9, 1, ["alpha", "beta"]),
        (11, 9, 2, ["beta"]),
        (11, 9, 2, []),
    ]
    try:
        for i, (v, f, d, expected) in enumerate(cases):
            ka, kb = inputs(src, v, f, d)
            if not i:
                recipe(cell, src, out, env, command, profile)
            declarations = [
                ("alpha", "alpha-0000000000000000", ka, []),
                ("beta", "beta-0000000000000001", kb, ["alpha"]),
            ]
            (cell / "BUCK").write_text(
                'load("//:scorpio_stage1.bzl", "scorpio_stage1_graph")\n'
                'scorpio_stage1_graph(name="g", units=[(0, "probe", [])], library="main", '
                'members={}, runner="link_probe.py", public='
                + repr((profile, declarations))
                + ")\n"
            )
            logs = cell / "logs"
            before = set(logs.iterdir())
            response = subprocess.check_output(
                [
                    *args,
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
            )
            result = {
                k.split(":")[-1]: Path(v) for k, v in (x.split() for x in response.splitlines())
            }
            program = result["g__driver"]
            actual = int(subprocess.check_output([program], text=True))
            require(actual == v * f + d, "stale linked binary")
            run = sorted(
                json.loads(p.read_bytes())["name"] for p in set(logs.iterdir()) - before
            )
            alpha, beta = [result["g__public_" + c] for c in ("alpha", "beta")]
            row = dict(
                step=i,
                value=actual,
                executed=run,
                binary=digest(program),
                meta=digest(alpha.with_suffix(".rmeta")),
                archive=digest(alpha),
                beta=digest(beta),
            )
            print(row, flush=True)
            require(run == expected, "unexpected or missing Buck2 action")
            built.append(row)
    finally:
        subprocess.run([*args, "kill"], cwd=cell, timeout=30, check=False)
    a, b, c, d, e, f = built
    require(a["binary"] == b["binary"] and e["binary"] == f["binary"], "no-op mismatch")
    require(
        b["meta"] == c["meta"]
        and b["archive"] != c["archive"]
        and b["beta"] == c["beta"]
        and b["binary"] != c["binary"],
        "cutoff failed",
    )
    require(c["meta"] != d["meta"] and c["beta"] != d["beta"], "Rust invalidation failed")
    return built


def main(dest):
    env = json.loads(Path("stage.json").read_bytes())["env"]
    buck = Path("buck2").resolve(strict=True)
    view = Path(env["PWD"]).parent
    with (
        tempfile.TemporaryDirectory(dir=Path.cwd()) as home,
        tempfile.TemporaryDirectory(dir=view) as src,
        tempfile.TemporaryDirectory(dir=view / "out") as out,
    ):
        result = probe(buck, env, Path(home), Path(src), Path(out))
    with Path(dest).open("x") as f:
        json.dump(result, f, sort_keys=True)


if __name__ == "__main__":
    main(sys.argv[1])
