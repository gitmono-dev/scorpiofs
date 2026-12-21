"""Lease the incremental directories of explicitly selected public Rust crates.

This module runs only inside a trusted, pinned Linux build view. Exact
result selection remains the responsibility of CrateStore and rustc.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

import build_action as action


# Bind only the selected directories, in a child mount namespace. Neither
# the producer nor the subsequent private compile inherits capabilities.
_BIND = """
set -eu
n=$1
shift
while [ "$n" -gt 0 ]; do
    /usr/bin/mount -in --bind "$1" "$2"
    shift 2
    n=$((n-1))
done
exec /usr/bin/setpriv --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- "$@"
"""


def _directory(path):
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("expected a canonical incremental directory")
    return path


def _inventory(roots):
    """Reject special files and fingerprint the local, single-writer state."""
    files, objects = [], {}
    for index, root in enumerate(roots):
        _directory(root)
        pending = [root]
        while pending:
            for path in pending.pop().iterdir():
                st = path.lstat()
                if stat.S_ISDIR(st.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(st.st_mode):
                    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                    files.append((index, str(path.relative_to(root)), identity, st.st_ctime_ns))
                    if path.suffix in (".o", ".bc"):
                        objects[(index, *identity)] = str(path.relative_to(root))
                else:
                    raise ValueError("unexpected link or special file in incremental state")
    return action.key(sorted(files)), objects


class ProducerState:
    """One compatible producer at a time, independent of the exact action key."""

    def __init__(self, session, *, seed, profile, directories):
        base = _directory(Path(seed))
        store = session.store
        if (not store.hot or not isinstance(profile, str) or not profile.strip()
                or not isinstance(directories, list) or not directories
                or len(set(directories)) != len(directories)):
            raise ValueError("expected crate tmpfs, pinned profile and distinct incremental paths")
        if any(base.is_relative_to(p) or p.is_relative_to(base)
               for p in (session.out, session.src, store.root, store.hot, store.live)):
            raise ValueError("the immutable producer seed must be separate")
        names = sorted(directories)
        argv = session.argv
        private = {v.replace("-", "_") for v in [session.binary, "rustc_main"]}
        for i, arg in enumerate(argv):
            if arg == "--crate-name":
                private.add(argv[i + 1].replace("-", "_"))
            elif arg.startswith("--crate-name="):
                private.add(arg.split("=", 1)[1].replace("-", "_"))
        self.source, self.target = [], []
        for name in names:
            path = Path(name)
            match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)-[a-z0-9]+", path.name)
            if (not match or match[1] in private or path.parent.name != "incremental"
                    or any(part in ("", ".", "..") for part in name.split("/"))
                    or any(path.is_relative_to(other) for other in names if name != other)):
                raise ValueError("expected disjoint public crate incremental directories")
            self.source.append(_directory(base / path))
            self.target.append(_directory(session.out / path))
        owner = action.key(["producer-state-v1", store.context, session.shared,
                            sorted(session.common), profile, str(base), names])
        self.slot = action.private(action.private(store.hot / "producer-v1", True) / owner, True)
        self.session = session

    @contextmanager
    def run(self, inputs):
        """Commit the next generation only after the caller verifies the result."""
        fd = os.open(self.slot, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            start = time.monotonic()
            fcntl.flock(fd, fcntl.LOCK_EX)
            wait = time.monotonic() - start
            with tempfile.TemporaryDirectory(dir=self.slot) as scratch:
                stage = Path(scratch) / "state"
                ready = self.slot / "ready"
                roots = [stage / str(i) for i in range(len(self.target))]
                warm = os.path.lexists(ready)
                if warm:
                    action.private(ready).rename(stage)
                    record = stage / "manifest"
                    if action.regular(record).st_size > 2048:
                        raise ValueError("invalid producer state manifest")
                    previous = json.loads(record.read_bytes())
                    if previous["owner"] != self.slot.name:
                        raise ValueError("wrong producer state family")
                    record.unlink()
                else:
                    stage.mkdir(mode=0o700)
                    _inventory(self.source)
                    for src, dst in zip(self.source, roots):
                        shutil.copytree(src, dst, symlinks=True)
                    previous = {"generation": 0, "input": None}
                seal, before = _inventory(roots)
                if warm and previous["seal"] != seal:
                    raise ValueError("incremental state changed outside the producer lease")
                cmd = ["/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
                       "--propagation", "private", "/bin/sh", "-ec", _BIND,
                       "scorpio-producer", str(len(roots))]
                for src, dest in zip(roots, self.target):
                    cmd.extend([str(src), str(_directory(dest))])
                session = self.session
                subprocess.run(cmd + session.producer, env=session.env, cwd=session.src,
                               pass_fds=(fd,), check=True)
                seal, after = _inventory(roots)
                generation = previous["generation"] + 1
                same = before.keys() & after.keys()
                relinked = [obj for obj in same if before[obj] != after[obj]]
                receipt = dict(owner=self.slot.name, generation=generation, warm=warm,
                               previous=previous["input"], input=action.key(inputs), wait_s=wait,
                               prior_objects=len(before), current_objects=len(after),
                               kept_objects=len(same), relinked=len(relinked),
                               relinked_bytes=sum(obj[3] for obj in relinked),
                               by_crate={path.name: sum(obj[0] == i for obj in relinked)
                                         for i, path in enumerate(self.target)})
                yield receipt
                (stage / "manifest").write_bytes(action.encode(dict(
                    owner=self.slot.name, generation=generation, seal=seal, input=receipt["input"])))
                stage.rename(ready)
        finally:
            os.close(fd)
