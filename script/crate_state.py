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


def _inventory(roots, *, allocated=False):
    """Reject special files and fingerprint the local, single-writer state."""
    files, objects = [], {}
    sizes = [0] * len(roots)
    for index, root in enumerate(roots):
        if root is None:
            continue
        _directory(root)
        counted = set()
        pending = [root]
        while pending:
            for path in pending.pop().iterdir():
                st = path.lstat()
                if stat.S_ISDIR(st.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(st.st_mode):
                    if not allocated:
                        sizes[index] += st.st_size
                    elif (st.st_dev, st.st_ino) not in counted:
                        counted.add((st.st_dev, st.st_ino))
                        sizes[index] += st.st_blocks * 512
                    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                    files.append((index, str(path.relative_to(root)), identity, st.st_ctime_ns))
                    if path.suffix in (".o", ".bc"):
                        objects.setdefault((index, *identity), set()).add(str(path.relative_to(root)))
                else:
                    raise ValueError("unexpected link or special file in incremental state")
    return action.key(sorted(files)), objects, sizes


# A compiler can link the original seed's objects even without a handoff.
# Count only work products created *after* seeding and carried forward to
# a different session path. Query cache hits are not visible at this layer.
_MISSES = 2
_COOLDOWN = 16
_MAX_HISTORY = 8 << 20


def _decide(prior, generation, index, size, before, after, moved, minimum):
    """Learn per crate on successful public misses. Never select a result."""
    wake = prior.get("wake", 0)
    if generation < wake:
        return prior, dict(mode="private", probe_at=wake)
    cold = not prior or wake == generation
    seed = ({key for key in before if key[0] == index} if cold else
            {tuple(key) for key in prior["seed"]})
    observed = sum(key[3] for key in moved if key[0] == index and key not in seed)
    # Amortize a cold start. A useful second session resets the loss streak.
    useful = observed > 0 and 100 * observed >= size * minimum
    through = prior.get("growth_through", 0)
    misses = 0 if cold or useful or generation <= through else prior["misses"] + 1
    report = dict(mode="seed" if cold else "reuse", state_bytes=size,
                  new_relinked_bytes=observed, misses=misses)
    if misses >= _MISSES:
        report["probe_at"] = generation + 1 + _COOLDOWN
        return dict(wake=report["probe_at"]), report
    state = dict(seed=sorted(seed & after.keys()), misses=misses)
    if generation <= through:
        state["growth_through"] = report["growth_through"] = through
    return state, report


class ProducerState:
    """One compatible producer at a time, independent of the exact action key."""

    def __init__(self, session, *, seed, profile, directories, policy="fixed",
                 min_reuse_percent=1, min_private_growth_mib=None):
        if (policy not in ("fixed", "adaptive") or type(min_reuse_percent) is not int
                or not 0 <= min_reuse_percent <= 100):
            raise ValueError("invalid producer policy or reuse threshold")
        self.learn = policy == "adaptive"
        self.minimum = min_reuse_percent
        if min_private_growth_mib is not None and (
                not self.learn or type(min_private_growth_mib) is not int
                or min_private_growth_mib < 1):
            raise ValueError("private growth requires adaptive policy and positive MiB")
        self.growth = (min_private_growth_mib or 0) << 20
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
        if self.learn:
            owner = action.key(["adaptive-v1", owner, self.minimum, _MISSES, _COOLDOWN])
        if self.growth:
            owner = action.key(["private-growth-v1", owner, self.growth])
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
                present = os.path.lexists(ready)
                if present:
                    action.private(ready).rename(stage)
                    record = stage / "manifest"
                    if action.regular(record).st_size > (_MAX_HISTORY if self.learn else 2048):
                        raise ValueError("invalid producer state manifest")
                    previous = json.loads(record.read_bytes())
                    if previous["owner"] != self.slot.name:
                        raise ValueError("wrong producer state family")
                    record.unlink()
                else:
                    stage.mkdir(mode=0o700)
                    previous = {"generation": 0, "input": None}
                generation = previous["generation"] + 1
                history = (previous["history"] if self.learn and present else
                           [{} for _ in roots])
                if len(history) != len(roots):
                    raise ValueError("invalid producer history")
                # Only the private staging area is changed. A failed attempt
                # cannot advance the policy or leave an unverified warm state.
                resume = [i for i, h in enumerate(history)
                          if not present or h.get("wake") == generation]
                active = [i for i, h in enumerate(history) if generation >= h.get("wake", 0)]
                mounts = [roots[i] if i in active else None for i in range(len(roots))]
                if present and resume:
                    retained = [p if i not in resume else None for i, p in enumerate(mounts)]
                    if previous["seal"] != _inventory(retained)[0]:
                        raise ValueError("incremental state changed outside the producer lease")
                for i in resume:
                    _inventory([self.source[i]])
                    shutil.copytree(self.source[i], roots[i], symlinks=True)
                seal, before, _ = _inventory(mounts)
                if present and not resume and previous["seal"] != seal:
                    raise ValueError("incremental state changed outside the producer lease")
                # Sample only the first unbound build after a loss streak.
                # No duplicate action or extra compile is issued for exploration.
                probes = [i for i, h in enumerate(history)
                          if self.growth and h.get("wake") == generation + _COOLDOWN]
                targets = [self.target[i] if i in probes else None for i in range(len(roots))]
                if probes:
                    baseline = _inventory(targets, allocated=True)[2]
                cmd = []
                if active:
                    cmd = ["/usr/bin/unshare", "--map-current-user", "--mount", "--keep-caps",
                           "--propagation", "private", "/bin/sh", "-ec", _BIND,
                           "scorpio-producer", str(len(active))]
                    for i in active:
                        cmd.extend([str(roots[i]), str(_directory(self.target[i]))])
                session = self.session
                subprocess.run(cmd + session.producer, env=session.producer_env, cwd=session.src,
                               pass_fds=(fd,), check=True)
                if probes:
                    current = _inventory(targets, allocated=True)[2]
                seal, after, sizes = _inventory(mounts)
                same = before.keys() & after.keys()
                relinked = [obj for obj in same if after[obj] - before[obj]]
                warm = any(i not in resume for i in active)
                receipt = dict(owner=self.slot.name, generation=generation, warm=warm,
                               previous=previous["input"], input=action.key(inputs), wait_s=wait,
                               prior_objects=len(before), current_objects=len(after),
                               kept_objects=len(same), relinked=len(relinked),
                               relinked_bytes=sum(obj[3] for obj in relinked),
                               by_crate={path.name: sum(obj[0] == i for obj in relinked)
                                         for i, path in enumerate(self.target)})
                manifest = dict(owner=self.slot.name, generation=generation, input=receipt["input"])
                if self.learn:
                    receipt["policy"] = {}
                    for i, path in enumerate(self.target):
                        state, report = _decide(history[i], generation, i, sizes[i],
                                                before, after, relinked, self.minimum)
                        if i in probes:
                            gain = max(0, current[i] - baseline[i])
                            report["private_growth_bytes"] = gain
                            if gain >= self.growth:
                                # This is retained allocation, not device I/O.
                                report["probe_at"] = generation + 1
                                state = dict(wake=generation + 1,
                                             growth_through=generation + _COOLDOWN)
                        receipt["policy"][path.name] = report
                        history[i] = state
                        if mounts[i] is not None and "wake" in state:
                            shutil.rmtree(roots[i])
                            mounts[i] = None
                    if len(active) != sum(p is not None for p in mounts):
                        seal = _inventory(mounts)[0]
                    manifest["history"] = history
                manifest["seal"] = seal
                encoded = action.encode(manifest)
                yield receipt
                # Oversized evidence must not turn a verified build into a failure.
                if len(encoded) <= (_MAX_HISTORY if self.learn else 2048):
                    (stage / "manifest").write_bytes(encoded)
                    stage.rename(ready)
        finally:
            os.close(fd)
