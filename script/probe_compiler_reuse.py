#!/usr/bin/env python3
"""Functional checks for stage1 launchers using a real, matched sysroot."""

import argparse
import json
from pathlib import Path
import tempfile
from probe_stage1_boundary import inspect, digest
from report_compiler_reuse import ORDER, require, same


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sysroot", type=Path)
    parser.add_argument("program", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--labels", nargs="+", choices=ORDER, default=ORDER)
    opts = parser.parse_args()
    app = opts.program.resolve(strict=True)
    sysroot = opts.sysroot.resolve(strict=True)
    profile = json.loads(Path("stage.json").read_bytes())["env"]
    results = []
    require(not opts.output.exists(), "refusing to overwrite probes")
    verified = set()
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        for label in opts.labels:
            run = Path("lab", label).resolve(strict=True)
            require((run / "passed").is_file(), "trial is incomplete")
            final = json.loads((run / "20.json").read_bytes())
            (driver,) = (run / "driver").glob("*.so")
            desc = driver.stat()
            token = (desc.st_dev, desc.st_ino, desc.st_size, desc.st_ctime_ns, final["driver"])
            if token not in verified:
                same(digest(driver), final["driver"], "final driver")
                verified.add(token)
            env = {k: profile[k] for k in ("PATH", "LANG", "HOME", "USER", "TZ")}
            env.update(
                LD_LIBRARY_PATH=str(driver.parent) + ":" + profile["LD_LIBRARY_PATH"],
                LD_BIND_NOW="1",
            )
            for j in range(16):
                compiler = run / f"rustc-20-{j}"
                same(digest(compiler), final["leaf"][j], "program identity")
                row = inspect(compiler, sysroot, env, app, work)
                if results:
                    same(row, results[0]["observed"], f"compiler response {label}/{j}")
                results.append(
                    dict(
                        run=label,
                        member=j,
                        program=final["leaf"][j],
                        driver=final["driver"],
                        observed=row,
                    )
                )
            print(label, "verified 16/16", row["compiled_sha256"], flush=True)
    with opts.output.open("x", encoding="utf8") as f:
        json.dump(results, f, indent=1, sort_keys=True)
        print(file=f)


if __name__ == "__main__":
    main()
