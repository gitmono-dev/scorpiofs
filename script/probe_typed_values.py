#!/usr/bin/env python3
"""Differential compiler tests for runtime values. Run in the same stage1 lab."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile

from report_compiler_reuse import require, same
from rustc_layout import bind, companion
from rustc_typed import diagnose, eligible, sketch
from stage1_hook import ENTRY, sources


def samples():
    # Boundary values, rotations beyond the word width, and variable prefix lengths.
    mask = (1 << 32) - 1
    edges = [0, 1, 2, 31, 32, 255, 65535, 65536, (1 << 31) - 1, 1 << 31, mask - 1, mask]
    for width in (4, 96):
        for i, x in enumerate(edges):
            scale = edges[(i + 5) % len(edges)]
            rotation = edges[(i + 2) % len(edges)]
            prefix = (f"s{i:02}=" + "a" * 96)[:width]
            body = f"""let mut acc={x}u32;
acc=acc.wrapping_mul({scale}).rotate_left({rotation});
println!("{prefix}{{}}",acc);
Some(std::process::ExitCode::SUCCESS)"""
            y = (x * scale) & mask
            r = rotation % 32
            want = (y << r | y >> (32 - r)) & mask
            yield body, (prefix + str(want) + "\n").encode()


def check(cfg, env, folder):
    inputs = list(samples())
    bodies = [v[0] for v in inputs]
    families, passes = diagnose(cfg, env, bodies, folder)
    same(passes, 2, "analysis")
    same(len(families), len(bodies), "typed input acceptance")
    same(len({f.signature for f in families.values()}), 2, "prefix length must bind")
    invalids = [
        "const SEED:u32=7; let x=SEED; Some(std::process::ExitCode::SUCCESS)",
        'let x=include_str!("f"); None',
        'let x=env!("MISSING"); None',
        "let x=&1u32; None",
        'let x=3u32; println!("{:x}",x); None',
        "let (a,b)=(1u32,2u32); None",
        "let x=4u32; if let Some(y)=Some(x) {return None;} None",
    ]
    for text in invalids:
        require(not eligible(text), "unexpected syntax admission")
    same(diagnose(cfg, env, invalids, folder), ({}, 0), "no authority from unsupported bodies")
    fault = bodies[0].replace("0u32", "4294967296u32", 1)
    require(sketch(fault) == sketch(bodies[0]), "the lossy hints must collide")
    same(
        diagnose(cfg, env, [bodies[0], fault], folder),
        ({}, 1),
        "a failed batch may not publish",
    )
    # This body has an integer but rustc reports usize, not u32.
    usize = 'let value=std::env::args_os().nth(1)?; if value!=std::ffi::OsStr::new("t"){return None;} None'
    same(diagnose(cfg, env, [usize], folder), ({}, 2), "indexing type confusion")
    cache = {}

    def compile_one(text, data=None):
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            here = Path(tmp)
            src = here / "values.rs"
            src.write_text(text + "\nfn main() { let _ = scorpio_private().unwrap(); }\n")
            argv = [
                cfg["rustc"],
                "--crate-name",
                "values",
                "--edition=2024",
                "--target",
                cfg["target"],
                "--sysroot",
                cfg["sysroot"],
                "-Ztls-model=initial-exec",
                "-Cdebug-assertions=off",
                "-Ccodegen-units=1",
                "-Cstrip=debuginfo",
                "-Cforce-frame-pointers=true",
                "-Clink-arg=-Wl,--build-id=none",
                src.name,
                "-o",
                "values",
            ]
            if data is not None:
                companion(here, data, env)
                argv.append("-Clink-arg=inputs.o")
            subprocess.run(argv, cwd=here, env=env, check=True)
            return (here / "values").read_bytes()

    def run(blob):
        out = folder / "run"
        out.write_bytes(blob)
        out.chmod(0o700)
        result = subprocess.run([out], cwd=folder, env=env, capture_output=True, check=True)
        same(result.stderr, b"", "unexpected diagnostics")
        return result.stdout

    for i, (body, want) in enumerate(inputs):
        family = families[i]
        zero = bytes(len(family.data))
        if family.signature not in cache:
            cache[family.signature] = compile_one(family.source, zero)
        bound = bind(cache[family.signature], family.data, expected=zero)
        direct = compile_one(family.source, family.data)
        require(direct == bound, "different link output")
        original = compile_one(sources(ENTRY, body)[2])
        same(run(original), want, "original behavior")
        same(run(bound), want, "runtime value behavior")
    return dict(
        cases=len(bodies),
        graphs=len(cache),
        ineligible=len(invalids),
        bad_hint_rejected=True,
        index_preserved=True,
        programs_run=2 * len(bodies),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    require(not args.output.exists(), "refusing to overwrite previous result")
    runtime = json.loads(Path("live.json").read_bytes())
    values = json.loads(Path("stage.json").read_bytes())["env"]
    cfg = dict(
        rustc=runtime[0],
        target=values["CFG_COMPILER_HOST_TRIPLE"],
        sysroot=runtime[runtime.index("--sysroot") + 1],
    )
    env = {
        k: values[k]
        for k in (
            "PATH",
            "LANG",
            "USER",
            "HOME",
            "TZ",
            "LD_LIBRARY_PATH",
            "CARGO_NET_OFFLINE",
            "CARGO_HOME",
        )
    }
    env["RUSTC_BOOTSTRAP"] = "1"
    with tempfile.TemporaryDirectory() as temp:
        data = check(cfg, env, Path(temp))
    with args.output.open("x") as target:
        print(json.dumps(data, sort_keys=True), file=target)
    print(data)


if __name__ == "__main__":
    main()
