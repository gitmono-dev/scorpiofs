#!/usr/bin/env python3
"""Local-only consumer factorization with an explicit Rust hook and Linux link gate."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile
import time
import zipfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_action as ac
from crate_session import CrateStore
from stage1_action import file_identity
from demand_elf import imports, interface, provider, need
from stage1_hook import ABI_VERSION, sources


def read(f):
    return json.loads(Path(f).read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stable_zip(path, record, data):
    with zipfile.ZipFile(path, "x") as z:
        z.writestr(zipfile.ZipInfo("manifest.json"), ac.encode([record]))
        z.writestr(zipfile.ZipInfo("bin/0"), data)


def unwrap(path):
    with zipfile.ZipFile(path) as z:
        (rec,) = json.loads(z.read("manifest.json"))
        data = z.read("bin/0")
    need(sha(data) == rec["leaf"]["sha256"], "bad private binary")
    return rec, data


def entry(plan, role, deps, output, work, execute):
    """Immutable private copy. Do not cache activation or give peers a writable result."""
    root = CrateStore(Path(plan["cache"]), plan["scope"], plan["platform"])
    key = ac.key(["boundary-v1", role, root.context, plan["member"], deps])

    def do():
        actual = execute()
        return actual, *ac.inspect_output(actual)

    if plan["mode"] == "audit":
        file, sha256, mode = do()
        ac.copy_out(file, output, sha256, mode)
        return "executed", key, sha256
    objects = ac.private(root.root / "objects", True)
    slot = ac.private(ac.private(root.root / "actions", True) / key, True)
    status, sha256, _ = ac.acquire(slot, objects, output, do)
    return status, key, sha256


def input_digest(plan):
    """Bind an internal ZIP to the requesting scope even if source bytes coincide."""
    return ac.key(
        [
            ABI_VERSION,
            *([plan["family_policy"]] if "family_policy" in plan else []),
            *[
                plan[k]
                for k in ("member", "scope", "platform", "env", "compile", "mode", "source")
            ],
        ]
    )


def private_plan(plan):
    src, _, private = sources(plan["clean"], plan["body"])
    need(src == plan["source"], "private plan differs from declared source")
    return private


def private(plan, work, output):
    code = private_plan(plan)
    return compile_code(plan, work, output, code)


def compile_code(plan, work, output, code):
    cfg = plan["compile"]
    rustc = Path(cfg["rustc"])
    args = [
        str(rustc),
        "--crate-name",
        "scorpio_leaf",
        "--edition=2024",
        "--crate-type=lib",
        "--emit=obj,dep-info",
        "private.rs",
        "-Ccodegen-units=1",
        "-Cforce-frame-pointers=true",
        "-Cdebug-assertions=off",
        "--target",
        cfg["target"],
        "-Ztls-model=initial-exec",
        "--sysroot",
        cfg["sysroot"],
    ]
    pin = ac.digest(rustc.resolve(strict=True))

    def build():
        (work / "private.rs").write_text(code)
        sp.run(args, env=plan["env"], cwd=work, check=True)
        # Reject hidden file and environment dependencies, even on an opt-in plan.
        deps = (work / "scorpio_leaf.d").read_text()
        if any(
            row
            and row
            not in ("scorpio_leaf.o: private.rs", "scorpio_leaf.d: private.rs", "private.rs:")
            for row in deps.splitlines()
        ):
            raise ValueError("undeclared private input")
        return work / "scorpio_leaf.o"

    status, key, _ = entry(
        plan, "object", [ABI_VERSION, args, code, plan["env"], pin], output, work, build
    )
    need(ac.digest(rustc.resolve(strict=True)) == pin, "private tool changed")
    return dict(status=status, key=key)


def bridge(plan, work, driver, receipt, output, *public):
    dep = read(receipt)
    need(dep["name"] == driver.name, "wrong driver name")
    # All source visible to this pass is shared. It type-checks against the real
    # rustc_driver each time and captures the exact compiler-emitted objects.
    _, bridge, _ = sources(plan["clean"], "None")
    src = Path(plan["src"])
    need(
        (src / "compiler/rustc/src/main.rs").read_text() == plan["clean"],
        "unexpected consumer base",
    )
    (work / "bridge.rs").write_text(bridge)
    args = list(plan["argv"])
    if public:
        from stage1_public import rebind

        command, *archives = public
        # The launcher checks the real driver and has its own --extern
        # arguments. Never let these resolve to the pre-fork Cargo seed.
        args = rebind(
            args, read(command)["dependencies"], [p.absolute() for p in archives], ".rlib", work
        )
    args[args.index("compiler/rustc/src/main.rs")] = str(work / "bridge.rs")
    args[args.index("--out-dir") + 1] = str(work)
    (pos,) = [i for i, x in enumerate(args) if x.startswith("incremental=")]
    args[pos] = "codegen-units=1"
    (ext,) = [i for i, x in enumerate(args) if x.startswith("rustc_driver=")]
    args[ext] = "rustc_driver=" + str(driver.absolute())
    cc = work / "capture"
    shutil.copyfile(Path(__file__).with_name("capture_rust_link.py"), cc)
    cc.chmod(0o700)
    args.extend(
        ["-C", "linker=" + str(cc), "--remap-path-prefix=" + str(work) + "=/scorpio/bridge"]
    )
    sp.run(
        args,
        cwd=src,
        env=dict(plan["env"], SCORPIO_LINK_INPUT=str(driver.absolute())),
        check=True,
    )
    captured = read(work / "captured.json")
    # Never include the implementation key in this artifact. Buck2 can then
    # cut off the link graph when the compiler observed exactly the same inputs.
    captured.update(abi=ABI_VERSION, soname=driver.name, platform=plan["platform"])
    output.write_bytes(ac.encode(captured))
    return dict(status="executed", bridge=ac.digest(output))


def link(plan, work, contract, obj, output, driver=None, *, literals=None, family=None):
    bundle = read(contract)
    need(
        bundle["abi"] == ABI_VERSION and plan["platform"] == bundle["platform"],
        "different bridge platform",
    )
    objects = []
    for i, data in enumerate(bundle["objects"]):
        p = work / f"unit{i}.o"
        p.write_bytes(base64.b64decode(data, validate=True))
        objects.append(p)
    need(len(objects) == 2, "unexpected bridge object count")
    private = work / "private.o"
    shutil.copyfile(obj, private)
    env = plan["env"]
    pieces = [*objects, private]
    if literals is not None:
        from rustc_layout import companion

        need(
            family and plan["family_policy"] in ("adaptive", "proof", "cells"),
            "missing typed family",
        )
        data = literals if driver is not None else bytes(len(literals))
        pieces.append(companion(work, data, env))
    names = imports(pieces, env)
    mode = plan["mode"]
    need((mode == "project") == (driver is None), "wrong binding mode")
    provider_key = "demand" if driver is None else ac.digest(driver.resolve(strict=True))
    tools = ["/usr/bin/cc", "/usr/bin/strip", "/usr/bin/as", "/usr/bin/ld", "/usr/bin/nm"]
    pins = [ac.digest(Path(tool).resolve(strict=True)) for tool in tools]
    identity = [bundle, names, ac.digest(private), provider_key, env, pins]

    if literals is not None:
        identity += ["isolated-literals-v1", family, len(literals), sha(data)]

    def build():
        lib = driver.absolute() if driver else interface(work, bundle["soname"], names, env)
        binary = work / "rustc"
        parts = {
            "$provider": lib,
            "$output": binary,
            "$private": private,
            **{"$obj" + str(i): p for i, p in enumerate(objects)},
        }
        cmd = [parts.get(k, k) for k in bundle["argv"]]
        if literals is not None:
            # No build ID over a template. The receipt hashes each complete result.
            cmd.insert(cmd.index(private) + 1, pieces[-1])
            cmd.append("-Wl,--build-id=none")
        sp.run([tools[0], *cmd], cwd=work, check=True, env=env)
        sp.run([tools[1], "--strip-debug", binary], env=env, check=True)
        return binary

    program = work / "linked"
    cache_plan = plan if family is None else dict(plan, member=["family", family])
    status, key, blob = entry(cache_plan, "linked", identity, program, work, build)
    need(
        pins == [ac.digest(Path(tool).resolve(strict=True)) for tool in tools],
        "link tool changed",
    )
    rec = dict(
        member=plan["member"],
        abi=ABI_VERSION,
        bridge=ac.key(bundle),
        names=names,
        request=input_digest(plan),
        source=sha(plan["source"].encode()),
        leaf=dict(key=key, sha256=blob, status=status),
    )
    image = program.read_bytes()
    if literals is not None:
        from rustc_layout import bind

        image = bind(image, literals, expected=data)
        rec["family"] = family
        rec["literal_sha"] = sha(literals)
        rec["basis"] = key
        rec["leaf"]["key"] = ac.key([key, rec["request"], sha(literals)])
        rec["leaf"]["sha256"] = sha(image)
    stable_zip(output, rec, image)
    return dict(status=status, imports=len(names), key=key)


def activate(plan, work, driver, receipt, contract, inputs):
    """Only this gate may publish. Private links can never select a runtime library."""
    dep = read(receipt)
    lib = driver.resolve(strict=True)
    context = CrateStore(Path(plan["cache"]), plan["scope"], plan["platform"]).context
    bundle = read(contract)
    before = file_identity(lib)
    need(
        dep["name"] == driver.name == bundle["soname"]
        and dep["context"] == ac.key(context)
        and dep["size"] == lib.stat().st_size
        and dep["sha256"] == ac.digest(lib)
        and dep["key"] == plan["root"]
        and bundle["platform"] == plan["platform"],
        "unverified implementation",
    )
    jobs = []
    demands = set()
    seen = set()
    for request, packed, out in inputs:
        item = read(request)
        rec, data = unwrap(packed)
        need(
            rec["member"] == item["member"]
            and rec["member"] not in seen
            and rec["bridge"] == ac.key(bundle)
            and rec["request"] == input_digest(item)
            and rec["abi"] == bundle["abi"] == ABI_VERSION
            and rec["source"] == sha(item["source"].encode())
            and item["scope"] == plan["scope"]
            and item["platform"] == plan["platform"]
            and item["clean"] == plan["clean"]
            and item.get("family_policy") == plan.get("family_policy")
            and item["mode"] == plan["mode"]
            and item["compile"] == plan["compile"]
            and item["env"] == plan["env"],
            "inconsistent private inputs",
        )
        private_plan(item)
        need(
            Path(item["workspace"], "compiler/rustc/src/main.rs").read_text() == item["source"],
            "private workspace changed",
        )
        seen.add(rec["member"])
        demands.update(rec["names"])
        rec["dependency"] = dep
        exe = work / ("check-" + str(len(jobs)))
        exe.write_bytes(data)
        exe.chmod(0o700)
        jobs.append((exe, item, rec, out, data))
    need(seen == set(plan["members"]) and seen, "missing activation member")
    with provider(lib) as p:
        p.check(driver.name, demands)
        need(list(p.requires) == plan["needed"], "changed dynamic dependency order")
    env = dict(
        plan["env"],
        LD_LIBRARY_PATH=str(lib.parent) + ":" + plan["runtime_lib"],
        LD_BIND_NOW="1",
    )

    def verify(job):
        exe, item, *_ = job
        result = sp.run(
            [exe, "--scorpio-workspace"],
            cwd=item["workspace"],
            env=env,
            capture_output=True,
            check=True,
        )
        need(
            result.stdout == item["expected"].encode() and not result.stderr,
            "activation mismatch",
        )

    with ThreadPoolExecutor(min(16, len(jobs))) as tp:
        list(tp.map(verify, jobs))
    need(
        file_identity(lib) == before and driver.resolve(strict=True) == lib,
        "implementation changed",
    )
    for _, _, rec, out, data in jobs:
        stable_zip(out, rec, data)
    return dict(status="verified", count=len(jobs), imports=len(demands), bridge=ac.key(bundle))


def main():
    role, plan_path, *rest = sys.argv[1:]
    plan = read(plan_path)
    paths = list(map(Path, rest))
    start = time.monotonic_ns()
    with tempfile.TemporaryDirectory(dir=paths[-1].parent) as tmp:
        work = Path(tmp).resolve()
        if role == "hook":
            record = private(plan, work, paths[0])
        elif role == "bridge":
            record = bridge(plan, work, paths[0], paths[1], paths[-1], *paths[2:-1])
        elif role == "link":
            record = link(plan, work, *paths)
        elif role == "activate":
            dll, receipt, contract, *tail = paths
            record = activate(
                plan, work, dll, receipt, contract, list(zip(*[iter(tail)] * 3, strict=True))
            )
        else:
            raise ValueError("unknown boundary action")
    if plan.get("instrument"):
        log = Path("logs") / ("boundary-" + str(os.getpid()))
        with log.open("x") as f:
            print(
                json.dumps(
                    dict(
                        event=role,
                        member=plan.get("member"),
                        start_ns=start,
                        end_ns=time.monotonic_ns(),
                        **record,
                    )
                ),
                file=f,
            )


if __name__ == "__main__":
    main()
