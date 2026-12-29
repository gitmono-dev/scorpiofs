#!/usr/bin/env python3
"""Independent falsification experiment on rustc_lexer plus controlled changes.

Use an offline stage1 replay directory. The upstream checkout is never edited.
This isolates the validity of the link cut, not the cost of building rustc.
"""

import collections
import json
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile

import build_action as ac
from demand_elf import provider, need
from rustc_boundary import link, private, unwrap
from stage1_hook import workload, sources, ABI_VERSION


# Deliberately use the same dynamic names even when code is compiled into the
# caller. Rebinding an old executable to the next .so is the unsafe control.
CONSUMER = """#![feature(rustc_private)]
use std::process::ExitCode;
use rustc_lexer::{tokenize, FrontmatterAllowed};
unsafe extern "Rust" { fn scorpio_private() -> Option<ExitCode>; }
fn main() -> ExitCode {
    if let Some(code) = unsafe { scorpio_private() } { return code; }
    let n: u32 = tokenize("let x = 1;", FrontmatterAllowed::No)
        .map(|t| t.len).sum();
    let a: u32 = rustc_lexer::scorpio_ordinary(n);
    println!("{}", /*OBSERVATION*/);
    ExitCode::SUCCESS
}
"""
# Four disjoint consumer families use the same real tokenizer, with one
# dynamic call plus zero or one source of compile-time behavior. Neither
# grouping nor which families should change is consulted by the cache.
FAMILIES = {
    "ordinary": "a",
    "constant": "a.wrapping_add(rustc_lexer::SCORPIO_BIAS)",
    "inline": "rustc_lexer::scorpio_inline(a)",
    "generic": "rustc_lexer::scorpio_generic::<2>(a)",
}

# The private object has the same API as in stage1. The independently built
# shared observer above consumes the real lexer and is not a compiler driver.
HOOK_TEMPLATE = "fn main() -> std::process::ExitCode {\n    rustc_driver::main()\n}\n"

# ordinary body, unrelated export, public constant, inline body, generic body, private revision
SCENARIOS = [
    ("seed", 1, 0, 10, 2, 3, 0),
    ("implementation", 7, 0, 10, 2, 3, 0),
    ("unused_export", 7, 1, 10, 2, 3, 0),
    ("constant", 7, 1, 41, 2, 3, 0),
    ("inline", 7, 1, 41, 8, 3, 0),
    ("generic", 7, 1, 41, 8, 17, 0),
    ("restore", 1, 0, 10, 2, 3, 0),
    ("one_private", 1, 0, 10, 2, 3, 9),
    ("private_revert", 1, 0, 10, 2, 3, 0),
]


def additions(ordinary, extra, const, inline, generic, wrong=False):
    ty = "u64" if wrong else "u32"
    src = f"""
pub const SCORPIO_BIAS:u32 = {const};
#[inline(never)] pub fn scorpio_ordinary(v:u32) -> {ty} {{ v.wrapping_add({ordinary}) as {ty} }}
#[inline(always)] pub fn scorpio_inline(v:u32) -> u32 {{ v.wrapping_add({inline}) }}
pub fn scorpio_generic<const N:u32>(v:u32) -> u32 {{ v.wrapping_add({generic}).wrapping_add(N) }}
"""
    if extra:
        src += "pub fn scorpio_unused(v:u64) -> u64 { v ^ 177 }\n"
    return src


def definitions(doc):
    names = ["memchr", "unicode_ident", "unicode_properties", "rustc_lexer"]
    specs = {}
    for u in doc["units"]:
        t = u["target"]
        name = t["name"]
        if name in names:
            tup = Path(t["src_path"]).resolve(strict=True), t["edition"], sorted(u["features"])
            need(specs.setdefault(name, tup) == tup, "ambiguous upstream feature resolution")
    need(set(names) == set(specs), "incomplete lexer closure")
    return names, specs


