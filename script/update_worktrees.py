#!/usr/bin/env python3
"""Advance a group of trusted Linux build views. See script/README.md."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_cache import BaseCache
from build_policy import private_dir
import upper_storage
from build_view import _MOUNT, copy_seed, digest, seal
from worktree_layers import Conflict, apply_patch, capture, project, rebase


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def child(index, request):
    status = dict(x.split(":", 1) for x in Path("/proc/self/status").read_text().splitlines())
    if os.geteuid() == 0 or int(status["CapEff"], 16) or int(status["NoNewPrivs"]) != 1:
        raise RuntimeError("expected unprivileged worker")
    data = read(Path(request))
    if index != "producer":
        apply_patch(Path.cwd(), data["patch"])
        os.environ["SCORPIO_VIEW_INDEX"] = index
    os.environ["PWD"] = os.getcwd()
    subprocess.run(data["command"], check=True)


def launch(work, active, lower, base, env, index, cmd, patch, metacopy, *, consumer_root=None):
    if not cmd:
        return patch
    part = (consumer_root or work) / index
    for name in ("out", "out-work", "cargo", "src", "src-work"):
        (part / name).mkdir(exist_ok=True, parents=True)
    req = part / "job.json"
    req.write_text(json.dumps(dict(command=cmd, patch=patch)))
    meta = metacopy and index != "producer"
    argv = [
        "/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
        "--propagation", "private", "/bin/sh", "-c", _MOUNT, "update-view",
        work, part, "shared" if base else "independent", lower["lower"], active,
        base or "-", part / "merged" if meta else "-",
        sys.executable, "-I", "-B", Path(__file__).resolve(), "--child", index, req,
    ]
    if meta:
        import build_metacopy
        result = build_metacopy.run(part, base, argv, env)
    else:
        result = subprocess.run(argv, env=env, stdout=sys.stderr)
    result.check_returncode()
    if index != "producer":
        return capture(part / "src", lower)


def disk(*paths):
    return int(subprocess.check_output(["du", "-sxc", "-B1", *paths]).splitlines()[-1].split()[0])


def prepare(args, work, old, new, metrics, consumer_root):
    """Reuse one sealed seed. A rolling producer copy is a disposable accelerator."""
    env = dict(os.environ, CARGO_NET_OFFLINE="true")
    for key in ("CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_BUILD_DIR",
                "SCORPIO_VIEW_INDEX", "SCORPIO_VIEW_BATCH"):
        env.pop(key, None)
    config = read(args.build) if args.build else None
    if config is None:
        if old and old.get("build"):
            raise ValueError("cannot drop build configuration")
        if args.metacopy or args.low_io_seed:
            raise ValueError("metacopy and low-io-seed require a build base")
        env.update(CARGO_HOME=str(work / "view/cargo"), CARGO_TARGET_DIR=str(work / "view/out"))
        return work, None, env, None
    spec = argparse.Namespace(**config["seed"])
    spec.base_cache = Path(spec.base_cache).resolve(strict=True)
    private_dir(spec.base_cache)
    spec.tool = [Path(p) for p in spec.tool]
    if (not spec.cache_scope or not spec.tool or not config["producer"]
            or any(x in ("", ".", "..") for x in spec.artifact.split("/"))
            or any(c in str(spec.base_cache) for c in ",:\\\n")):
        raise ValueError("invalid seed specification")
    tools = [*spec.tool, *(Path(x) for x in config["tools"])]
    hashes = [digest(p) for p in tools]
    recipe = fingerprint([config, hashes, sorted(env.items()), list(os.uname()), os.getuid(), os.getgid()])
    verify = functools.partial(seal, artifact=spec.artifact, jobs=args.verify_jobs)
    previous = old.get("build") if old else None
    if old and (not previous or previous["recipe"] != recipe):
        raise ValueError("tool, environment or build recipe changed; start a new series")
    if previous:
        key = previous["key"]
    else:
        if spec.tree != args.tree:
            raise ValueError("initialize at the seed tree")
        seed = BaseCache(spec, new["files"], hashes[:len(spec.tool)], env, new["lower"], digest)
        if not seed.available():
            raise ValueError("no exact seed for this projection")
        key = seed.key
    slot = spec.base_cache / key
    active = slot / "active"
    origin = slot / "generation/base"
    for folder in (slot, active, slot / "generation"):
        private_dir(folder)
    env.update(CARGO_HOME=str(active / "view/cargo"), CARGO_TARGET_DIR=str(active / "view/out"))
    cached = args.state / "rolling"
    checking = time.monotonic()
    changed = False
    fused = False
    if previous:
        # A failed build may have consumed the disposable copy. The seed
        # needs a producer even when the projected inputs didn't change.
        recover = previous["rolling"] and not cached.exists()
        base = cached if previous["rolling"] and not recover else origin
        changed = old["files"] != new["files"] or recover
        seed_seal = previous["seed_seal"]
        expected = seed_seal if recover else previous["seal"]
        fused = args.low_io_seed and changed and base == origin
        if not fused:
            signature = verify(base)
            if signature != expected:
                raise ValueError("seed changed" if recover else "untrusted build output")
    else:
        base = origin
        signature = seed.acquire(None, functools.partial(seal, jobs=args.verify_jobs))
        seed_seal = signature
    # Never leave a reusable writable copy visible during a consumer run.
    # If the controller is killed with mounts alive, the next invocation
    # recovers from the immutable seed, never from that orphaned copy.
    if base == cached and not changed:
        base = cached.rename(work / "in-use")
    metrics["producer"] = changed
    metrics["seed_copy_bytes"] = 0
    if changed:
        dest = work / "producer/out"
        dest.parent.mkdir()
        if base == origin:
            # Never hard-link a writable compiler output to the source base.
            if fused:
                metrics["seed_stream_bytes"] = copy_seed(origin, dest, spec.artifact, expected)
            else:
                subprocess.run(["cp", "-a", "--reflink=auto", "--", origin, dest], check=True)
            metrics["seed_copy_bytes"] = disk(dest)
            metrics["seed_prepare_s"] = time.monotonic() - checking
            metrics["seed_copy_fused"] = fused
        else:
            cached.rename(dest)
        start = time.monotonic()
        launch(work, active, new, dest, env, "producer", config["producer"], {}, False)
        metrics["producer_s"] = time.monotonic() - start
        signature = verify(dest)
        base = dest

    def finish():
        if hashes != [digest(p) for p in tools] or verify(base) != signature:
            raise ValueError("tool or shared output changed during build")
        metrics["base_bytes"] = disk(base)
        metrics["private_bytes"] = disk(*(consumer_root / str(i) / "out" for i in range(args.workspaces)))
        if base != origin:
            base.rename(cached)
        return dict(recipe=recipe, key=key, rolling=base != origin, seal=signature, seed_seal=seed_seal)

    metrics["layer_binding"] = fingerprint([args.scope, key, recipe, signature])
    return active, base, env, finish


def advance(args, work, pending, consumer_root):
    pointer = args.state / "current"
    old = None
    if pointer.exists():
        current = read(pointer)
        if args.expected and args.expected != current["generation"]:
            raise ValueError("stale generation")
        directory = args.state / str(uuid.UUID(current["generation"]))
        private_dir(directory)
        old = read(directory / "state.json")
        if (fingerprint(old) != current["checksum"] or old["scope"] != args.scope
                or len(old["upper"]) != args.workspaces):
            raise ValueError("corrupt state, scope or worktree count changed")
        old["lower"] = directory / "lower"
    elif args.expected:
        raise ValueError("missing expected generation")
    start = time.monotonic()
    from worktree_delta import resolve_project

    binding, delta = resolve_project(args, work, old)
    new, metrics = project(args, old, pending / "lower", delta=delta)
    if binding:
        new["mst2"] = binding
    if delta:
        metrics["transition"] = dict(previous=delta.previous, revision=delta.revision,
                                     changed=delta.paths, proof=delta.proof)
    metrics["project_s"] = time.monotonic() - start
    t = time.monotonic()
    patches = []
    failures = {}
    merged = 0
    for i in range(args.workspaces):
        try:
            patch, count = rebase(old, new, old["upper"][i] if old else {})
            patches.append(patch)
            merged += count
        except Conflict as error:
            failures[i] = error.paths
    if failures:
        return dict(status="conflict", conflicts=failures, generation=current["generation"])
    metrics.update(rebase_s=time.monotonic() - t, merged=merged)
    for name in ("view/src", "view/out", "view/cargo", "inputs", "base"):
        (work / name).mkdir(parents=True)
    t = time.monotonic()
    active, base, env, finish = prepare(args, work, old, new, metrics, consumer_root)
    metrics["prepare_s"] = time.monotonic() - t
    t = time.monotonic()
    if base and not args.command:
        raise ValueError("a trusted consumer command is required")

    def consume(i):
        return launch(work, active, new, base, env, str(i), args.command, patches[i], args.metacopy,
                      consumer_root=consumer_root)

    from private_layers import lease
    if args.tmpfs_upper:
        metrics["tmpfs"] = upper_storage.check_space(args, consumer_root)
    with lease(args, consumer_root, base, metrics.pop("layer_binding", None)) as layers:
        with ThreadPoolExecutor(max_workers=args.workspaces) as pool:
            upper = list(pool.map(consume, range(args.workspaces)))
        metrics["consumers_s"] = time.monotonic() - t
        t = time.monotonic()
        build = finish() if finish else None
        metrics["verify_s"] = time.monotonic() - t
    metrics["layers"] = layers
    new.pop("lower")
    new.update(upper=upper, scope=args.scope, build=build)
    generation = str(uuid.uuid4())
    (pending / "state.json").write_text(json.dumps(new))
    record = work / "next"
    record.write_text(json.dumps(dict(generation=generation, checksum=fingerprint(new))))
    pending.rename(args.state / generation)
    os.replace(record, pointer)
    return dict(status="updated", generation=generation, tree=args.tree, workspaces=len(upper),
                private_paths=sum(map(len, upper)), elapsed_s=time.monotonic() - start, **metrics)


def main():
    from private_layers import options, validate
    p = argparse.ArgumentParser(description=__doc__)
    options(p)
    for name in ("state", "paths", "repo"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--source", type=Path, help="required except for a subsequent MST/2 delta")
    p.add_argument("--mst2-client", type=Path, help="trusted scorpio executable")
    p.add_argument("--mst2-config", type=Path, help="configuration for both online resolutions")
    p.add_argument("--mst2-view", help="target namespace view ID")
    p.add_argument("--mst2-snapshot", help="target snapshot ID")
    p.add_argument("--mst2-commit", help="full Git commit for the selected tree")
    p.add_argument("--tree", required=True)
    p.add_argument("--scope", required=True, help="authorized project and policy identity")
    p.add_argument("--expected", help="require the preceding generation UUID")
    p.add_argument("--workspaces", type=int, default=1, choices=range(1, 65))
    p.add_argument("--read-jobs", type=int, default=8)
    p.add_argument("--max-bytes", type=int, default=128 << 20)
    p.add_argument("--verify-jobs", type=int, choices=range(1, 9), default=2)
    p.add_argument("--build", type=Path, help="trusted producer and seed recipe")
    p.add_argument("--low-io-seed", action="store_true",
                   help="verify and stream the initial private copy together on non-reflink storage")
    p.add_argument("--metacopy", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    private_dir(args.state)
    args.state = args.state.resolve(strict=True)
    if (os.geteuid() == 0 or not args.scope or not 1 <= args.read_jobs <= 16
            or (args.build and not args.command)
            or (not args.source and not args.mst2_client)
            or (args.source and args.state.is_relative_to(args.source.resolve(strict=True)))
            or any(c in str(args.state) for c in ",:\\\n")):
        p.error("use a private safe directory outside source as an ordinary user")
    private_base = None
    if args.build and (args.private_layers or args.tmpfs_upper):
        private_base = read(args.build)["seed"]["base_cache"]
    # A delta never scans a source mount. Check upper/cache separation
    # against the Git oracle when no checkout is present.
    source = args.source
    args.source = source or args.repo
    validate(args, args.state, private_base)
    args.source = source
    fd = os.open(args.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=args.state, prefix=".work-") as work:
            with tempfile.TemporaryDirectory(dir=args.state, prefix=".pending-") as pending:
                with upper_storage.consumers(args, Path(work)) as consumer_root:
                    result = advance(args, Path(work), Path(pending), consumer_root)
    finally:
        os.close(fd)
    print(json.dumps(result))
    return 3 if result["status"] == "conflict" else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(*sys.argv[2:])
    else:
        sys.exit(main())
