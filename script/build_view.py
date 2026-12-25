#!/usr/bin/env python3
"""Run a trusted offline build once, then fork disposable Linux build views.

An optional private cache reuses verified bases across trusted batches.
The controller supplies the authorized Git input list and a fixed toolchain.
This is not a sandbox for untrusted commands. See script/README.md.
"""
import argparse
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import time


# Only this fixed adapter needs capabilities, all scoped to a new user and
# mount namespace. Never evaluate the build command as shell text.
_MOUNT = r"""
set -eu
producer=$1/producer
part=$2
mode=$3
inputs=$4
active=$5
base=$6
merged=$7
if [ "$active" != "$1" ]; then
    # A child namespace may not omit the inherited, locked overlay.
    if [ "$merged" = - ]; then
        /usr/bin/mount -in --bind "$1" "$active"
    else
        /usr/bin/mount -in --rbind "$1" "$active"
    fi
fi
cd "$active"
shift 7
bind_ro() {
    /usr/bin/mount -in --bind "$1" "$2"
    /usr/bin/mount -in -o remount,bind,ro "$2"
}
overlay() {
    /usr/bin/mount -in -t overlay overlay -o \
        "lowerdir=$PWD/$1,upperdir=$part/$2,workdir=$part/$2-work,userxattr,index=off" \
        "view/$2"
}
if [ "$inputs" != "$PWD/inputs" ]; then
    bind_ro "$inputs" "$inputs"
fi
bind_ro "$inputs" inputs
if [ "$part" = "$producer" ]; then
    bind_ro inputs view/src
    /usr/bin/mount -in --bind producer/out view/out
else
    overlay inputs src
    if [ "$mode" = shared ]; then
        if [ "$base" != "$PWD/base" ]; then
            bind_ro "$base" "$base"
        fi
        bind_ro "$base" base
        if [ "$merged" = - ]; then
            overlay base out
        else
            /usr/bin/mount -in --bind "$merged" view/out
        fi
    else
        /usr/bin/mount -in --bind "$part/out" view/out
    fi
fi
/usr/bin/mount -in --bind "$part/cargo" view/cargo
cd view/src
exec /usr/bin/setpriv --no-new-privs --bounding-set=-all --inh-caps=-all \
    --ambient-caps=-all -- "$@"
"""


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _stream_digest(source, dest, expected, sparse):
    # Write exclusively inside the controller's unpublished temporary tree.
    # Avoid expanding large sparse files when reflinks are unavailable.
    digest = hashlib.sha256()
    # Only inspect individual pages for sparse inputs. Keep both streams
    # buffered to avoid turning a large extent into thousands of small I/Os.
    block = 4096 if sparse else 1 << 20
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb", buffering=(1 << 20) if sparse else -1) as out:
        remaining = expected.st_size
        while remaining:
            data = source.read(min(block, remaining))
            if not data:
                raise ValueError("output changed during verification")
            digest.update(data)
            if sparse and data.count(0) == len(data):
                out.seek(len(data), os.SEEK_CUR)
            else:
                out.write(data)
            remaining -= len(data)
        if sparse:
            out.truncate(expected.st_size)
    return digest.hexdigest()


def _large_digest(path, expected, dest=None):
    # A delayed open must still refer to the recorded file. Verify the
    # inode and change time on the open descriptor before and after hashing.
    def check(stream):
        st = os.fstat(stream.fileno())
        if (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size) != (
                expected.st_dev, expected.st_ino, expected.st_ctime_ns, expected.st_size):
            raise ValueError("output changed during verification")

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    sparse = dest is not None and expected.st_blocks * 512 < expected.st_size
    with os.fdopen(fd, "rb", buffering=(1 << 20) if sparse else -1) as f:
        check(f)
        value = (hashlib.file_digest(f, "sha256").hexdigest() if dest is None
                 else _stream_digest(f, dest, expected, sparse))
        check(f)
        return value


def _output_attrs(path):
    attrs = os.listxattr(path, follow_symlinks=False)
    if any(x.startswith(("user.overlay.", "trusted.overlay.")) for x in attrs):
        raise ValueError("unexpected overlay metadata")
    return attrs


