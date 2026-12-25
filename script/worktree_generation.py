"""Shared lower generations for an exclusive, detached Linux workspace cohort.

A publisher runs only at a build barrier. The old mount group and its private
uppers survive until publication. Never change a file backing a live lower.
This is not a live-switch API for independent writers or a crash recovery log.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from stage1_checkout import check
from stage_hot_view import checked_file, blob_id
from worktree_delta import MODES, git, text, safe, observed, install, update_index
from worktree_layers import apply_patch, capture, rebase, _decode

DEPTH = 6
MAX_PRIVATE = 16 << 20


def parallel(fn, items):
    with ThreadPoolExecutor(max_workers=16) as executor:
        return list(executor.map(fn, items))


def identities(pair):
    return tuple(replace(f, source=None) if f else None for f in pair)


def accumulate(cumulative, changes):
    """Compose a direct delta from the anchor, preserving deleted paths.

    A digest check on the join prevents accidentally compacting a stale
    chain. Keep references to the latest proved bodies, never a mutable view.
    """
    result = dict(cumulative)
    for name, (before, after) in changes.items():
        if name in result:
            first, previous = result[name]
            left, right = identities((previous, before))
            check(left == right, "delta composition at a different base")
        else:
            first = before
        left, right = identities((first, after))
        if left == right:
            result.pop(name, None)
        else:
            result[name] = first, after
    return result


def write_cost(files):
    """Lower bound in 4 KiB extents, charging at least one per directory entry."""
    return sum(max(1, (obj.size + 4095) // 4096) if obj else 1 for _, obj in files.values())


def fold(segments, changes, *, depth=DEPTH):
    """Pick a contiguous newest suffix using only already proved changes.

    Bound lookup depth without repeatedly rewriting an expensive old prefix.
    On overflow minimize estimated new extents per level freed, breaking
    ties toward a shorter rewrite. The remainder is not touched or fetched.
    Input segments are newest first. Return the number consumed and the edit
    relative to the first untouched segment (or to the original anchor).
    """
    check(0 < depth <= DEPTH and len(segments) <= depth, "bad generation count")
    if not changes or len(segments) < depth:
        return 0, changes
    best = None
    files = changes
    for count, previous in enumerate(segments, 1):
        files = accumulate(previous, files)
        cost = write_cost(files)
        if best is None or cost * best[0] < best[1] * count:
            best = count, cost, files
    return best[0], best[2]


def project(repo, update, private):
    """Project only edited paths plus potential exact rename candidates.

    Include their parents and descendants for file/directory conflicts.
    Use Git as the independent name oracle. Only private base bodies are
    read from the old revision. New bodies come from verified receipts.
    """
    names = set(private)
    for name in names:
        safe(name)
    check(
        len(names) <= 1024 and sum(len(n.encode()) + 1 for n in names) < 65536,
        "oversize private projection",
    )
    rows = {}
    if names:
        raw = git(
            repo, "--literal-pathspecs", "ls-tree", "-rz", update.previous, "--", *sorted(names)
        )
        for value in raw.split(b"\0"):
            if not value:
                continue
            head, path = value.decode().split("\t", 1)
            mode, kind, oid = head.split()
            safe(path)
            check(mode in MODES and kind == "blob" and path in names, "non-file private base")
            rows[path] = (MODES[mode], oid)
    after = dict(rows)
    for name, (old, new) in update.files.items():
        safe(name)
        for record, obj in ((rows, old), (after, new)):
            if obj is not None:
                record[name] = obj.mode, obj.oid
            else:
                record.pop(name, None)
    check(not names.intersection(update.gitlinks), "private submodule update")
    for name in names:
        if name not in rows:
            # A missing path can also be hidden by an unchanged file ancestor.
            parts = safe(name)
            for i in range(1, len(parts)):
                parent = "/".join(parts[:i])
                record = git(
                    repo, "--literal-pathspecs", "ls-tree", "-z", update.previous, "--", parent
                )
                check(
                    not record or record.startswith(b"040000 tree "), "non-directory ancestor"
                )
    bodies = {}
    budget = MAX_PRIVATE

    def read(name):
        nonlocal budget
        mode, oid = rows[name]
        if oid not in bodies:
            size = int(text(repo, "cat-file", "-s", oid))
            check(0 <= size <= budget, "private projection budget")
            body = git(repo, "cat-file", "blob", oid)
            algo = "sha1" if len(oid) == 40 else "sha256"
            check(len(body) == size and blob_id(algo, body) == oid, "invalid private base")
            bodies[oid] = body
            budget -= size
        return mode, bodies[oid]

    def target(name):
        if name in update.files:
            obj = update.files[name][1]
            return obj.mode, obj.read()
        return read(name)

    return dict(files=rows, lookup=read), dict(files=after, lookup=target)


def plan(repo, update, slots, registrations):
    """Rebase all private overlays before constructing any new mount."""
    names = set()
    for upper in slots:
        for path in upper.rglob("*"):
            if not stat.S_ISDIR(path.lstat().st_mode):
                name = str(path.relative_to(upper))
                if name != ".git":
                    names.add(name)
    old, new = project(repo, update, names)
    plans = []
    for upper, reg in zip(slots, registrations, strict=True):
        patch = capture(upper, old, MAX_PRIVATE, registration=reg)
        next_patch, merged = rebase(old, new, patch)
        plans.append((patch, next_patch, merged))
    return plans


def verify(root, update, patch):
    for name, (_, obj) in update.files.items():
        if name not in patch:
            observed(root, name, obj)
    for name, value in patch.items():
        if value is None:
            check(not os.path.lexists(root / name), "lost whiteout")
        else:
            info, data = checked_file(root, name, MAX_PRIVATE)
            check((stat.S_IMODE(info.st_mode), data) == _decode(value), "lost private edit")


def check_isolated(base):
    check(
        os.geteuid()
        and base.resolve(strict=True) == base
        and base.is_dir()
        and re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(base))
        and base.stat().st_uid == os.getuid()
        and not base.stat().st_mode & 0o077,
        "expected a private managed directory",
    )
    init = subprocess.check_output(
        ["sudo", "-n", "/usr/bin/readlink", "/proc/1/ns/mnt"], text=True
    )
    check(
        os.readlink("/proc/self/ns/mnt") != init.strip()
        and not any(
            " shared:" in s.partition(" - ")[0]
            for s in Path("/proc/self/mountinfo").read_text().splitlines()
        ),
        "isolated private mount namespace required",
    )


def lock(base):
    """The supervisor owns writer quiescence. Exclude a second publisher."""
    check_isolated(base)
    stream = os.fdopen(
        os.open(base / "publisher.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY, 0o600), "wb"
    )
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def record(path, data):
    tmp = path.with_suffix(".pending")
    with tmp.open("x") as f:
        json.dump(data, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def mkdir(path):
    path.mkdir(mode=0o700)
    return path


def mount(*args):
    subprocess.run(["sudo", "-n", "/usr/bin/mount", "-in", *args], check=True, env={})


def mounted(path):
    return any(
        s.split()[4] == str(path) for s in Path("/proc/self/mountinfo").read_text().splitlines()
    )


def detach(path):
    if mounted(path):
        subprocess.run(["sudo", "-n", "/usr/bin/umount", "-i", path], check=True, env={})


def overlay(part, layers, view):
    upper = mkdir(part / "upper")
    work = mkdir(part / "work")
    lower = ":".join(map(str, layers))
    opts = (
        f"nosuid,nodev,noexec,lowerdir={lower},upperdir={upper},workdir={work},"
        "userxattr,index=off,metacopy=off,xino=off"
    )
    check(len(opts) < 4000 and not any(view.iterdir()), "invalid overlay mount")
    mount("-t", "overlay", "overlay", "-o", opts, view)
    return upper


def delta_layer(generation, lower, files):
    """Create whiteouts via OverlayFS. Bind and seal the upper after unmount."""
    part = mkdir(generation / "delta")
    view = mkdir(part / "view")
    upper = overlay(part, lower, view)
    try:
        install(view, files)
    finally:
        detach(view)
    mount("--bind", upper, upper)
    try:
        mount("-o", "remount,bind,ro,nodev,nosuid,noexec", upper)
        check(os.statvfs(upper).f_flag & os.ST_RDONLY, "writable delta")
    except BaseException:
        detach(upper)
        raise
    return upper


def indices(paths, update, stack):
    """Preserve independent indices, reverse every successful ref on error."""
    done = []

    def advance(path):
        update_index(path, update)
        done.append(path)

    def undo():
        parallel(lambda p: update_index(p, update, reverse=True), done)

    stack.callback(undo)
    parallel(advance, paths)


def move(old, new):
    entries = list(new.iterdir())
    check(
        mounted(old)
        and not mounted(new)
        and (
            not entries
            or new.name in {"wt", "prepared"}
            and all(
                p.name.isdecimal() and stat.S_ISDIR(p.lstat().st_mode) and not any(p.iterdir())
                for p in entries
            )
        ),
        "foreign group mount",
    )
    mount("--move", old, new)


def swap_group(stack, active, prepared, previous):
    """Two moves under the exclusive gate. Undo in reverse before detaching."""
    move(active, previous)
    stack.callback(move, previous, active)
    move(prepared, active)
    stack.callback(move, active, prepared)


def retire_group(group, paths):
    def one(path):
        detach(group / path.name)

    parallel(one, paths)
    detach(group)


class SharedLower:
    """Bounded sparse deltas above one immutable EROFS anchor."""

    def __init__(self, base, paths):
        self.base = base
        self.paths = paths
        self.layers = [base / "seed"]
        self.cumulative = {}
        self.segments = []
        self.slots = [base / "parts" / p.name / "upper" for p in paths]
        self.registrations = [(base / "registrations" / p.name).read_bytes() for p in paths]
        check(os.statvfs(self.layers[0]).f_flag & os.ST_RDONLY, "mutable anchor")

    def advance(self, repo, generation, update, expected, publish):
        now = time.monotonic
        start = now()
        plans = plan(repo, update, self.slots, self.registrations)
        for (old, _, _), known in zip(plans, expected, strict=True):
            check(old == known, "acknowledged upper has changed")
        projected = now()
        cumulative = accumulate(self.cumulative, update.files)
        consumed, files = fold(self.segments, update.files)
        lower = self.layers[consumed:]
        segments = self.segments[consumed:]
        next_slots = self.slots
        group = self.base / "wt"
        previous = None
        with ExitStack() as rollback:
            if files:
                layer = delta_layer(generation, lower, files)
                rollback.callback(detach, layer)
                lower = [layer, *lower]
                segments = [files, *segments]
            sealed = now()
            if update.files:
                prepared = mkdir(generation / "prepared")
                previous = mkdir(generation / "previous")
                mount("--bind", prepared, prepared)
                rollback.callback(retire_group, prepared, self.paths)

                def stage(i):
                    p = self.paths[i]
                    dest = mkdir(prepared / p.name)
                    part = mkdir(generation / p.name)
                    upper = overlay(part, lower, dest)
                    with (dest / ".git").open("xb") as reg:
                        reg.write(self.registrations[i])
                    patch = plans[i][1]
                    apply_patch(dest, patch)
                    verify(dest, update, patch)
                    return upper

                next_slots = parallel(stage, range(len(self.paths)))
                swap_group(rollback, group, prepared, previous)
            else:
                for p, (_, patch, _) in zip(self.paths, plans, strict=True):
                    verify(p, update, patch)
            visible = now()
            indices(self.paths, update, rollback)
            publish()
            rollback.pop_all()
        indexed = now()
        self.cumulative, self.layers, self.slots = cumulative, lower, next_slots
        self.segments = segments
        if previous is not None:
            retire_group(previous, self.paths)
        return dict(
            project=projected - start,
            seal=sealed - projected,
            switch=visible - sealed,
            index=indexed - visible,
            retire=now() - indexed,
            depth=len(lower) - 1,
            compacted=bool(consumed),
            consumed=consumed,
            extents=write_cost(files),
            full_cost=write_cost(cumulative),
            written=len(files),
            paths=len(cumulative),
            rebased=sum(len(p[0]) for p in plans),
            merged=sum(p[2] for p in plans),
        )
