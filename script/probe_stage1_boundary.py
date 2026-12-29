#!/usr/bin/env python3
"""Compare every retained compiler against a known working matching stage1 sysroot."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess as sp
import tempfile

from report_stage1_boundary import ORDER, EVERY_ORDER, PACKED_ORDER, check


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inspect(compiler, sysroot, env, app, work):
    command = [compiler, "--sysroot", sysroot]

    def call(args, source=None, fail=False):
        r = sp.run([*command, *args], input=source, capture_output=True, cwd=work, env=env)
        if fail:
            check(
                r.returncode == 1 and b"E0308" in r.stderr and not r.stdout, "missing diagnostic"
            )
        else:
            check(r.returncode == 0 and not r.stderr, ("probe failed", r.stderr[-480:]))
        return hashlib.sha256(r.stdout + b"\0" + r.stderr).hexdigest()

    result = {
        "version": call(["-vV"]),
        "cfg": call(["--print", "cfg"]),
        "targets": call(["--print", "target-list"]),
    }
    result["reject"] = call(
        ["--emit=metadata", "--error-format=json", "-"],
        b'fn main(){ let _n: u8 = "wrong"; }\n',
        True,
    )
    binary = work / "example"
    call([app, "-o", binary])
    check(sp.check_output([binary], env=env, cwd=work) == b"500500\n", "incorrect executable")
    result["compiled_sha256"] = digest(binary)
    binary.unlink()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sysroot", type=Path)
    parser.add_argument("program", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--both", action="store_true", help="also check the 320-edit experiment")
    parser.add_argument("--packed", action="store_true", help="also check the six storage runs")
    args = parser.parse_args()
    app = args.program.resolve(strict=True)
    sysroot = args.sysroot.resolve(strict=True)
    original = json.loads(Path("stage.json").read_bytes())["env"]
    report = []
    labels = ORDER + (EVERY_ORDER if args.both else []) + (PACKED_ORDER if args.packed else [])
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        for label in ["s1"] + [x for x in labels if x != "s1"]:
            folder = Path("lab", label).resolve(strict=True)
            row = json.loads((folder / "20.json").read_bytes())
            (driver,) = (folder / "driver").glob("*.so")
            check(digest(driver) == row["driver"], "driver mismatch")
            env = {k: original[k] for k in ("PATH", "LANG", "HOME", "USER", "TZ")}
            env.update(
                LD_LIBRARY_PATH=str(driver.parent) + ":" + original["LD_LIBRARY_PATH"],
                LD_BIND_NOW="1",
            )
            for j in range(16):
                compiler = folder / f"rustc-20-{j}"
                check(digest(compiler) == row["leaf"][j], "wrong launcher")
                result = inspect(compiler, sysroot, env, app, root)
                if report:
                    check(result == report[0]["observed"], (label, j, result))
                report.append({"run": label, "member": j, "observed": result})
            args.output.write_text(json.dumps(report, indent=2) + "\n")
            print(label, "verified 16/16", result["compiled_sha256"], flush=True)


if __name__ == "__main__":
    main()