def copy_seed(root, dest, artifact, expected):
    """Hash and detach a seed in one serial pass. Return logical bytes read.

    Only use inside the controller's private temporary tree. It owns cleanup
    on failure and must not start the producer before this function returns.
    """
    root_st = root.lstat()
    if not stat.S_ISDIR(root_st.st_mode):
        raise ValueError("invalid seed directory")
    directories = [(root, dest, root_st, _output_attrs(root))]
    dest.mkdir(mode=0o700)
    copied = 0

    def metadata(src, dst, st, attrs):
        os.chmod(dst, stat.S_IMODE(st.st_mode))
        for key in attrs:
            value = os.getxattr(src, key, follow_symlinks=False)
            os.setxattr(dst, key, value, follow_symlinks=False)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)

    def mirror(src, name, st, attrs, first):
        nonlocal copied
        dst = dest / name
        if first is None:
            dst.mkdir(mode=0o700)
            directories.append((src, dst, st, attrs))
        elif first != name:
            os.link(dest / first, dst, follow_symlinks=False)
        else:
            value = _large_digest(src, st, dst)
            metadata(src, dst, st, attrs)
            copied += st.st_size
            return value

    if seal(root, artifact, mirror=mirror) != expected:
        raise ValueError("untrusted build output")
    # Child creation changes directory times. Restore restrictive modes last.
    for directory in reversed(directories):
        metadata(*directory)
    return copied


def seal(root, artifact, jobs=1, *, mirror=None):
    """Reject ambiguous overlay inputs, including aliases outside the batch."""
    manifest = hashlib.sha256()
    links = {}
    found = False
    pending = deque()

    def emit():
        record = pending.popleft()
        if isinstance(record[-1], Future):
            record[-1] = record[-1].result()
        manifest.update(json.dumps(record, ensure_ascii=True).encode() + b"\n")

    # Keep the serial manifest order and hash each inode exactly once.
    # Only large inputs justify a task. Limit outstanding work even for a
    # tree of very large outputs and join workers before any cleanup.
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for path in sorted(root.rglob("*")):
            st = path.lstat()
            name = str(path.relative_to(root))
            attrs = _output_attrs(path)
            if stat.S_ISREG(st.st_mode):
                inode = (st.st_dev, st.st_ino)
                if inode not in links:
                    if mirror is not None:
                        value = mirror(path, name, st, attrs, name)
                    elif jobs > 1 and st.st_size >= 1 << 20:
                        value = pool.submit(_large_digest, path, st)
                    else:
                        value = digest(path)
                    links[inode] = [name, st.st_nlink, value]
                elif mirror is not None:
                    mirror(path, name, st, attrs, links[inode][0])
                links[inode][1] -= 1
                first, _, content = links[inode]
                found |= name == artifact
            elif stat.S_ISDIR(st.st_mode):
                if mirror is not None:
                    mirror(path, name, st, attrs, None)
                first = content = None
            else:
                raise ValueError(f"unsupported output type: {name!r}")
            pending.append([name, st.st_mode, st.st_mtime_ns, first, content])
            if jobs == 1 or len(pending) >= 256:
                emit()
        while pending:
            emit()
    if not found or any(left for _, left, _ in links.values()):
        raise ValueError("missing expected file or hard link outside build output")
    return manifest.hexdigest()


def worker(index, batch_id, artifact, after, *command):
    # Re-entered only after setpriv. Keep the same cwd and target path for
    # every Cargo invocation, including those launched by the optional driver.
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if os.geteuid() == 0 or int(status["CapEff"], 16) or int(status["NoNewPrivs"]) != 1:
        raise RuntimeError("expected an unprivileged worker")
    os.environ["PWD"] = os.getcwd()
    subprocess.run(command, check=True)
    if not stat.S_ISREG((Path(os.environ["CARGO_TARGET_DIR"]) / artifact).lstat().st_mode):
        raise ValueError("build did not produce the expected artifact")
    if after and index != "producer":
        env = dict(os.environ, SCORPIO_VIEW_INDEX=index)
        if batch_id != "-":
            env["SCORPIO_VIEW_BATCH"] = batch_id
        subprocess.run(shlex.split(after), check=True, env=env)


