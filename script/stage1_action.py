#!/usr/bin/env python3
"""Local-only Buck2 actions. Inputs must be frozen for the duration of a build."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_action as action
from crate_session import RustcSession, StrippedLibrary, CrateStore


def driver(plan, key, lib, receipt, *public):
    """Publish one driver using the validated Cargo or Buck2 producer."""
    recipe = dict(plan["recipe"])
    store = CrateStore(Path(plan["cache"]), plan["scope"], plan["platform"])
    session = RustcSession(store, Path(recipe.pop("src")), Path(recipe.pop("out")), **recipe)
    if (
        plan["root"] != key
        or not session.driver
        or not session.driver.strip_debug
        or session.library.name != lib.name
        or lib.exists()
        or receipt.exists()
    ):
        raise ValueError("invalid stage1 producer")
    session.driver.verify()
    if public:
        from stage1_public import compile_public

        command, *archives = public
        job = json.loads(command.read_bytes())
        if (
            not plan.get("buck_public")
            or job["profile"] != plan["buck_public"]
            or job["env"]["PWD"] != str(session.src)
            or not session.library.parents[4].is_mount()
        ):
            raise ValueError("expected an isolated Buck2 link")
        if "cache_root" in job:
            release = session.library.parents[4]
            # Only the generation recreated by link_scratch belongs to tmpfs.
            # Other directories in release may still be bound from the seed.
            if session.library.stat().st_dev != release.stat().st_dev or not any(
                row.split()[4] == str(release) and " - tmpfs " in row
                for row in Path("/proc/self/mountinfo").read_text().splitlines()
            ):
                raise ValueError("cached links require a private tmpfs generation")
        event = compile_public(
            job,
            archives,
            session.library,
            Path(__file__).resolve().parent,
            driver=True,
            source=key,
        )
        print(json.dumps(event), flush=True)
    elif plan.get("buck_public"):
        raise ValueError("missing public artifacts")
    else:
        # Cargo may report a fresh output after a Buck daemon restart. Require
        # the requested library to be among this invocation's reported artifacts.
        with tempfile.TemporaryFile() as log:
            subprocess.run(
                session.producer,
                cwd=session.src,
                env=session.producer_env,
                stdout=log,
                check=True,
            )
            log.seek(0)
            reported = False
            for line in log:
                event = json.loads(line)
                if event.get("reason") == "compiler-artifact":
                    if event["target"]["name"] == "rustc_driver":
                        reported |= any(
                            Path(f).samefile(session.library) for f in event["filenames"]
                        )
                    sys.stdout.buffer.write(line)
        if not reported:
            raise ValueError("Cargo did not report the requested driver")
    if session.check_tools() != session.pins:
        raise ValueError("driver tools changed")
    if session.leaf.read_bytes() != session.clean:
        raise ValueError("driver checkout changed during compilation")
    session.driver.verify()
    sha = StrippedLibrary(session.library, session.strip_debug, session.env).write(lib)
    lib.chmod(0o444)
    receipt.write_bytes(
        action.encode(
            dict(
                key=key,
                name=lib.name,
                sha256=sha,
                size=lib.stat().st_size,
                context=action.key(store.context),
            )
        )
    )


def file_identity(lib):
    info = action.regular(lib)
    return [
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        info.st_mtime_ns,
        info.st_size,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
    ]


def checked_library(lib, expected, root):
    """Share a digest only with readers waiting for that very verification.

    Buck2 can legitimately materialize hardlinks with owner-write permission.
    No durable trust in metadata: each nonoverlapping request hashes again.
    Only the private local cache and a frozen build tree are supported.
    """
    import fcntl
    import time

    token = file_identity(lib)
    arrived = time.monotonic_ns()
    stamp = action.private(root / "verified", True) / action.key(["live-check-v2", expected])
    with os.fdopen(os.open(stamp, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            item = json.loads(fd.read(1024))
        except (ValueError, UnicodeError):
            item = None
        if (
            isinstance(item, list)
            and len(item) == 2
            and item[0] == token
            and type(item[1]) is int
            and arrived < item[1] <= time.monotonic_ns()
        ):
            if file_identity(lib) != token:
                raise ValueError("changed while waiting on driver")
            return token, "joined"
        if action.digest(lib) != expected or file_identity(lib) != token:
            raise ValueError("driver bytes changed")
        encoded = action.encode([token, time.monotonic_ns()])
        fd.seek(0)
        fd.write(encoded)
        fd.truncate()
        fd.flush()
    return token, "hashed"


def private_key(store, member, deps, argv, env, src, pins, data):
    if not member or not isinstance(member, str):
        raise ValueError("missing private workspace identity")
    return action.key(
        [
            "scorpio-main-v1",
            store.context,
            member,
            deps,
            argv,
            env,
            str(src),
            pins,
            hashlib.sha256(data).hexdigest(),
        ]
    )


def leaf(plan, key, lib, receipt, cache, scope, platform, output):
    """Never write to a shared library or a peer's incremental directory."""
    store = CrateStore(cache, scope, platform)
    dep = json.loads(receipt.read_bytes())
    if (
        dep["key"] != key
        or dep["context"] != action.key(store.context)
        or dep["name"] != lib.name
        or dep["size"] != lib.stat().st_size
        or not dep["sha256"]
    ):
        raise ValueError("Buck2 driver input mismatch")
    artifact = lib.resolve(strict=True)
    verified, check_mode = checked_library(artifact, dep["sha256"], store.root)
    src = Path(plan["src"]).resolve(strict=True)
    leaf = src / "compiler/rustc/src/main.rs"
    data = plan["source"].encode()
    if leaf.read_bytes() != data:
        raise ValueError("workspace source changed")
    argv = list(plan["argv"])
    out = argv.index("--out-dir") + 1
    (extern,) = [
        i
        for i, s in enumerate(argv)
        if i and argv[i - 1] == "--extern" and s.startswith("rustc_driver=")
    ]
    if Path(argv[extern].split("=", 1)[1]).name != lib.name or argv.count("--out-dir") != 1:
        raise ValueError("unexpected driver or output")
    tools = [Path(argv[0]), Path(plan["strip"])]
    if not all(p.is_absolute() for p in tools) or Path(plan["binary"]).name != plan["binary"]:
        raise ValueError("invalid tool or binary")
    env = plan["env"]

    def fingerprints():
        return [action.digest(p.resolve(strict=True)) for p in tools]

    pins = fingerprints()
    request = private_key(store, plan["member"], dep, argv, env, src, pins, data)
    objects = action.private(store.root / "objects", True)
    slot = action.private(action.private(store.root / "actions", True) / request, True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        tmp = Path(tmp).resolve()
        dest = tmp / "program"

        def build():
            args = list(argv)
            args[out] = str(tmp)
            args[extern] = "rustc_driver=" + str(lib.absolute())
            subprocess.run(args, cwd=src, env=env, check=True)
            program = tmp / plan["binary"]
            action.inspect_output(program)
            subprocess.run([tools[1], "--strip-debug", program], env=env, check=True)
            if pins != fingerprints() or leaf.read_bytes() != data:
                raise ValueError("private inputs changed")
            return program, *action.inspect_output(program)

        status, sha, wait = action.acquire(slot, objects, dest, build)
        if pins != fingerprints() or leaf.read_bytes() != data:
            raise ValueError("stale private cache hit")
        check = plan["check"]
        testenv = dict(
            env, LD_LIBRARY_PATH=str(lib.absolute().parent) + ":" + plan["runtime_lib"]
        )
        result = subprocess.run(
            [dest, *check["args"]], cwd=src, env=testenv, capture_output=True, check=True
        )
        if (
            result.stdout != check["stdout_prefix"].encode()
            or result.stderr != check["stderr"].encode()
            or action.digest(dest) != sha
            or lib.resolve(strict=True) != artifact
            or file_identity(artifact) != verified
        ):
            raise ValueError("wrong workspace executable")
        record = dict(
            dependency=dep,
            driver_check=check_mode,
            leaf=dict(key=request, sha256=sha, status=status, wait_s=wait),
        )
        with zipfile.ZipFile(output, "x") as z:
            z.write(dest, "bin/0")
            z.writestr("manifest.json", json.dumps([record]))


def main():
    mode, plan_path, key, *rest = sys.argv[1:]
    plan = json.loads(Path(plan_path).read_bytes())
    if mode == "driver":
        driver(plan, key, *map(Path, rest))
    elif mode == "leaf":
        lib, receipt, cache, scope, platform, output = rest
        leaf(plan, key, Path(lib), Path(receipt), Path(cache), scope, platform, Path(output))
    else:
        raise ValueError("invalid action mode")


if __name__ == "__main__":
    main()
