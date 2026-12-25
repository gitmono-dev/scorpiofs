"""Git-verified regular-file snapshots and sparse per-worktree patches."""
import base64
import collections
import os
from pathlib import Path
import stat
import shutil
import subprocess
import tempfile

from stage_hot_view import _parts, blob_id, checked_file, inventory, stage


class Conflict(Exception):
    def __init__(self, paths):
        self.paths = sorted(set(paths))
        super().__init__("conflicting paths: " + repr(self.paths))


def project(args, old, target, *, delta=None):
    """Verify the old projection locally. Only new identities read the new mount."""
    names = sorted(set(os.fsdecode(n) for n in args.paths.read_bytes().split(b"\n") if n))
    if not 1 <= len(names) <= 16384 or args.max_bytes <= 0:
        raise ValueError("invalid projection limits")
    algo, tracked = inventory(args.repo, args.tree)
    rows = {}
    for name in names:
        _parts(name)
        if name not in tracked:
            raise ValueError(f"expected regular Git input: {name!r}")
        rows[name] = list(tracked[name])
    before = {} if old is None else old["files"]
    if old and algo != old["algorithm"]:
        raise ValueError("object format changed")
    by_id = {}
    sizes = {}
    for path, (mode, oid) in before.items():
        st, data = checked_file(old["lower"], path, args.max_bytes)
        if stat.S_IMODE(st.st_mode) != mode or blob_id(algo, data) != oid:
            raise ValueError(f"previous lower is corrupt: {path!r}")
        if delta and path in delta.files:
            from worktree_delta import sha

            previous = delta.files[path][0]
            if (not previous or (previous.mode, previous.oid) != (mode, oid)
                    or sha(data) != previous.content):
                raise ValueError("previous projection differs from MST/2")
        by_id[mode, oid] = path
        sizes[path] = len(data)

    target.mkdir()
    missing = []
    reused = 0
    for name, identity in rows.items():
        src = name if before.get(name) == identity else by_id.get(tuple(identity))
        if src is None:
            missing.append(name)
            continue
        reused += sizes[src]
        if reused > args.max_bytes:
            raise ValueError("aggregate input byte budget exceeded")
        dst = target / name
        dst.parent.mkdir(exist_ok=True, parents=True)
        if src == name:
            os.link(old["lower"] / src, dst, follow_symlinks=False)
        else:
            # A move or replacement can reuse local bytes but not an old
            # timestamp: Cargo fingerprints depend on the destination path.
            shutil.copyfile(old["lower"] / src, dst, follow_symlinks=False)
            dst.chmod(identity[0])
    fetched = 0
    if delta is not None:
        if delta.tree != args.tree or old is None:
            raise ValueError("invalid MST/2 generation")
        for name in missing:
            entry = delta.files.get(name)
            obj = entry[1] if entry else None
            if obj is None or list((obj.mode, obj.oid)) != rows[name]:
                raise ValueError("new projection needs an unproved file; create a fresh base")
            fetched += obj.size
            if fetched + reused > args.max_bytes:
                raise ValueError("aggregate input byte budget exceeded")
            dst = target / name
            dst.parent.mkdir(exist_ok=True, parents=True)
            with dst.open("xb") as stream:
                stream.write(obj.read())
                os.fchmod(stream.fileno(), obj.mode)
    elif missing:
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            info = stage(args.source, args.repo, args.tree, missing, Path(temp),
                         budget=max(1, args.max_bytes - reused), jobs=args.read_jobs)
            fetched = info["logical_bytes"]
            if fetched + reused > args.max_bytes:
                raise ValueError("aggregate input byte budget exceeded")
            for name in missing:
                dst = target / name
                dst.parent.mkdir(exist_ok=True, parents=True)
                (Path(info["views"][0]) / name).rename(dst)
                # A checkout may carry ancient timestamps. Changed bytes must
                # be newer than the previous successful producer's fingerprints.
                if old:
                    os.utime(dst, None)
    return dict(tree=args.tree, files=rows, algorithm=algo, lower=target), dict(
        files=len(rows), fetched_files=len(missing), fetched_bytes=fetched,
        reused_bytes=reused, removed=len(before.keys() - rows.keys()))


def _encode(value):
    if value is None:
        return None
    mode, data = value
    return [mode, base64.b64encode(data).decode("ascii")]


def _decode(value):
    if value is None:
        return None
    mode, data = value
    if type(mode) is not int or mode not in (0o644, 0o755):
        raise ValueError("invalid patch mode")
    return mode, base64.b64decode(data, validate=True)


def _lower(snapshot, name):
    if name in snapshot["files"]:
        if "lookup" in snapshot:
            return snapshot["lookup"](name)
        st, data = checked_file(snapshot["lower"], name, 1 << 30)
        return stat.S_IMODE(st.st_mode), data