def run(root, label):
    root = root.resolve()
    need(Path(label).name == label and label.isalnum(), "use a new label")
    dst = root / label
    dst.mkdir(mode=0o700)
    cache = dst / "ac"
    cache.mkdir(mode=0o700)
    stage = json.loads((root / "stage.json").read_bytes())
    original = stage["env"]
    units = json.loads((root / "units.json").read_bytes())
    names, specs = definitions(units)
    need(
        specs["rustc_lexer"][0].is_relative_to(Path(original["PWD"]) / "compiler/rustc_lexer"),
        "expected the actual rustc_lexer package",
    )
    rustc = original["RUSTC_REAL"]
    target = original["CFG_COMPILER_HOST_TRIPLE"]
    env = {k: original[k] for k in ("HOME", "USER", "LANG", "TZ", "PATH", "LD_LIBRARY_PATH")}
    env.update(RUSTC_BOOTSTRAP="1")
    sysroot = sp.check_output([rustc, "--print", "sysroot"], env=env, text=True).strip()
    deps = dst / "deps"
    deps.mkdir()
    common = [
        rustc,
        "--target",
        target,
        "--sysroot",
        sysroot,
        "-C",
        "symbol-mangling-version=v0",
        "-C",
        "codegen-units=1",
        "-C",
        "debug-assertions=off",
        "-C",
        "metadata=scorpio_lexer_trial",
    ]

    def build(name, source, output, flags):
        _, edition, features = specs[name]
        args = [*common, source, "--crate-name", name, "--edition", edition, "-o", output, *flags]
        for feature in features:
            args += ["--cfg", f'feature="{feature}"']
        sp.run(args, env=env, check=True, cwd=dst)

    extern = []
    for name in names[:-1]:
        output = deps / f"lib{name}.rlib"
        build(name, specs[name][0], output, ["--crate-type=rlib"])
        extern.extend(["--extern", name + "=" + str(output)])
    source = specs["rustc_lexer"][0]
    local = dst / "lexer"
    shutil.copytree(source.parent, local)
    original_text = source.read_text()
    launcher = dst / "observer.rs"
    lib = dst / "librustc_lexer.so"
    output = dst / "observer"
    platform = ac.key(
        ["lexer-test", ac.digest(Path(rustc).resolve()), stage, units, ac.digest(source)]
    )
    compiler = dict(rustc=rustc, sysroot=sysroot, target=target)
    plan = dict(
        mode="project",
        clean=HOOK_TEMPLATE,
        scope="lexer",
        cache=str(cache),
        platform=platform,
        env=env,
        compile=compiler,
    )
    runtime = dict(env, LD_LIBRARY_PATH=str(dst) + ":" + env["LD_LIBRARY_PATH"], LD_BIND_NOW="1")

    def install(params, wrong=False):
        (local / "lib.rs").write_text(original_text + additions(*params, wrong=wrong))
        build(
            "rustc_lexer",
            local / "lib.rs",
            lib,
            ["--crate-type=dylib", "-L", "dependency=" + str(deps), *extern],
        )

    # Capture the compiler's actual link line; no hand-written Rust ABI assumptions.
    def observe(family, fail=False):
        launcher.write_text(CONSUMER.replace("/*OBSERVATION*/", FAMILIES[family]))
        with tempfile.TemporaryDirectory(dir=dst) as tmp:
            tmp = Path(tmp)
            cc = tmp / "capture"
            shutil.copyfile(Path(__file__).with_name("capture_rust_link.py"), cc)
            cc.chmod(0o700)
            cmd = [
                *common,
                launcher,
                "--crate-name",
                "observer",
                "--edition=2024",
                "--extern",
                "rustc_lexer=" + str(lib),
                "-L",
                "dependency=" + str(deps),
                "-C",
                "linker=" + str(cc),
                "-o",
                tmp / "observer",
            ]
            r = sp.run(
                cmd,
                env=dict(env, SCORPIO_LINK_INPUT=str(lib)),
                cwd=dst,
                text=True,
                capture_output=True,
            )
            if fail:
                need(r.returncode != 0 and "E0308" in r.stderr, "type change was not rejected")
                need(not (tmp / "captured.json").exists(), "ill-typed observer reached linker")
                return None
            if r.returncode:
                raise RuntimeError(r.stderr[-1500:])
            record = json.loads((tmp / "captured.json").read_bytes())
            record.update(abi=ABI_VERSION, soname=lib.name, platform=platform)
            output.write_bytes(ac.encode(record))
            return ac.key(record)

    def execute(path, *args):
        return sp.check_output([path, *args], env=runtime, cwd=dst, text=True).strip()

    report = []
    previous = {}
    previous_names = {}
    previous_contract = {}
    for idx, (scenario, a, extra, b, c, d, rev) in enumerate(SCENARIOS):
        install((a, extra, b, c, d))
        row = dict(scenario=scenario, driver=ac.digest(lib), families={})
        for group, (family, term) in enumerate(zip(FAMILIES, (0, b, c, d + 2), strict=True)):
            stamp = observe(family)
            expected = str(10 + a + term)
            counter = collections.Counter()
            old = []
            stable = []
            clients = []
            for j in range(group, 16, 4):
                old.append(execute(previous[j]) if j in previous else None)
                body, marker = workload(j, rev if j == 7 else 0)
                full = sources(HOOK_TEMPLATE, body)[0]
                p = dict(plan, member=f"member{j}", body=body, source=full)
                with tempfile.TemporaryDirectory(dir=dst) as scratch:
                    scratch = Path(scratch)
                    obj = scratch / "unit.o"
                    obj_status = private(p, scratch, obj)["status"]
                    counter["private_rustc"] += int(obj_status == "executed")
                    outputs = []
                    for projected in (True, False):
                        w = scratch / str(projected)
                        w.mkdir()
                        z = w / "stage.zip"
                        job = p if projected else dict(p, mode="audit")
                        event = link(job, w, output, obj, z, None if projected else lib)
                        if projected:
                            counter["links"] += int(event["status"] == "executed")
                        rec, data = unwrap(z)
                        outputs.append(data)
                    need(outputs[0] == outputs[1], f"non-equivalent link at {scenario}:{j}")
                    with provider(lib) as elf:
                        elf.check(lib.name, rec["names"])
                    exe = dst / f"program-{idx}-{j}"
                    exe.write_bytes(data)
                    exe.chmod(0o700)
                    need(
                        execute(exe, "--scorpio-workspace") == marker.strip(),
                        "wrong private program",
                    )
                    need(execute(exe) == expected, f"incorrect consumer result {scenario}:{j}")
                    previous[j] = exe
                    stable.append(previous_names.get(j) == rec["names"])
                    previous_names[j] = rec["names"]
                    clients.append(ac.digest(exe))
            need(len(set(old)) == 1, "private clients disagree on baseline value")
            naive = old[0]
            same_names = all(stable)
            same = previous_contract.get(family) == stamp
            previous_contract[family] = stamp
            item = dict(
                bridge=stamp,
                same_contract=same,
                expected=expected,
                naive=naive,
                same_demand=same_names,
                previous_outputs=old,
                stable_names=stable,
                binaries=clients,
                private_rustc=counter["private_rustc"],
                links=counter["links"],
            )
            row["families"][family] = item
            print(
                scenario,
                family,
                stamp[:8],
                counter["private_rustc"],
                counter["links"],
                "old",
                naive,
                "now",
                expected,
                "names_same",
                same_names,
                flush=True,
            )
        report.append(row)
        (dst / "checks.json").write_text(json.dumps(report, indent=2))
    # Never run the stale executable with an incompatible function type.
    install((1, 0, 10, 2, 3), True)
    for family in FAMILIES:
        observe(family, fail=True)
    (dst / "rejected").write_text("E0308\n" * len(FAMILIES))
    print("all incompatible signatures rejected before linking", flush=True)


if __name__ == "__main__":
    run(Path.cwd(), sys.argv[1])
