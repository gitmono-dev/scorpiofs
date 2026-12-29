#!/usr/bin/env python3
"""A Cargo include! crossing package directories, measured with real rustc dep-info.

Run only in an isolated local folder with a pinned Rust compiler. No network or
third-party crates. This negative control is not part of stage1 timing.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from report_compiler_reuse import require, same
from rustc_frontier import Frontier
from stage1_units import resolve


def make_source(src):
    deps = {
        "alpha": [],
        "beta": [],
        "gamma": ["alpha"],
        "delta": [],
        "rustc_driver": ["beta", "gamma", "delta"],
    }
    expressions = {
        "alpha": 'include!("../../beta/value.inc")',
        "beta": "100",
        "gamma": "10*alpha::read()",
        "delta": "1000",
        "rustc_driver": "beta::read()+gamma::read()+delta::read()",
    }
    src.mkdir()
    (src / "Cargo.toml").write_text('[workspace]\nmembers=["compiler/*"]\nresolver="2"\n')
    for name, dependencies in deps.items():
        p = src / "compiler" / name
        (p / "src").mkdir(parents=True)
        manifest = (
            f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2021"\n[dependencies]\n'
        )
        for dep in dependencies:
            manifest += f'{dep}={{path="../{dep}"}}\n'
        if name == "rustc_driver":
            manifest += '[lib]\ncrate-type=["rlib","staticlib"]\n'
        (p / "Cargo.toml").write_text(manifest)
        (p / "src/lib.rs").write_text(f"pub fn read()->i32{{ {expressions[name]} }}\n")
    (src / "compiler/beta/value.inc").write_text("7\n")
    (src / "compiler/beta/unused.md").write_text("original\n")
    (src / "app.rs").write_text('fn main(){println!("{}", rustc_driver::read())}\n')
    return deps


def control(root, rustc, sysroot, cargo, env):
    src = root / "src"
    out = root / "out"
    out.mkdir()
    graph = make_source(src)
    target = out / "target"
    binaries = target / "debug/deps"
    home = root / "cargo"
    home.mkdir()
    toolchain = out / "engine"
    toolchain.symlink_to(sysroot, target_is_directory=True)
    env.update(
        CARGO_HOME=str(home),
        CARGO_NET_OFFLINE="true",
        CARGO_TARGET_DIR=str(target),
        RUSTC=str(rustc),
        RUSTC_BOOTSTRAP="1",
        CARGO_ENCODED_RUSTFLAGS="--sysroot\x1f" + str(toolchain),
    )

    def run(args):
        return subprocess.check_output(args, env=env, cwd=src, text=True).strip()

    args = [
        cargo,
        "build",
        "--offline",
        "-Zbinary-dep-depinfo",
        "--lib",
        "-p",
        "rustc_driver",
        "--quiet",
    ]
    units = json.loads(run([*args, "-Zunstable-options", "--unit-graph"]))
    order = resolve(units, src)
    same(len(order), 5, "unit graph")

    def build():
        dirty, fresh = set(), set()
        for line in run([*args, "--message-format=json-render-diagnostics"]).splitlines():
            row = json.loads(line)
            if row["reason"] == "compiler-artifact":
                (fresh if row["fresh"] else dirty).add(row["target"]["name"])
        same(dirty | fresh, set(graph), "complete Cargo response")
        return dirty, fresh

    def result():
        run(
            [
                rustc,
                "--sysroot",
                toolchain,
                "--edition=2021",
                "--extern",
                f"rustc_driver={lib}",
                "-L",
                f"dependency={binaries}",
                "app.rs",
                "-o",
                out / "app",
            ]
        )
        return int(run([out / "app"]))

    same(build()[0], set(graph), "initial build")
    (lib,) = binaries.glob("librustc_driver-*.rlib")
    same(result(), 1170, "initial behavior")
    frontier = Frontier(src, lib, units, order, target / "debug/incremental", env)
    active = set(graph) - {"rustc_driver"}
    same(set(frontier.data), active, "bound active libraries")
    changes = [
        ("beta/value.inc", "17\n", {"alpha", "gamma"}, 1270),
        ("beta/unused.md", "an unused change\n", set(), 1270),
        ("alpha/src/lib.rs", "pub fn read()->i32{4}\n", {"alpha", "gamma"}, 1140),
        ("beta/value.inc", "405\n", set(), 1140),
        (
            "alpha/src/lib.rs",
            'pub fn read()->i32{include!("../../beta/value.inc")}\n',
            {"alpha", "gamma"},
            5150,
        ),
        ("beta/value.inc", "22\n", {"alpha", "gamma"}, 1320),
    ]
    rows = []
    for i, (path, value, want, expected) in enumerate(changes, 1):
        relative = "compiler/" + path
        frontier.begin([relative])
        declared = {path.split("/")[0]}
        while True:
            additional = {
                name for name in active - declared if declared.intersection(graph[name])
            }
            if not additional:
                break
            declared |= additional
        (src / relative).write_text(value)
        dirty, fresh = build()
        data = frontier.finish(dirty, fresh, True)
        actual = dirty & active
        same(actual, want, "compiled crates")
        same(data["unexpected"], [], "predicted freshness missed an invalidation")
        same(set(data["confirmed"]), (active - set(data["projected"])) & fresh, "checked reuse")
        same(set(data["direct"]), {"alpha"} if want else set(), "dynamic source mapping")
        same(set(data["projected"]), declared | want, "invalidation set")
        got = result()
        same(got, expected, "fresh runtime value")
        rows.append(
            dict(
                step=i,
                path=relative,
                directory_only=sorted(declared),
                compiler_direct=data["direct"],
                projected=data["projected"],
                confirmed=data["confirmed"],
                actual=sorted(actual),
                value=got,
            )
        )
    return dict(compiler=run([rustc, "--version"]), cargo=run([cargo, "--version"]), rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--stage1", type=Path, help="completed arm with a final stage1 compiler"
    )
    parser.add_argument("--sysroot", type=Path)
    opts = parser.parse_args()
    require(not opts.output.exists() and not opts.output.is_symlink(), "new output required")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "USER") if k in os.environ}
    if opts.stage1:
        profile = json.loads(Path("stage.json").read_bytes())["env"]
        arm = opts.stage1.resolve(strict=True)
        require(
            (arm / "passed").is_file() and opts.sysroot, "checked stage1 and sysroot required"
        )
        env.update(
            PATH=profile["PATH"],
            LD_LIBRARY_PATH=str(arm / "driver") + ":" + profile["LD_LIBRARY_PATH"],
        )
        rustc = arm / "rustc-20-0"
        sysroot = opts.sysroot.resolve(strict=True)
        cargo = Path(profile["PWD"]).parent / "out/engine/bin/cargo"
    else:
        cargo = Path(shutil.which("cargo"))
        rustc = Path(shutil.which("rustc"))
        sysroot = Path(
            subprocess.check_output([rustc, "--print", "sysroot"], text=True).strip()
        ).resolve(strict=True)
        if (sysroot / "bin/cargo").is_file():
            cargo, rustc = sysroot / "bin/cargo", sysroot / "bin/rustc"
    with tempfile.TemporaryDirectory() as root:
        data = control(Path(root).resolve(), rustc, sysroot, cargo, env)
    with opts.output.open("x", encoding="utf8") as f:
        json.dump(data, f, sort_keys=True, indent=2)
    print(data["compiler"], len(data["rows"]), "checked changes")


if __name__ == "__main__":
    main()
