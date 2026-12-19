#!/usr/bin/env python3
"""Run Buck2 on a cold shared rustc_lexer and distinct consumers in real build views."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
DEPS = ("memchr", "unicode-ident", "unicode-properties")


def prepare(root, source, vendor, rustc):
    # Use the exact vendored packages locked by this Rust checkout.
    import tomllib
    lock = tomllib.loads((source / "Cargo.lock").read_text())
    lib_inputs = {}
    flags = []
    for name in DEPS:
        versions = [p["version"] for p in lock["package"] if p["name"] == name]
        version, = versions
        package = vendor / f"{name}-{version}"
        cargo = tomllib.loads((package / "Cargo.toml").read_text())
        crate = name.replace("-", "_")
        dest = f"lib{crate}.rlib"
        cfg = {"memchr": ["std", "alloc"], "unicode-properties": ["emoji"]}.get(name, [])
        subprocess.run([rustc, "--edition", cargo["package"]["edition"],
                        "--crate-type", "rlib", "--crate-name", crate,
                        *[arg for f in cfg for arg in ("--cfg", f'feature="{f}"')],
                        package / "src/lib.rs", "-o", root / dest], check=True)
        lib_inputs[dest] = dest
        flags.extend(["--extern", f"{crate}={dest}"])
    (root / ".buckroot").touch()
    (root / ".buckconfig").write_text("[cells]\n  root = .\n")
    for file in ("build_action.py", "scorpio_action.bzl"):
        shutil.copyfile(HERE / file, root / file)
    (root / "main.rs").write_text("fn main() {}\n")
    common = ["--edition=2024", "-C", "opt-level=1", "-o", "out",
              "--remap-path-prefix={work}=/scorpio"]
    with (root / "BUCK").open("w") as f:
        print('load("//:scorpio_action.bzl", "scorpio_action")', file=f)
        for name, inputs, args in [
            ("lexer", {"lib.rs": "lib.rs", **lib_inputs},
             ["--crate-name", "rustc_lexer", "--crate-type=rlib", "lib.rs", *flags]),
            ("app", {"main.rs": "main.rs", "librustc_lexer.rlib": ":lexer", **lib_inputs},
             ["--crate-name", "private_app", "main.rs", "-L", "dependency=.",
              "--extern", "rustc_lexer=librustc_lexer.rlib"]),
        ]:
            print(f'scorpio_action(name="{name}", runner="build_action.py", '
                  f'tool={json.dumps(str(rustc))}, inputs={json.dumps(inputs)}, '
                  f'args={json.dumps(args + common)})', file=f)


def worker(folder, revision, n, binary, entry, platform, cache):
    idx = os.environ["SCORPIO_VIEW_INDEX"]
    marker = f"fork-{idx}-{revision}"
    Path("main.rs").write_text(
        'fn main() { assert!(rustc_lexer::is_ident("name")); '
        f'println!("{marker} {{}}", rustc_lexer::SCORPIO_REV); }}\n')
    out = Path(folder)
    cmd = ["/usr/bin/strace", "--seccomp-bpf", "-f", "-qq", "-e", "trace=execve",
           "-s", "256", "-o", out / f"{idx}.trace", sys.executable, "-B", entry,
           "--binary", binary, "--results", out]
    if cache != "-":
        cmd.extend(["--action-cache", cache, "--action-scope", "lexer-test",
                    "--action-platform", platform])
    (out / f"{idx}.ready").touch()
    limit = time.monotonic() + 60
    while len(list(out.glob("*.ready"))) < int(n):
        if time.monotonic() > limit:
            raise TimeoutError("workers did not rendezvous")
        time.sleep(.01)
    start = time.monotonic()
    with (out / f"{idx}.log").open("w") as stream:
        subprocess.run(cmd + ["--", "//:lexer", "//:app"], check=True,
                       timeout=120, stdout=stream, stderr=stream)
    info = json.loads((out / idx / "manifest.json").read_bytes())["targets"]
    app = out / idx / info["root//:app"]["file"]
    if cache == "-":
        app.chmod(0o700)  # old exporter copied bytes only
    result = subprocess.check_output([app], text=True).strip()
    if result != f"{marker} {revision}":
        raise ValueError("consumer did not see its private input or current lexer")
    (out / f"{idx}.json").write_text(json.dumps(dict(start=start, end=time.monotonic(),
                                                     output=result, targets=info)))


def summarize(folder, rustc, count, shared):
    data = [json.loads((folder / f"{i}.json").read_bytes()) for i in range(count)]
    calls = Counter()
    for file in folder.glob("*.trace"):
        for line in file.read_text().splitlines():
            if f'execve("{rustc}",' in line and line.endswith("= 0"):
                for name in ("private_app", "rustc_lexer"):
                    if f'"--crate-name", "{name}"' in line:
                        calls[name] += 1
    libs = [d["targets"]["root//:lexer"] for d in data]
    apps = [d["targets"]["root//:app"] for d in data]
    if (calls != {"private_app": count, "rustc_lexer": 1 if shared else count}
            or len({d["sha256"] for d in libs}) != 1
            or len({d["sha256"] for d in apps}) != count):
        raise ValueError(f"unexpected compiles or outputs: {calls}")
    if shared and (len({d["action"]["action"] for d in libs}) != 1
                   or len({d["action"]["action"] for d in apps}) != count):
        raise ValueError("unexpected action identities")
    return dict(compilers=calls, lexer=libs[0]["sha256"],
                statuses=Counter(d.get("action", {}).get("status", "bypass") for d in libs),
                seconds=max(d["end"] for d in data) - min(d["start"] for d in data))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("buck2", "rustc", "rust-source", "vendor", "results"):
        p.add_argument("--" + flag, required=True, type=Path)
    p.add_argument("--previous", type=Path, default=HERE,
                   help="old script/ directory for the control arm")
    p.add_argument("--workspaces", type=int, default=16, choices=range(2, 65))
    p.add_argument("--rounds", type=int, default=3)
    args = p.parse_args()
    if args.rounds < 1 or os.geteuid() == 0:
        p.error("expected at least one round and an ordinary user")
    results = args.results.absolute()
    results.mkdir(mode=0o700)
    cache = results / "actions"
    cache.mkdir(mode=0o700)
    binary = args.buck2.absolute()
    rustc = args.rustc.absolute()
    pin = hashlib.sha256(subprocess.check_output([rustc, "-vV"])).hexdigest()
    lexer = (args.rust_source / "compiler/rustc_lexer/src/lib.rs").read_text()
    with tempfile.TemporaryDirectory(dir=results) as temp:
        src = Path(temp) / "src"
        src.mkdir()
        prepare(src, args.rust_source, args.vendor, rustc)
        subprocess.run(["git", "init", "-q", src], check=True)
        states = {}
        for arm in ("old", "new"):
            state = Path(temp) / arm
            state.mkdir(mode=0o700)
            states[arm] = (state, None)
        for rev in range(1, args.rounds + 1):
            (src / "lib.rs").write_text(lexer + f"\npub const SCORPIO_REV: u32 = {rev};\n")
            subprocess.run(["git", "add", "-f", "."], cwd=src, check=True)
            tree = subprocess.check_output(["git", "write-tree"], cwd=src, text=True).strip()
            paths = Path(temp) / "inputs"
            paths.write_bytes(subprocess.check_output(["git", "ls-files"], cwd=src))
            pair = []
            for arm in (("old", "new") if rev % 2 else ("new", "old")):
                state, expected = states[arm]
                scripts = HERE if arm == "new" else args.previous.absolute()
                output = results / f"{arm}-{rev}"
                output.mkdir(mode=0o700)
                command = [sys.executable, "-B", scripts / "update_worktrees.py",
                           "--state", state, "--paths", paths, "--source", src, "--repo", src,
                           "--tree", tree, "--scope", "lexer-test",
                           "--workspaces", str(args.workspaces)]
                if expected:
                    command += ["--expected", expected]
                command += ["--", sys.executable, "-B", Path(__file__).resolve(), "worker",
                            output, str(rev), str(args.workspaces), binary, scripts / "buck2_view.py",
                            pin, cache if arm == "new" else "-"]
                result = json.loads(subprocess.check_output(command))
                states[arm] = (state, result["generation"])
                report = summarize(output, rustc, args.workspaces, arm == "new")
                pair.append(report["lexer"])
                (output / "summary.json").write_text(json.dumps(report))
                print(arm, rev, json.dumps(report), flush=True)
            if pair[0] != pair[1]:
                raise ValueError("different shared library bytes across control and trial")


if __name__ == "__main__":
    if sys.argv[1:2] == ["worker"]:
        worker(*sys.argv[2:])
    else:
        main()
