"""Experimental negative lookup layer for a sealed, single-revision build.

Only use with a trusted, immutable, *complete* manifest and a pinned read-only
checkout of that manifest. A trace suggests names but never proves absence.
Discard the whole layer on error. Never use it for an editable lower tree.
"""
import os
from pathlib import Path
import re
import stat

# Keep the prototype conservative. Unrepresentable hints fall through.
_COMPONENT = re.compile(rb"[a-zA-Z0-9_.+-]{1,255}")
_MISS = re.compile(rb'lookup_node: child ([^ /\n]+) not found under parent [0-9]+ \(path "/rust(?:/([^"\n]*))?"\)')


def candidates(lines):
    """Extract bounded hints from a trusted test run. No hints is fine."""
    result = set()
    for line in lines:
        hit = _MISS.search(line)
        if hit:
            name, parent = hit.groups()
            result.add((parent + b"/" if parent else b"") + name)
            if len(result) >= 8192:
                break
    return result


def select_missing(entries, hints):
    """Exclude tracked names, implied dirs, symlink parents and noncanonical paths.

    entries are all tracked leaf paths relative to this root, as raw bytes.
    """
    leaves = set(entries)
    dirs = {b""}
    for name in leaves:
        parent = name.rpartition(b"/")[0]
        while parent not in dirs:
            dirs.add(parent)
            parent = parent.rpartition(b"/")[0]
    for hint in sorted(hints):
        parts = hint.split(b"/")
        if len(parts) > 64 or len(hint) > 2048 or any(
            p in (b".", b"..", b".git") or not _COMPONENT.fullmatch(p)
            for p in parts
        ):
            continue
        if hint in leaves or hint in dirs or hint.rpartition(b"/")[0] not in dirs:
            continue
        if any(b"/".join(parts[:i]) in leaves for i in range(1, len(parts))):
            continue
        yield hint.decode("ascii")


def project(origin, output, entries, hints):
    """Build a fresh topmost read-only lowerdir for OverlayFS userxattr.

    The caller must also ensure there are no concurrent lower writers, root
    changes, lease changes or untrusted upper layers. This writes no mounts.
    """
    origin = Path(origin)
    output = Path(output)
    output.mkdir(mode=0o700)
    made = []
    checked = set()
    for relative in select_missing(entries, hints):
        path = Path(relative)
        p = origin
        for part in path.parent.parts:
            p = p / part
            if p not in checked:
                if not stat.S_ISDIR(p.lstat().st_mode):
                    raise ValueError("lower directory differs from manifest")
                checked.add(p)
        try:
            (origin / path).lstat()
        except FileNotFoundError:
            pass
        else:
            continue
        target = output / path
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.touch(mode=0o600, exist_ok=False)
        os.setxattr(target, "user.overlay.whiteout", b"y", follow_symlinks=False)
        os.setxattr(target.parent, "user.overlay.opaque", b"x", follow_symlinks=False)
        made.append(relative)
    for directory, _, _ in os.walk(output):
        p = Path(directory)
        source = origin / p.relative_to(output)
        st = source.stat()
        p.chmod(stat.S_IMODE(st.st_mode) & 0o777)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    return made
