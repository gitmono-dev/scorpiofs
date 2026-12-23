#!/usr/bin/env python3
"""Additional private workloads. Use the same source generator on either revision.

Invocations supply the original replay script's directory. Only the generated
Rust inputs change. Neither build planner is given workload IDs or shape IDs.
"""

from pathlib import Path
import sys


def generate(member, revision, scenario="shift"):
    if not 0 <= member < 16 or not 0 <= revision <= 20:
        raise ValueError("outside the input sequence")
    if scenario not in ("shift", "novel"):
        raise ValueError("unknown scenario")
    fresh = 16 * revision + member
    # Six ordered operations encode a structure, independently of constants.
    # Every batch has sixteen different operation sequences. In shift, after
    # wave 6 a recurring set moves to a different workspace each time.
    slot = (member + 3 * revision) % 16
    repeat = scenario == "shift" and (7 <= revision <= 14 or (revision >= 15 and member < 8))
    shape = 512 + slot if repeat else fresh
    const = scenario == "shift" and revision >= 15 and member >= 12
    label = f"heldout-{member:02d}-r{revision:02d}"
    opnames = ("wrapping_add", "wrapping_mul", "rotate_left", "rotate_right")
    n = (fresh + 3) * 2357
    seed = f"const SEED:u32={n};\nlet mut acc=SEED;" if const else f"let mut acc={n}u32;"
    stmts = []
    mask = (1 << 32) - 1
    for i in range(6):
        # The multiplier is odd and small rotation amounts stay in 1..31.
        code = ((shape * 145 + 247) >> (2 * i)) & 3
        arg = (
            (1 + (fresh * 13 + i * 7) % 31)
            if code >= 2
            else 2 * (13 * (fresh + 11) + i * 37) + 1
        )
        stmts.append(f"acc=acc.{opnames[code]}({arg});")
        if code == 0:
            n = (n + arg) & mask
        elif code == 1:
            n = (n * arg) & mask
        else:
            amount = arg if code == 2 else 32 - arg
            n = (n << amount | n >> (32 - amount)) & mask
    body = f"""let flag=std::env::args_os().nth(1)?;
if flag != std::ffi::OsStr::new("--scorpio-workspace") {{
    return None;
}}
{seed}
{chr(10).join(stmts)}
println!("{label} {{}}",acc);
Some(std::process::ExitCode::SUCCESS)"""
    return body, f"{label} {n}\n"


def main():
    if not __debug__:
        raise SystemExit("verification requires assertions")
    _, folder, scenario, *args = sys.argv
    scripts = Path(folder).resolve(strict=True)
    sys.path.insert(0, str(scripts))
    import stage1_hook
    import bench_stage1_private

    for module in (stage1_hook, bench_stage1_private):
        assert Path(module.__file__).resolve().parent == scripts
    stage1_hook.workload = lambda j, i: generate(j, i, scenario)
    sys.argv = [bench_stage1_private.__file__, *args]
    bench_stage1_private.main()


if __name__ == "__main__":
    main()
