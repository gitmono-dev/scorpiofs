"""Lease only rustc incremental deltas from trusted, private Linux build views."""
from collections import Counter
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from build_policy import private_dir
import upper_storage


def options(parser):
    upper_storage.options(parser)
    parser.add_argument("--private-layers", type=Path, help="existing private local cache")
    parser.add_argument("--workspace-id", action="append", default=[],
                        help="stable private workspace identity in slot order, repeat for each slot")
    parser.add_argument("--layer-profile", help="pinned consumer recipe and toolchain identity")
    parser.add_argument("--incremental-dir", action="append", default=[],
                        help="relative rustc incremental directory under view/out, repeatable")


def validate(args, parent, base_cache):
    parent = upper_storage.validate(args, parent, base_cache)
    if args.private_layers is None:
        if args.workspace_id or args.layer_profile or args.incremental_dir:
            raise ValueError("layer options require --private-layers")
        return
    ids = args.workspace_id
    if (not base_cache or not args.layer_profile or len(ids) != args.workspaces
            or not all(ids) or len(set(ids)) != len(ids) or not args.incremental_dir):
        raise ValueError("expected build base, profile, distinct workspace IDs and incremental paths")
    private_dir(args.private_layers)
    root = args.private_layers.resolve(strict=True)
    if root.stat().st_dev != parent.stat().st_dev:
        raise ValueError("private layers must be on the consumer upper filesystem")
    for other in (args.source.resolve(), Path(base_cache).resolve()):
        if root.is_relative_to(other) or other.is_relative_to(root):
            raise ValueError("separate private layers from the source and build base")
    seen = []
    for raw in args.incremental_dir:
        path = Path(raw)
        if (path.name != "incremental" or any(x in ("", ".", "..") for x in raw.split("/"))
                or any(path.is_relative_to(p) or p.is_relative_to(path) for p in seen)):
            raise ValueError("expected disjoint relative paths ending in incremental")
        seen.append(path)
    args.private_layers = root


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def directories(root, relative, create=False):
    """Never follow a symlink through the upper, even during collection."""
    path = root
    for part in Path(relative).parts:
        path /= part
        if create:
            path.mkdir(exist_ok=True)
        if not os.path.lexists(path):
            return None
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError("invalid incremental directory")
    return path


def inspect(root):
    """Hash regular files, hard-link topology and kernel whiteouts."""
    seen, links, expected = {}, Counter(), Counter()
    records = []
    size = 0

    def walk(folder):
        nonlocal size
        for p in sorted(folder.iterdir()):
            st = p.lstat()
            path = str(p.relative_to(root))
            identity = (st.st_dev, st.st_ino)
            if identity not in seen:
                size += st.st_blocks * 512
            if stat.S_ISDIR(st.st_mode):
                records.append((path, st.st_mode))
                walk(p)
            elif stat.S_ISREG(st.st_mode) or (stat.S_ISCHR(st.st_mode) and st.st_rdev == 0):
                # OverlayFS can share one 0:0 whiteout inode with other
                # deletion markers in the disposable upper. It contains
                # no user data. Regular files must have no outside alias.
                if stat.S_ISREG(st.st_mode):
                    links[identity] += 1
                    expected[identity] = st.st_nlink
                if identity in seen:
                    records.append((path, "link", seen[identity]))
                    continue
                seen[identity] = path
                checksum = "whiteout"
                if stat.S_ISREG(st.st_mode):
                    with p.open("rb") as f:
                        checksum = hashlib.file_digest(f, "sha256").hexdigest()
                records.append((path, st.st_mode, st.st_mtime_ns, checksum))
            else:
                raise ValueError("unsupported incremental entry")

    walk(root)
    if links != expected:
        raise ValueError("external data link in private incremental layer")
    return fingerprint(records), size


@contextmanager
def lease(args, work, base, binding):
    """Move deltas out of the cache before mounting. Failure leaves a cold slot."""
    metrics = dict(restored=0, saved=0, bytes=0)
    if args.private_layers is None:
        yield metrics
        return
    if base is None:
        raise ValueError("private layers require a shared base")
    st = base.stat()
    context = ["scorpio-private-v1", binding, st.st_dev, st.st_ino, args.metacopy,
               args.layer_profile, sorted(args.incremental_dir), list(os.uname())]
    with ExitStack() as stack:
        slots = []
        for i, name in enumerate(args.workspace_id):
            slot = args.private_layers / fingerprint([context, name])
            slot.mkdir(mode=0o700, exist_ok=True)
            private_dir(slot)
            fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            slots.append((slot, work / str(i) / "out"))
        for slot, upper in slots:
            ready = slot / "ready"
            if not os.path.lexists(ready):
                continue
            private_dir(ready)
            data = ready / "data"
            private_dir(data)
            seal = ready / "seal"
            if (not stat.S_ISREG(seal.lstat().st_mode) or seal.stat().st_size != 64
                    or seal.read_text() != fingerprint([slot.name, inspect(data)[0]])):
                raise ValueError("private incremental seal mismatch")
            # Never remount an in-use upper after a controller crash.
            # A single controller can restore the same slot in successive
            # batches. Discard the empty parents and old seal after each lease.
            scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=work)))
            old = ready.rename(scratch / "restored")
            upper.mkdir(parents=True, exist_ok=True)
            for path in args.incremental_dir:
                src = directories(old / "data", path)
                if src is not None:
                    parent = directories(upper, Path(path).parent, True)
                    src.rename(parent / src.name)
            metrics["restored"] += 1

        yield metrics

        # The caller has waited for every worker and re-verified the base.
        pending = []
        for slot, upper in slots:
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=slot)))
            stage = temp / "next"
            data = stage / "data"
            stage.mkdir(mode=0o700)
            data.mkdir(mode=0o700)
            for path in args.incremental_dir:
                src = directories(upper, path)
                if src is not None:
                    parent = directories(data, Path(path).parent, True)
                    src.rename(parent / src.name)
            if not any(data.iterdir()):
                continue
            digest, size = inspect(data)
            (stage / "seal").write_text(fingerprint([slot.name, digest]))
            metrics["bytes"] += size
            pending.append((stage, slot))
        for stage, slot in pending:
            stage.rename(slot / "ready")
            metrics["saved"] += 1
