"""One local, sealed stage1 rustc invocation behind a Buck2 action.

The compiler receives real metadata from the producing Buck actions. The
dylib receives the real archives instead. Never compare source API sketches
or edit rustc's crate hashes. This runner is for a disposable, exclusive
bootstrap view, not for accepting command descriptions from a remote client.
"""

import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import time
import tempfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from rustc_frontier import records, side


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def ordinary(path):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_size > 0, "unavailable artifact")
    return st.st_size


def bind(plan, bindings, dest):
    """Rebind all and only the promoted directories in the original command."""
    original = Path(plan["original"])
    suffix = ".rlib" if plan["name"] == "rustc_driver" else ".rmeta"
    require(dest.name == original.name, "compiler filename drift")
    argv = plan["argv"]
    require(
        Path(argv[argv.index("--out-dir") + 1]) == original.parent,
        "unexpected output directory",
    )
    return rebind(plan["argv"], plan["dependencies"], bindings, suffix, dest.parent)


def rebind(command, dependencies, bindings, suffix, folder_out):
    """Apply the same mapping to the compiler and the final Rust launcher."""
    active = {}
    known = {Path(p).stem: Path(p) for p in dependencies}
    require(len(known) == len(dependencies), "duplicate crate identity")
    for artifact in bindings:
        prior = known.get(artifact.stem)
        require(
            prior is not None
            and prior.parent not in active
            and artifact.suffix == suffix
            and prior.with_suffix(suffix).name == artifact.name,
            "unexpected compiler input",
        )
        active[prior.parent] = artifact
    require(len(set(active.values())) == len(bindings), "duplicate binding")
    argv = list(command)
    slot = argv.index("--out-dir") + 1
    original = Path(argv[slot])
    argv[slot] = str(folder_out)
    seen = set()
    for i in range(1, len(argv)):
        arg = argv[i]
        if argv[i - 1] == "-L" and arg.startswith("dependency="):
            folder = Path(arg.removeprefix("dependency="))
            if folder in active:
                argv[i] = "dependency=" + str(active[folder].parent)
                seen.add(folder)
            elif folder == original:
                argv[i] = "dependency=" + str(folder_out)
        if argv[i - 1] == "--extern" and "=" in arg:
            flag, path = arg.split("=", 1)
            old = Path(path)
            if old.parent in active:
                target = active[old.parent]
                require(old.name == target.name, "wrong --extern artifact or type")
                argv[i] = flag + "=" + str(target)
    require(seen == set(active), "unresolved search path")
    return argv


def check_evidence(plan, dest, bindings, buck_out, *, staged=None):
    """Reject any hidden fallback to a seed rlib, including transitive imports."""
    files, used = records(
        side(dest), Path(plan["env"]["PWD"]), plan["env"], buck_out=buck_out, staged=staged
    )
    for f in files:
        require(
            any(f.startswith(pkg + "/") for pkg in plan["packages"]),
            "unbound cross-package source; re-capture required",
        )
    current = {p.stem: p for p in bindings}
    # The driver resolves its explicit --extern as an archive. For
    # transitive crates it can read BOTH the .rmeta and .rlib. Match the
    # exact set of suffixes captured for each crate, never just the stem.
    expected = set()
    for raw in plan["external"]:
        prior = Path(raw)
        if prior.stem in current:
            require(
                str(prior.with_suffix(".rlib")) in plan["dependencies"],
                "ambiguous binary provenance",
            )
            prior = current[prior.stem].with_suffix(prior.suffix)
        expected.add(prior)
    require(
        set(bindings) <= expected and used == expected,
        "rustc input drift: missing "
        + str(sorted(expected - used)[:3])
        + ", unexpected "
        + str(sorted(used - expected)[:3]),
    )


def compile_public(job, paths, target, cell, *, driver=False, source=None):
    require(
        job["name"] == "rustc_driver" if driver else job["name"] != "rustc_driver",
        "unexpected command kind",
    )
    root = cell / "buck-out"
    bindings = [Path(p).absolute() for p in paths]
    for p in bindings:
        require(p.is_relative_to(root) and p.resolve(strict=True) == p, "nonlocal input")
        ordinary(p)
    dest = target.absolute()
    if driver:
        require(dest == Path(job["original"]), "unexpected driver output")
    else:
        require(
            dest.is_relative_to(root)
            and dest.parent.resolve(strict=True) == dest.parent
            and dest.suffix == ".rlib",
            "nonlocal destination",
        )
        for p in (dest, side(dest), dest.with_suffix(".rmeta")):
            require(not p.exists() and not p.is_symlink(), "Buck2 output not private")
    args = bind(job, bindings, dest)
    env = job["env"]
    require(
        env["RUSTC_REAL"] == args[0]
        and args[1:3] == ["--crate-name", job["name"]]
        and env["CARGO_NET_OFFLINE"] == "true"
        and env["RUSTC_STAGE"] == "0"
        and "CARGO_MAKEFLAGS" not in env,
        "unverified bootstrap command",
    )
    start = time.monotonic_ns()

    def compile_once():
        # The only mutable state outside Buck2 belongs to this exclusive rustc
        # incremental session, and (for the driver) a disposable link mount.
        done = subprocess.run(
            args, cwd=env["PWD"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if done.returncode:
            sys.stderr.buffer.write(done.stderr[-12000:])
            done.check_returncode()
        for line in done.stderr.splitlines():
            if not line.startswith(b"{") or b'"$message_type":"diagnostic"' in line:
                sys.stderr.buffer.write(line + b"\n")
        check_evidence(job, dest, bindings, root)

    metrics = dict(cache="disabled")
    if "cache_root" in job:
        from stage1_object import Store, LinkStore

        slot = LinkStore if driver else Store
        with slot(job, source, bindings, root) as store:
            metrics = store.load(dest)
            if metrics is None:
                compile_once()
                ready = time.monotonic_ns()
                metrics = store.save(dest)
                metrics["pack_ns"] = time.monotonic_ns() - ready
    else:
        compile_once()
    size = ordinary(dest)
    record = dict(
        event="buck_public",
        name=job["name"],
        inputs=len(paths),
        elapsed_ns=time.monotonic_ns() - start,
        size=size,
        **metrics,
    )
    if not driver:
        meta = dest.with_suffix(".rmeta")
        record.update(meta_bytes=ordinary(meta), metadata=digest(meta))
    return record


def main(argv):
    profile, source, command, lib, meta, dep, *inputs = argv
    cell = Path(__file__).resolve().parent
    job = json.loads(Path(command).read_bytes())
    require(job["profile"] == profile and len(source) == 64, "bad crate configuration")
    target = Path(lib)
    require(
        target.with_suffix(".rmeta") == Path(meta) and side(target) == Path(dep),
        "inconsistent declared outputs",
    )
    record = compile_public(job, inputs, target, cell, source=source)
    # Only instrumentation. No build looks up an artifact by anything in logs.
    with tempfile.NamedTemporaryFile(
        mode="w", dir=cell / "logs", prefix="pub-", delete=False
    ) as f:
        print(json.dumps(dict(record, source=source), sort_keys=True), file=f)


if __name__ == "__main__":
    main(sys.argv[1:])
