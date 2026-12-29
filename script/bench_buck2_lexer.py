#!/usr/bin/env python3
"""Offline real rustc_lexer DAG with a cold process restart and a private edit."""

import hashlib
import json
import shutil
import subprocess as sp
from pathlib import Path as P


def write_sources(cell, path, directory):
    inputs = {}
    for f in sorted(path.rglob("*")):
        if f.is_symlink():
            raise ValueError("expected regular Rust sources")
        if f.is_file() and (f.suffix in (".rs", ".md", ".txt", ".toml") or f.name == "LICENSE"):
            logical = f.relative_to(path).as_posix()
            dest = cell / directory / logical
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dest)
            inputs[logical] = dest.relative_to(cell).as_posix()
    return inputs


def run(root, cell):
    root = root.resolve()
    cell = cell.resolve()
    cell.mkdir(mode=0o700)
    cache = cell.parent / (cell.name + "-ac")
    cache.mkdir(mode=0o700)
    env = json.loads((root / "stage.json").read_bytes())["env"]
    rustc = P(env["RUSTC_REAL"])
    src = P(env["PWD"])
    profile = hashlib.sha256(
        (root / "stage.json").read_bytes() + (root / "units.json").read_bytes()
    ).hexdigest()
    units = json.loads((root / "units.json").read_bytes())["units"]
    graph = {}
    wanted = ["memchr", "unicode_ident", "unicode_properties", "rustc_lexer"]
    for unit in units:
        target = unit["target"]
        n = target["name"]
        if n in wanted:
            spec = (P(target["src_path"]).parent.parent, unit["features"], target["edition"])
            if graph.setdefault(n, spec) != spec:
                raise ValueError("ambiguous target features")
    if set(graph) != set(wanted) or graph["rustc_lexer"][0] != src / "compiler/rustc_lexer":
        raise ValueError("wrong compiler graph")
    base = P(__file__).resolve().parent
    for f in ("build_action.py", "scorpio_rust.bzl"):
        shutil.copyfile(base / f, cell / f)
    (cell / ".buckroot").touch()
    (cell / ".buckconfig").write_text(
        f"[cells]\n  root = .\n[scorpio]\n  cache = {cache}\n  scope = lexer\n  platform = {profile}\n"
    )
    rule = 'load("//:scorpio_rust.bzl","scorpio_rust_crate")\n'
    for crate in wanted:
        folder, features, edition = graph[crate]
        inputs = write_sources(cell, folder, crate)
        deps = [":" + x for x in wanted[:-1]] if crate == "rustc_lexer" else []
        rule += f"scorpio_rust_crate(name={crate!r},crate={crate!r},srcs={inputs!r},rustc={str(rustc)!r},features={features!r},edition={edition!r},deps={deps!r})\n"

    def change(i, v):
        (cell / f"p{i}.rs").write_text(
            "use rustc_lexer::{tokenize, FrontmatterAllowed};\n"
            'fn main() { let n: u32=tokenize("let x = 1;",FrontmatterAllowed::No).map(|t| t.len).sum();'
            'assert_eq!(n,10); println!("' + f"{i}-{v}" + '"); }\n'
        )

    for j in range(16):
        change(j, 0)
        rule += f'scorpio_rust_crate(name="w{j}",crate="w{j}",entry="main.rs",srcs={{"main.rs":"p{j}.rs"}},rustc={str(rustc)!r},kind="bin",deps=[":rustc_lexer"])\n'
    (cell / "BUCK").write_text(rule)
    labels = wanted + ["w" + str(i) for i in range(16)]
    summary = []
    public = cell / "rustc_lexer/src/lib.rs"
    initial = public.read_bytes()
    for step in range(6):
        if step == 4:
            public.write_bytes(initial + b"\npub fn scorpio_lexer_revision() -> u32 { 42 }\n")
        if step == 5:
            public.write_bytes(initial)
        if step == 2:
            change(7, 1)
        if step == 3:
            change(7, 0)
        # A distinct empty Buck output root every time, same scoped action cache.
        trace = cache.parent / (cell.name + f"-{step}.trace")
        cmd = [
            "/usr/bin/strace",
            "-f",
            "-qq",
            "--seccomp-bpf",
            "-e",
            "trace=execve",
            "-s",
            "320",
            "-o",
            trace,
            root / "buck2",
            "--isolation-dir",
            f"lexer{step}",
            "build",
            "--no-buckd",
            "-j",
            "16",
            "--show-full-output",
            *["//:" + n for n in labels],
            *["//:" + n + "[receipt]" for n in labels],
        ]
        out = sp.check_output(cmd, cwd=cell, text=True)
        files = {
            line.split()[0].split(":")[-1]: P(line.split()[1])
            for line in out.splitlines()
            if "//:" in line
        }
        rows = {n: json.loads(files[n + "[receipt]"].read_bytes()) for n in labels}
        for name, r in rows.items():
            with files[name].open("rb") as f:
                assert hashlib.file_digest(f, "sha256").hexdigest() == r["sha256"]
        executed = [n for n, r in rows.items() if r["status"] == "executed"]
        for i in range(16):
            v = int(i == 7 and step == 2)
            assert sp.check_output([files["w" + str(i)]], text=True).strip() == f"{i}-{v}"
        count = sum(
            'execve("' + str(rustc) + '"' in line and "= -1" not in line
            for line in trace.read_text().splitlines()
        )
        print("lexer", step, "actual", count, "executed", executed, flush=True)
        assert count == len(executed)
        assert executed == [labels, [], ["w7"], [], labels[3:], []][step]
        if step:
            previous = summary[step - 1]["actions"]
            assert [n for n in labels if previous[n]["action"] != rows[n]["action"]] == [
                None,
                [],
                ["w7"],
                ["w7"],
                labels[3:],
                labels[3:],
            ][step]
        summary.append(dict(step=step, rustc=count, actions=rows))
    (cell.parent / (cell.name + "-summary.json")).write_text(json.dumps(summary))


if __name__ == "__main__":
    import sys

    run(P.cwd(), P(sys.argv[1]))