def batch(args, root, stack):
    from build_policy import choose, cold_start, read_history, summarize, workload_key
    from stage_hot_view import stage
    from private_layers import lease
    import upper_storage

    started = time.monotonic()
    for name in ("view/src", "view/out", "view/cargo"):
        (root / name).mkdir(parents=True)
    names = [os.fsdecode(x) for x in args.paths.read_bytes().split(b"\n") if x]

    def fingerprints():
        return [digest(p) for p in args.tool]

    tools = fingerprints()
    key = None
    stats = {}
    history_status = "disabled"
    if args.history_dir is not None:
        key = workload_key(args, names, tools)
        try:
            stats = summarize(read_history(args.history_dir, key))
            history_status = "read"
        except (OSError, ValueError, RecursionError) as exc:
            # Telemetry cannot override source, tool or artifact checks.
            history_status = "unavailable"
            print(f"ignoring performance history: {exc}", file=sys.stderr)

    choice, reason = choose(args.strategy, args.workspaces, stats,
                            args.casfs_parent is not None)
    projection = root
    fallback = None
    if choice == "shared-casfs":
        # Never install or mount CASFS. Only use a caller-supplied mount.
        parent = args.casfs_parent.resolve()
        available = False
        if len(args.tree) == 40 and parent.is_dir():
            try:
                fs = subprocess.run(["findmnt", "-nro", "FSTYPE", "-T", parent],
                                    capture_output=True)
                available = fs.returncode == 0 and fs.stdout.strip() == b"casfs"
            except FileNotFoundError:
                pass
        if not available:
            if args.strategy != "auto":
                raise ValueError("shared-casfs requires an existing CASFS mount and Git SHA-1")
            fallback = "casfs_unavailable"
            choice, reason = choose("auto", args.workspaces, stats, False)
        else:
            if parent.is_relative_to(args.source.resolve(strict=True)):
                raise ValueError("CASFS staging must be outside the source")
            projection = Path(stack.enter_context(tempfile.TemporaryDirectory(
                prefix="scorpio-inputs-", dir=parent)))

    if args.tmpfs_inputs:
        # The disk parent must stay on the base-cache device. Keep the
        # isolated projection alive until all producer/consumer mounts exit.
        projection = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix="scorpio-inputs-", dir=args.tmpfs_inputs)))

    stage_start = time.monotonic()
    hot = stage(args.source, args.repo, args.tree, names, projection,
                forks=int(choice == "shared-casfs"), budget=args.max_bytes, jobs=args.read_jobs,
                seeds=args.casfs_seeds, scope=args.casfs_scope)
    inputs = Path(hot["views"][0])
    if projection != root:
        # Keep the verified tree on its own filesystem. Each namespace
        # binds the same immutable input before installing private uppers.
        (root / "inputs").mkdir()
    else:
        inputs = inputs.rename(root / "inputs")
    staged = time.monotonic()
    if choice is None:
        choice, reason = cold_start(args.workspaces, hot["files"], hot["logical_bytes"])
    mode = "independent" if choice == "independent" else "shared"
    env = dict(os.environ, CARGO_HOME=str(root / "view/cargo"),
               CARGO_TARGET_DIR=str(root / "view/out"), CARGO_NET_OFFLINE="true")
    for name in ("CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_BUILD_DIR",
                 "SCORPIO_VIEW_INDEX", "SCORPIO_VIEW_BATCH"):
        env.pop(name, None)

    active = root
    base = root / "base"
    cache = None
    if args.base_cache is not None and args.strategy != "independent":
        from build_cache import BaseCache

        cache = BaseCache(args, names, tools, env, inputs, digest)
        if mode == "independent" and cache.available():
            mode = choice = "shared"
            reason = "cached_base"
        if mode == "shared":
            active = cache.active
            base = cache.output
            (root / "base").mkdir()
            env.update(CARGO_HOME=str(active / "view/cargo"),
                       CARGO_TARGET_DIR=str(active / "view/out"))

    metacopy = args.metacopy and mode == "shared"

    consumer_root = stack.enter_context(upper_storage.consumers(args, root))

    def launch(index, batch_id="-"):
        part = (root if index == "producer" else consumer_root) / index
        for name in ("out", "out-work", "src", "src-work", "cargo"):
            (part / name).mkdir(parents=True, exist_ok=True)
        use_meta = metacopy and index != "producer"
        merged = part / "merged" if use_meta else "-"
        argv = [
            "/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
            "--propagation", "private", "/bin/sh", "-c", _MOUNT, "build-view",
            root, part, mode, inputs, active, base, merged,
            sys.executable, "-I", "-B", Path(__file__).resolve(),
            "--worker", index, batch_id, args.artifact, args.after, *args.command,
        ]
        if use_meta:
            from build_metacopy import run
            child = run(part, base, argv, env)
        else:
            child = subprocess.run(argv, env=env, stdout=sys.stderr)
        if child.returncode:
            raise RuntimeError(f"build view {index} exited with status {child.returncode}")

    seal_base = partial(seal, jobs=args.verify_jobs)

    def produce():
        launch("producer")
        output = root / "producer/out"
        fingerprint = seal_base(output, args.artifact)
        if tools != fingerprints():
            raise ValueError("tool changed during producer build")
        return output, fingerprint

    base_hash = None
    if mode == "shared":
        if cache is None:
            output, base_hash = produce()
            output.rename(base)
        else:
            base_hash = cache.acquire(produce, seal_base)
            if tools != fingerprints():
                raise ValueError("tool changed while acquiring build base")
    ready = time.monotonic()
    indices = [str(i) for i in range(args.workspaces)]
    samples = []
    # One immutable, verified snapshot per invocation. Only the consumer
    # hook sees the batch number. The producer and cache identity are stable.
    for number in range(args.batches):
        start = time.monotonic()
        batch_id = str(number) if args.batches > 1 else "-"
        binding = [cache.key if cache else None, base_hash]
        storage = {}
        if args.tmpfs_upper:
            storage["tmpfs"] = upper_storage.check_space(args, consumer_root)
        with lease(args, consumer_root, base, binding) as layers:
            with ThreadPoolExecutor(max_workers=args.workspaces) as pool:
                list(pool.map(launch, indices, [batch_id] * len(indices)))
            finished = time.monotonic()
            if tools != fingerprints():
                raise ValueError("tool changed during consumer build")
            if base_hash is not None and seal_base(base, args.artifact) != base_hash:
                raise ValueError("shared output changed")
            done = time.monotonic()
            # Sample allocated blocks before releasing private output. Never add
            # the same base twice, even when aggregating many batches.
            outputs = [consumer_root / index / "out" for index in indices]
            if base_hash is not None:
                outputs.append(base)
            usage = subprocess.check_output(["/usr/bin/du", "-sxc", "-B1", *outputs],
                                            env=dict(os.environ, LC_ALL="C"))
            size = int(usage.splitlines()[-1].split()[0])
            base_bytes = int(usage.splitlines()[-2].split()[0]) if base_hash else 0
        if number + 1 < args.batches:
            # Every mount namespace has exited. Move entire consumer trees
            # into TemporaryDirectory for its mode-000 workdir cleanup.
            with tempfile.TemporaryDirectory(dir=consumer_root) as trash:
                for index in indices:
                    (consumer_root / index).rename(Path(trash) / index)
        samples.append(dict(batch=number, layers=layers, **storage, consumers_s=finished - start,
                            verify_s=done - finished, private_bytes=size - base_bytes,
                            output_bytes=size, sample_cleanup_s=time.monotonic() - done))
    return dict(tree=args.tree, files=hot["files"], workspaces=args.workspaces,
                casfs_seed=hot.get("casfs_seed"), casfs_tree=hot["casfs_tree"],
                input_storage=("tmpfs" if args.tmpfs_inputs else
                               "casfs" if choice == "shared-casfs" else "parent"),
                metacopy=metacopy, batches=args.batches, batch_results=samples,
                verify_jobs=args.verify_jobs,
                cache_status=cache.status if cache else "disabled",
                cache_key=cache.key if cache else None,
                cache_wait_s=cache.wait_s if cache else 0.0,
                base_bytes=base_bytes, private_bytes=size - base_bytes,
                strategy=choice, requested_strategy=args.strategy, decision=reason,
                fallback=fallback, logical_bytes=hot["logical_bytes"], policy_key=key,
                history_status=history_status, observations=stats,
                stage_s=staged - stage_start, output_bytes=size,
                base_sha256=base_hash, prepare_s=ready - started,
                total_s=done - started)


