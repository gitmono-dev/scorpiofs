"""A bounded output area for one local batch. It never holds the action cache.

All publications still use the ordinary Buck2 action inputs and driver digest.
Only the latest verified library is carried out of the private mount. Retaining
each historical shared object requires the normal durable output layout.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import tempfile
import time

from stage1_action import file_identity
from stage1_window import MIB, _syscall, available_memory, require

ISOLATION = "scorpio-live"


def export(src, dest, expected):
    """Copy out of RAM and verify from disk before publishing a new directory."""
    require(src.name.endswith(".so") and not src.is_symlink(), "ordinary driver required")
    require(
        dest.parent.resolve(strict=True) == dest.parent
        and not dest.exists()
        and not dest.is_symlink(),
        "driver export would replace existing data",
    )
    before = file_identity(src)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        next_dir = Path(tmp) / "driver"
        next_dir.mkdir(mode=0o700)
        path = next_dir / src.name
        with src.open("rb") as inp, path.open("xb") as out:
            shutil.copyfileobj(inp, out, length=MIB)
            os.fchmod(out.fileno(), 0o444)
            os.fsync(out.fileno())
        with path.open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == expected, "export mismatch")
        require(before == file_identity(src), "live driver changed")
        # Linux RENAME_NOREPLACE, on the same filesystem.
        _syscall("renameat2", -100, os.fsencode(next_dir), -100, os.fsencode(dest), 1)
        return (dest / src.name).stat().st_size


def target(work):
    root = work / "cell" / "buck-out"
    info = work.lstat()
    require(
        root.resolve(strict=True) == root
        and root.is_dir()
        and stat.S_ISDIR(info.st_mode)
        and not info.st_mode & 0o077
        and info.st_uid == root.stat().st_uid == os.geteuid(),
        "exclusive work directory required",
    )
    return root / ISOLATION


class LiveDriver:
    def __init__(self, work, mib, parent):
        require(
            1280 <= mib <= 2048
            and os.geteuid()
            and parent
            and os.readlink("/proc/self/ns/mnt") != parent
            and not any(
                " shared:" in s.partition(" - ")[0]
                for s in Path("/proc/self/mountinfo").read_text().splitlines()
            ),
            "isolated, private mount namespace required",
        )
        require(available_memory() >= 2 * mib * MIB, "not enough headroom for live outputs")
        self.root = target(work)
        self.work = work
        self.limit = mib * MIB
        self.path = None
        self.root.mkdir(mode=0o700)
        try:
            self._attach(mib)
        except BaseException:
            if self.root.is_mount():
                _syscall("umount2", os.fsencode(self.root), 0)
            self.root.rmdir()
            raise

    def _attach(self, mib):
        if os.environ.get("SCORPIO_STAGE1_GENERATIONS"):
            from stage1_scratch import tmpfs

            tmpfs(self.root, mib, execute=True)
        else:
            sp.run(
                [
                    "/usr/bin/mount",
                    "-t",
                    "tmpfs",
                    "-o",
                    f"size={mib}M,nodev,nosuid,mode=0700",
                    "tmpfs",
                    self.root,
                ],
                check=True,
                env={},
            )
        self.device = self.root.stat().st_dev
        require(
            self.root.is_mount() and shutil.disk_usage(self.root).total <= self.limit,
            "unbounded driver output",
        )

        self.pool = ThreadPoolExecutor(max_workers=1)

    def start(self, index, changed, window):
        # Git can move to the current source tree while the previous compiler
        # output is inspected. Only the latter is touched by the worker.
        def begin():
            index.begin(changed)
            return window.begin(index) if window is not None else {}

        return self.pool.submit(begin)

    def complete(self, lib, expected, last):
        begin = time.monotonic_ns()
        path = lib.resolve(strict=True)
        require(
            path.is_relative_to(self.root)
            and path.stat().st_dev == self.device
            and path.stat().st_size * 2 <= self.limit
            and self.root.is_mount(),
            "driver outside private output budget",
        )
        require(self.path is None or self.path == path, "content-derived output path")
        self.path = path
        used = shutil.disk_usage(self.root).used
        checkpoint = export(path, self.work / "driver", expected) if last else 0
        return dict(
            used=used,
            limit=self.limit,
            exported=checkpoint,
            elapsed_ns=time.monotonic_ns() - begin,
        )

    def close(self):
        self.pool.shutdown(wait=True)
        require(
            self.root.is_mount() and self.root.stat().st_dev == self.device,
            "lost private output mount",
        )
        _syscall("umount2", os.fsencode(self.root), 0)
        self.root.rmdir()
