#!/usr/bin/env python3
"""An independent 16×20 negative control for a previously populated public cache.

Derive every input and its run-time oracle from the stock novel workload.
Neither the seeding batch nor the default test already contains any of these
extra rotations or labels. Only the unshared Rust hook sees this modification.
"""

from pathlib import Path
import sys


def disjoint(original, member, revision):
    body, expected = original(member, revision, "novel")
    label, old = expected.strip().split()
    suffix = f'println!("{label} {{}}",acc);'
    if body.count(suffix) != 1:
        raise ValueError("unknown private workload")
    shift = 1 + (17 * member + 13 * revision) % 31
    constant = (0x9E3779B9 * (16 * revision + member + 1)) & 0xFFFFFFFF
    n = int(old)
    result = (((n << shift) | (n >> (32 - shift))) ^ constant) & 0xFFFFFFFF
    label = f"separate-{member:02d}-r{revision:02d}"
    change = f'acc=acc.rotate_left({shift})^{constant}u32;\nprintln!("{label} {{}}",acc);'
    return body.replace(suffix, change), f"{label} {result}\n"


def main():
    if not __debug__:
        raise SystemExit("verification requires assertions")
    _, folder, *args = sys.argv
    scripts = Path(folder).resolve(strict=True)
    sys.path.insert(0, str(scripts))
    import bench_stage1_private
    import bench_stage1_waves
    import stage1_hook

    for m in (stage1_hook, bench_stage1_private, bench_stage1_waves):
        if Path(m.__file__).resolve().parent != scripts:
            raise ValueError("wrong version")
    stage1_hook.workload = lambda j, i: disjoint(bench_stage1_waves.generate, j, i)
    sys.argv = [bench_stage1_private.__file__, *args]
    bench_stage1_private.main()


if __name__ == "__main__":
    main()
