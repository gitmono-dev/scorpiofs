"""Spend a bounded scratch budget on hot, compiler-identified incremental states.

Only for an exclusive, disposable Cargo target in a private mount namespace.
A cache is never shared writable across producers. The old generation stays on
disk until a verified checkpoint atomically replaces it at a quiescent barrier.
"""

from collections import Counter
import ctypes
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import tempfile
import time

MIB = 2**20


def require(flag, message):
    if not flag:
        raise ValueError(message)


def reserve(slot):
    # Prior, current and in-progress rustc sessions plus small-file slack.
    return 4 * slot.size + 8 * MIB


def admit(available, prior, slots):
    """Only repeated invalidations can move state. No trace look-ahead."""
    ranked = []
    for name, item in slots.items():
        if prior.get(name, 0) < 1 or item.query < 8 * MIB:
            continue
        price = reserve(item)
        score = min(prior[name], 8) * item.query * 1000000 // price
        ranked.append((score, item.query, name, price))
    result = []
    for _, _, name, price in sorted(ranked, reverse=True):
        if price <= available:
            available -= price
            result.append(name)
    return result


def inventory(path):
    """Refuse non-files and nested mounts, including symlinked generations."""
    result = {}
    require(path.is_dir() and path.resolve(strict=True) == path, "private directory required")
    for child in path.rglob("*"):
        meta = child.lstat()
        if stat.S_ISDIR(meta.st_mode):
            require(not child.is_mount(), "unexpected mount")
            continue
        require(
            stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid(),
            "non-regular cache input",
        )
        result[child.relative_to(path)] = (meta.st_size, meta.st_mtime_ns)
    return result


def checked_copy(src, dst, compare):
    before = inventory(src)
    require(not dst.exists() and not dst.is_symlink(), "unexpected destination")
    sp.run(["/usr/bin/cp", "-a", "--", src, dst], check=True, env={})
    require(inventory(dst) == before, "incomplete incremental checkpoint")
    if compare:
        for p in before:
            with (src / p).open("rb") as a, (dst / p).open("rb") as b:
                while True:
                    left = a.read(MIB)
                    require(left == b.read(MIB), "checkpoint data changed")
                    if not left:
                        break
    require(inventory(src) == before, "incremental session changed")
    return sum(v[0] for v in before.values())


def _syscall(name, *args):
    if os.environ.get("SCORPIO_STAGE1_GENERATIONS") and name in ("mount", "umount2"):
        import stage1_scratch

        path = Path(os.fsdecode(args[0]))
        if name == "mount" and args[2:] == (None, 4096, None):
            return stage1_scratch.bind(path, Path(os.fsdecode(args[1])))
        if name == "umount2" and args[1:] == (0,):
            return stage1_scratch.unmount(path)
        raise ValueError("unsupported scratch mount")
    func = getattr(ctypes.CDLL(None, use_errno=True), name)
    if func(*args):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def exchange(a, b):
    require(
        a.parent == b.parent
        and a != b
        and all(
            p.resolve(strict=True) == p and p.is_dir() and not p.is_mount() for p in (a, b)
        ),
        "not quiescent sibling checkpoints",
    )
    _syscall("renameat2", -100, os.fsencode(a), -100, os.fsencode(b), 2)


def available_memory():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    return 0


class Window:
    def __init__(self, inc, work, mib, parent):
        require(
            256 <= mib <= 2048
            and os.geteuid() != 0
            and parent
            and os.readlink("/proc/self/ns/mnt") != parent
            and not any(
                " shared:" in s.partition(" - ")[0]
                for s in Path("/proc/self/mountinfo").read_text().splitlines()
            ),
            "private user/mount namespace required",
        )
        require(
            work.resolve() == work
            and not work.stat().st_mode & 0o077
            and inc.resolve() == inc
            and inc.name == "incremental"
            and inc.parent.name == "release"
            and (inc.parents[2] / "CACHEDIR.TAG").is_file(),
            "isolated Cargo target required",
        )
        self.root = work / "query-state"
        self.root.mkdir(mode=0o700)
        self.inc = inc
        self.counts = Counter()
        self.live = {}
        self.serial = 0
        if os.environ.get("SCORPIO_STAGE1_GENERATIONS"):
            from stage1_scratch import tmpfs

            tmpfs(self.root, mib)
        else:
            sp.run(
                [
                    "/usr/bin/mount",
                    "-t",
                    "tmpfs",
                    "-o",
                    f"size={mib}M,nodev,nosuid,noexec,mode=0700",
                    "tmpfs",
                    self.root,
                ],
                check=True,
            )
        require(
            self.root.is_mount() and shutil.disk_usage(self.root).total <= mib * MIB,
            "unexpected tmpfs",
        )
        self.limit = mib * MIB

    def checkpoint(self):
        amount = 0
        closed = []
        for name in list(self.live):
            slot, dest, prior_id = self.live[name]
            target = slot.path
            require(
                target.parent == self.inc and target.is_mount() and target.samefile(dest),
                "lost hot state",
            )
            folder = Path(tempfile.mkdtemp(prefix=".scorpio-", dir=self.inc))
            # cp creates this non-existent sibling. On failure the disk seed
            # is still intact. The harness owns the lifetime of all backups.
            folder.rmdir()
            amount += checked_copy(dest, folder, True)
            _syscall("umount2", os.fsencode(target), 0)
            require(target.stat().st_ino == prior_id, "seed replaced during checkpoint")
            exchange(target, folder)
            require(
                dest.parent == self.root and dest.resolve() == dest and not dest.is_mount(),
                "unexpected scratch location",
            )
            shutil.rmtree(dest)
            del self.live[name]
            closed.append(name)
        return amount, closed

    def begin(self, index):
        start = time.monotonic_ns()
        used = shutil.disk_usage(self.root).used
        memory = available_memory()
        moved = []
        copied = 0
        size = 0
        flushed = []
        if used * 4 >= 3 * self.limit or memory < 1200 * MIB:
            size, flushed = self.checkpoint()
        elif memory >= 2 * self.limit:
            spare = self.limit - sum(reserve(x[0]) for x in self.live.values())
            possible = {k: v for k, v in index.before.items() if k not in self.live}
            for name in admit(spare, self.counts, possible):
                slot = index.before[name]
                require(
                    slot.path.parent == self.inc and not slot.path.is_mount(),
                    "nonlocal session",
                )
                if sum(n for n, _ in inventory(slot.path).values()) > reserve(slot) * 2 // 3:
                    continue
                dest = self.root / slot.path.name
                copied += checked_copy(slot.path, dest, False)
                old = slot.path.stat().st_ino
                _syscall("mount", os.fsencode(dest), os.fsencode(slot.path), None, 4096, None)
                require(slot.path.samefile(dest), "failed binding")
                self.live[name] = (slot, dest, old)
                moved.append(name)
            # A migration changes inode numbers. Count only intraround reuse.
            if moved:
                index.before.update(index.current(moved))
        return dict(
            copied=copied,
            moved=moved,
            resident=sorted(self.live),
            used=used,
            flushed=flushed,
            checkpoint=size,
            setup_ns=time.monotonic_ns() - start,
        )

    def end(self, result, dirty, last):
        self.counts.update(set(dirty))
        result["after"] = shutil.disk_usage(self.root).used
        if last:
            start = time.monotonic_ns()
            size, closed = self.checkpoint()
            result["checkpoint"] += size
            result["flushed"].extend(closed)
            _syscall("umount2", os.fsencode(self.root), 0)
            self.root.rmdir()
            result["close_ns"] = time.monotonic_ns() - start
