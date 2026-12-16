#!/usr/bin/env python3
"""Stage an unmounted, verified hot layer for trusted build-view experiments.

The caller supplies an immutable authorized source, its complete Git tree and a
private output parent. Use only the final JSON response. No partial tree is
advertised on error. No edits, mounts or privilege changes are made for callers.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


def inventory(repo, tree):
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])

    algorithm = git("rev-parse", "--show-object-format").strip().decode("ascii")
    if algorithm not in ("sha1", "sha256"):
        raise ValueError("unsupported Git object format")
    if not re.fullmatch("[0-9a-f]{%d}" % (2 * hashlib.new(algorithm).digest_size), tree):
        raise ValueError("expected a full tree ID")
    if git("cat-file", "-t", tree).strip() != b"tree":
        raise ValueError("object is not a tree")
    rows = {}
    for row in git("ls-tree", "-rz", "--full-tree", tree).split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        mode, kind, oid = meta.split()
        if mode in (b"100644", b"100755") and kind == b"blob":
            rows[os.fsdecode(name)] = (int(mode, 8) & 0o777, oid.decode("ascii"))
    return algorithm, rows


def blob_id(algorithm, data):
    h = hashlib.new(algorithm)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def checked_file(source, name, maximum):
    parts = name.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts):
        raise ValueError("unsafe component")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(source, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > maximum:
            raise ValueError("file type or byte budget exceeded")
        data = stream.read(st.st_size + 1)
        end = os.fstat(fd)
        if len(data) != st.st_size or (st.st_mtime_ns, st.st_ctime_ns, st.st_size) != (
            end.st_mtime_ns, end.st_ctime_ns, end.st_size
        ):
            raise ValueError("source changed during staging")
    return st, data


def stage(source, repo, tree, files, parent, forks=0, budget=128 << 20):
    source, parent = Path(source).resolve(strict=True), Path(parent).resolve(strict=True)
    if parent.is_relative_to(source) or not 0 <= forks <= 64 or budget < 1:
        raise ValueError("invalid staging root, fork count or byte budget")
    names = sorted(set(files))
    if not names or len(names) > 16384:
        raise ValueError("expected 1 to 16384 distinct paths")
    algo, rows = inventory(repo, tree)
    if forks:
        fs = subprocess.check_output(["findmnt", "-nro", "FSTYPE", "-T", parent]).strip()
        if fs != b"casfs" or algo != "sha1":
            raise ValueError("CASFS forks require a compatible local mount and Git SHA-1")
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("requires fd-based directory cleanup")
    root = Path(tempfile.mkdtemp(prefix="scorpio-hot-", dir=parent))
    try:
        hot = root / "hot"
        hot.mkdir()
        stamps = []
        total = 0
        for name in names:
            if name not in rows:
                raise ValueError(f"not a regular tracked input: {name!r}")
            mode, expected = rows[name]
            st, data = checked_file(source, name, budget - total)
            if bool(st.st_mode & 0o111) != bool(mode & 0o111) or blob_id(algo, data) != expected:
                raise ValueError(f"source differs from Git: {name!r}")
            dest = hot / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as f:
                f.write(data)
            dest.chmod(mode)
            if dest.read_bytes() != data:
                raise ValueError("destination differs from verified source")
            stamps.append((name, st.st_mtime_ns))
            total += len(data)

        def restore(view):
            for name, ns in stamps:
                file = view / name
                os.utime(file, ns=(file.stat().st_atime_ns, ns), follow_symlinks=False)
                if file.stat().st_mtime_ns != ns:
                    raise ValueError("cannot represent source mtime")

        restore(hot)
        views = []
        key = None
        if forks:
            key = os.getxattr(hot, "casfs.hash")
            for idx in range(forks):
                view = root / f"view-{idx}"
                view.mkdir()
                os.setxattr(view, "casfs.hash", key)
                restore(view)
                if os.getxattr(view, "casfs.hash") != key:
                    raise ValueError("CASFS tree changed during metadata restoration")
                views.append(str(view))
        return dict(git_tree=tree, algorithm=algo, files=len(names), logical_bytes=total,
                    casfs_tree=key.decode("ascii") if key else None,
                    root=str(root), views=views or [str(hot)])
    except BaseException:
        shutil.rmtree(root)
        raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--tree", required=True, help="full ID of the Git tree corresponding to source")
    p.add_argument("--paths", type=Path, required=True, help="one relative path per line")
    p.add_argument("--parent", type=Path, required=True, help="private directory outside source")
    p.add_argument("--casfs-forks", type=int, default=0)
    p.add_argument("--max-bytes", type=int, default=128 << 20)
    args = p.parse_args()
    if os.geteuid() == 0:
        p.error("run as the unprivileged mount owner")
    names = [os.fsdecode(s) for s in args.paths.read_bytes().split(b"\n") if s]
    result = stage(args.source, args.repo, args.tree, names, args.parent,
                   args.casfs_forks, args.max_bytes)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