def main():
    from build_policy import MODES, record

    from private_layers import options, validate
    p = argparse.ArgumentParser(description=__doc__)
    options(p)
    for name in ("source", "repo", "paths", "parent"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--tree", required=True, help="full Git tree ID for source")
    p.add_argument("--tool", type=Path, action="append", required=True,
                   help="pinned toolchain file to check before/after, repeatable")
    p.add_argument("--artifact", required=True, help="regular file under CARGO_TARGET_DIR")
    p.add_argument("--workspaces", type=int, required=True)
    p.add_argument("--verify-jobs", type=int, choices=range(1, 9), default=1,
                   help="parallel readers for large files in the immutable output base")
    p.add_argument("--batches", type=int, default=1,
                   help="successive fresh groups on one fixed authorized source (1-64)")
    p.add_argument("--read-jobs", type=int, default=8)
    p.add_argument("--max-bytes", type=int, default=128 << 20)
    p.add_argument("--after", default="", help="per-view driver, split as argv, no shell")
    strategy = p.add_mutually_exclusive_group()
    strategy.add_argument("--strategy", choices=("auto", *MODES),
                          help="select automatically or force a mode (default: shared)")
    strategy.add_argument("--independent", action="store_const", dest="strategy",
                          const="independent", help="alias for --strategy independent")
    p.set_defaults(strategy="shared")
    p.add_argument("--metacopy", action="store_true",
                   help="opt in to private sudo -n mounts for shared outputs on trusted Linux hosts")
    p.add_argument("--base-cache", type=Path, help="existing private persistent base directory")
    p.add_argument("--cache-scope", help="trusted project and external dependency identity")
    p.add_argument("--history-dir", type=Path, help="existing private directory for timings")
    inputs = p.add_mutually_exclusive_group()
    inputs.add_argument("--tmpfs-inputs", type=Path,
                        help="stage the verified input tree in an existing private tmpfs directory")
    inputs.add_argument("--casfs-parent", type=Path, help="existing private CASFS staging directory")
    p.add_argument("--casfs-seeds", type=Path, help="private CASFS directory for pinned projections")
    p.add_argument("--casfs-scope", help="trusted immutable snapshot namespace")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    parent = args.parent.resolve(strict=True)
    if (not args.command or not 1 <= args.workspaces <= 64
            or not 1 <= args.batches <= 64 or os.geteuid() == 0
            or any(c in str(parent) for c in ",:\\\n")
            or Path(args.artifact).is_absolute()
            or any(c in ("", ".", "..") for c in args.artifact.split("/"))):
        p.error("invalid command, user, count, mount path or artifact")
    if ((args.casfs_seeds is None) != (args.casfs_scope is None)
            or (args.casfs_seeds is not None and args.strategy != "shared-casfs")):
        p.error("pinned CASFS inputs need shared-casfs, --casfs-seeds and --casfs-scope")
    if args.strategy == "shared-casfs" and args.casfs_parent is None:
        p.error("shared-casfs needs --casfs-parent")
    if (args.base_cache is not None) != bool(args.cache_scope):
        p.error("provide both --base-cache and a nonempty --cache-scope")
    if args.base_cache is not None:
        from build_policy import private_dir

        private_dir(args.base_cache)
        args.base_cache = args.base_cache.resolve(strict=True)
        if (args.base_cache.is_relative_to(args.source.resolve(strict=True))
                or any(c in str(args.base_cache) for c in ",:\\\n")
                or args.base_cache.stat().st_dev != parent.stat().st_dev):
            p.error("base cache must be outside source on the same filesystem as --parent")
    validate(args, parent, args.base_cache)
    if args.tmpfs_inputs:
        import upper_storage

        args.tmpfs_inputs = upper_storage.input_dir(args)
    if args.private_layers and args.strategy not in ("shared", "shared-casfs"):
        p.error("private layers require explicit shared output mode")
    if args.history_dir is not None:
        if args.history_dir.resolve().is_relative_to(args.source.resolve(strict=True)):
            p.error("--history-dir must be outside the source")
    with ExitStack() as stack:
        scratch = stack.enter_context(tempfile.TemporaryDirectory(
            prefix="scorpio-batch-", dir=parent))
        result = batch(args, Path(scratch), stack)
    if result["cache_status"] == "hit" and result["history_status"] == "read":
        # A warm base is not a sample of the cost of producing a new one.
        result["history_status"] = "skipped_hit"
    if result["history_status"] == "read":
        try:
            record(args.history_dir, result)
            result["history_status"] = "recorded"
        except (OSError, ValueError, RecursionError) as exc:
            result["history_status"] = "skipped"
            print(f"skipping performance history update: {exc}", file=sys.stderr)
    print(json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(*sys.argv[2:])
    else:
        main()
