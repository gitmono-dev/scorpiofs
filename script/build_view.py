#!/usr/bin/env python3
"""Run a trusted offline build once, then fork disposable Linux build views.

One invocation = one batch. No reuse between batches or authority domains.
The controller supplies the authorized Git input list and a fixed toolchain.
This is not a sandbox for untrusted commands. See script/README.md.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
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
cd "$1"
part=$2
mode=$3
shift 3
bind_ro() {
    /usr/bin/mount -in --bind "$1" "$2"
    /usr/bin/mount -in -o remount,bind,ro "$2"
}
overlay() {
    /usr/bin/mount -in -t overlay overlay -o \
        "lowerdir=$PWD/$1,upperdir=$PWD/$part/$2,workdir=$PWD/$part/$2-work,userxattr,index=off" \
        "view/$2"
}
bind_ro inputs inputs
if [ "$part" = producer ]; then
    bind_ro inputs view/src
    /usr/bin/mount -in --bind producer/out view/out
else
    overlay inputs src
    if [ "$mode" = shared ]; then
        bind_ro base base
        overlay base out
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


def seal(root, artifact):
    """Reject ambiguous overlay inputs, including aliases outside the batch."""
    manifest = hashlib.sha256()
    links = {}
    found = False
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        name = str(path.relative_to(root))
        if any(x.startswith(("user.overlay.", "trusted.overlay."))
               for x in os.listxattr(path, follow_symlinks=False)):
            raise ValueError("unexpected overlay metadata")
        if stat.S_ISREG(st.st_mode):
            inode = (st.st_dev, st.st_ino)
            if inode not in links:
                links[inode] = [name, st.st_nlink, digest(path)]
            links[inode][1] -= 1
            first, _, content = links[inode]
            found |= name == artifact
        elif stat.S_ISDIR(st.st_mode):
            first = content = None
        else:
            raise ValueError(f"unsupported output type: {name!r}")
        record = [name, st.st_mode, st.st_mtime_ns, first, content]
        manifest.update(json.dumps(record, ensure_ascii=True).encode() + b"\n")
    if not found or any(left for _, left, _ in links.values()):
        raise ValueError("missing expected file or hard link outside build output")
    return manifest.hexdigest()


def worker(index, artifact, after, *command):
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
        subprocess.run(shlex.split(after), check=True,
                       env=dict(os.environ, SCORPIO_VIEW_INDEX=index))


def batch(args, root):
    from stage_hot_view import stage

    started = time.monotonic()
    for name in ("view/src", "view/out", "view/cargo"):
        (root / name).mkdir(parents=True)
    names = [os.fsdecode(x) for x in args.paths.read_bytes().split(b"\n") if x]
    hot = stage(args.source, args.repo, args.tree, names, root,
                budget=args.max_bytes, jobs=args.read_jobs)
    Path(hot["views"][0]).rename(root / "inputs")
    staged = time.monotonic()
    env = dict(os.environ, CARGO_HOME=str(root / "view/cargo"),
               CARGO_TARGET_DIR=str(root / "view/out"), CARGO_NET_OFFLINE="true")
    for name in ("CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "SCORPIO_VIEW_INDEX"):
        env.pop(name, None)

    def fingerprints():
        return [digest(p) for p in args.tool]

    mode = "independent" if args.independent else "shared"
    tools = fingerprints()

    def launch(index):
        part = root / index
        for name in ("out", "out-work", "src", "src-work", "cargo"):
            (part / name).mkdir(parents=True)
        child = subprocess.run([
            "/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
            "--propagation", "private", "/bin/sh", "-c", _MOUNT, "build-view",
            root, index, mode, sys.executable, "-I", "-B", Path(__file__).resolve(),
            "--worker", index, args.artifact, args.after, *args.command,
        ], env=env, stdout=sys.stderr)
        if child.returncode:
            raise RuntimeError(f"build view {index} exited with status {child.returncode}")

    base_hash = None
    if not args.independent:
        launch("producer")
        output = root / "producer/out"
        base_hash = seal(output, args.artifact)
        if tools != fingerprints():
            raise ValueError("tool changed during producer build")
        # One producer, one freshly allocated private parent. Never replace a
        # published generation. Readers do not start until the rename returns.
        output.rename(root / "base")
    ready = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workspaces) as pool:
        list(pool.map(launch, map(str, range(args.workspaces))))
    if tools != fingerprints():
        raise ValueError("tool changed during consumer build")
    if base_hash is not None and seal(root / "base", args.artifact) != base_hash:
        raise ValueError("shared output changed")
    done = time.monotonic()
    # Count physical output blocks once per batch (including hard links once).
    outputs = [root / str(i) / "out" for i in range(args.workspaces)]
    if base_hash is not None:
        outputs.append(root / "base")
    usage = subprocess.check_output(["/usr/bin/du", "-sxc", "-B1", *outputs],
                                    env=dict(os.environ, LC_ALL="C"))
    size = int(usage.splitlines()[-1].split()[0])
    return dict(tree=args.tree, files=hot["files"], workspaces=args.workspaces,
                stage_s=staged - started, output_bytes=size,
                base_sha256=base_hash, prepare_s=ready - started,
                total_s=done - started)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "repo", "paths", "parent"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--tree", required=True, help="full Git tree ID for source")
    p.add_argument("--tool", type=Path, action="append", required=True,
                   help="pinned toolchain file to check before/after, repeatable")
    p.add_argument("--artifact", required=True, help="regular file under CARGO_TARGET_DIR")
    p.add_argument("--workspaces", type=int, required=True)
    p.add_argument("--read-jobs", type=int, default=8)
    p.add_argument("--max-bytes", type=int, default=128 << 20)
    p.add_argument("--after", default="", help="per-view driver, split as argv, no shell")
    p.add_argument("--independent", action="store_true", help="control with empty outputs")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.command[:1] == ["--"]:
        args.command.pop(0)
    parent = args.parent.resolve(strict=True)
    if (not args.command or not 1 <= args.workspaces <= 64 or os.geteuid() == 0
            or any(c in str(parent) for c in ",:\\\n")
            or Path(args.artifact).is_absolute()
            or any(c in ("", ".", "..") for c in args.artifact.split("/"))):
        p.error("invalid command, user, count, mount path or artifact")
    with tempfile.TemporaryDirectory(prefix="scorpio-batch-", dir=parent) as scratch:
        result = batch(args, Path(scratch))
    print(json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(*sys.argv[2:])
    else:
        main()