def _merge(base, ours, theirs):
    if ours == base:
        return theirs
    if theirs == base or ours == theirs:
        return ours
    if base is None or ours is None or theirs is None:
        raise Conflict([])
    mode = theirs[0] if ours[0] == base[0] else ours[0]
    if ours[1] == theirs[1]:
        return mode, ours[1]
    with tempfile.TemporaryDirectory() as tmp:
        paths = [Path(tmp) / key for key in ("ours", "base", "theirs")]
        for path, (_, data) in zip(paths, (ours, base, theirs)):
            if b"\0" in data:
                raise Conflict([])
            path.write_bytes(data)
        proc = subprocess.run(["git", "merge-file", "-p", *paths],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode:
            raise Conflict([])
        return mode, proc.stdout


def rebase(old, new, patch):
    """Only infer unambiguous exact-content moves. Conflict on delete vs edit."""
    if not patch:
        return {}, 0
    before, after = old["files"], new["files"]
    removed = collections.defaultdict(list)
    added = collections.defaultdict(list)
    for name in before.keys() - after.keys():
        removed[tuple(before[name])].append(name)
    for name in after.keys() - before.keys():
        added[tuple(after[name])].append(name)
    result = {}
    conflicts = []
    merged = 0
    for name, value in patch.items():
        _parts(name)
        dest = name
        if name in before and name not in after:
            key = tuple(before[name])
            if len(removed[key]) == len(added[key]) == 1:
                dest = added[key][0]
                if dest in patch or value is None:
                    conflicts.append(name)
                    continue
        base = _lower(old, name)
        theirs = _lower(new, dest)
        try:
            content = _merge(base, _decode(value), theirs)
        except Conflict:
            conflicts.append(name)
            continue
        if content != theirs:
            result[dest] = _encode(content)
            merged += int(base != theirs or dest != name)
    # A local addition must not replace an upstream directory or vice versa.
    visible = set(after)
    for name, value in result.items():
        if value is None:
            visible.discard(name)
        else:
            visible.add(name)
    for name in result:
        parts = _parts(name)
        if (any("/".join(parts[:i]) in visible for i in range(1, len(parts)))
                or any(x.startswith(name + "/") for x in visible)):
            conflicts.append(name)
    if conflicts:
        raise Conflict(conflicts)
    return result, merged


def apply_patch(root, patch):
    """Run inside a fresh private overlay before the consumer starts."""
    for name, value in patch.items():
        parts = _parts(name)
        path = root
        for part in parts[:-1]:
            path = path / part
            path.mkdir(exist_ok=True)
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError("invalid parent")
        dst = path / parts[-1]
        if value is None:
            dst.unlink()
        else:
            mode, data = _decode(value)
            with os.fdopen(os.open(dst, os.O_CREAT | os.O_NOFOLLOW | os.O_TRUNC | os.O_WRONLY,
                                   0o600), "wb") as f:
                f.write(data)
                os.fchmod(f.fileno(), mode)


def capture(upper, lower, limit=16 << 20, *, registration=None):
    """Read a quiescent userxattr upper. Never replay a Git registration."""
    if registration is not None:
        # The caller has exclusive use and separately verifies the live link.
        reg = upper / ".git"
        st = reg.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_size > 4096 or os.listxattr(reg) or reg.read_bytes() != registration):
            raise ValueError("foreign registration")
    patch = {}
    for path in [upper, *upper.rglob("*")]:
        st = path.lstat()
        attrs = set(os.listxattr(path, follow_symlinks=False))
        # Overlay bookkeeping belongs to the mount, not to user edits.
        attrs -= {"user.overlay.origin", "user.overlay.impure"}
        if path == upper:
            attrs.discard("user.overlay.uuid")
        if stat.S_ISDIR(st.st_mode):
            if attrs - {"user.overlay.opaque"} or (
                    attrs and os.getxattr(path, "user.overlay.opaque") != b"x"):
                raise ValueError(f"cannot replay opaque directory or xattrs: {path.name!r} {attrs}")
            continue
        name = str(path.relative_to(upper))
        if registration is not None and name == ".git":
            continue
        _parts(name)
        if (stat.S_ISCHR(st.st_mode) and st.st_rdev == 0
                or "user.overlay.whiteout" in attrs and stat.S_ISREG(st.st_mode)):
            if name in lower["files"]:
                patch[name] = None
            else:
                raise ValueError(f"unsupported directory whiteout: {name!r}")
            continue
        mode = stat.S_IMODE(st.st_mode)
        if (not stat.S_ISREG(st.st_mode) or attrs or st.st_nlink != 1
                or mode not in (0o644, 0o755)):
            raise ValueError(f"unsupported upper entry: {name!r}")
        _, data = checked_file(upper, name, limit)
        limit -= len(data)
        if (mode, data) != _lower(lower, name):
            patch[name] = _encode((mode, data))
    return patch
