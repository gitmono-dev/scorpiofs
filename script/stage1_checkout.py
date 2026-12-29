"""Opt-in split Git indices over fully checked-out linked worktrees.

The owner supplies detached scratch worktrees. Never share a writable index
or update repository config. Git handles the immutable sharedindex files,
index.lock, and expiry. Only turn this on in a fixture the caller owns.
"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import subprocess


def check(ok, message):
    if not ok:
        raise ValueError(message)


def command(path, *args):
    return subprocess.check_output(
        ["git", "-c", "core.preloadindex=false", *args], cwd=path, text=True
    ).strip()


def _valid_file(path):
    metadata = path.lstat()
    check(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_size > 0
        and metadata.st_uid == os.geteuid(),
        "invalid worktree index",
    )
    return metadata.st_size


def parallel(fn, items):
    with ThreadPoolExecutor(min(len(items), 6)) as pool:
        return list(pool.map(fn, items))


class IndexLayout:
    """Observe private and shared Git bytes independently of device traffic."""

    def __init__(self, paths, mode, *, first):
        check(mode in ("full", "split"), "invalid Git index mode")
        check(
            not {"GIT_DIR", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_WORK_TREE"}.intersection(
                os.environ
            ),
            "refusing Git environment overrides",
        )
        self.split = mode == "split"
        self.paths = tuple(Path(p) for p in paths)

        def inspect(p):
            check(
                p.resolve(strict=True) == p
                and not (p / ".git").is_symlink()
                and (p / ".git").is_file()
                and command(p, "rev-parse", "--show-toplevel") == str(p),
                "linked worktrees required",
            )
            check(
                command(p, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD",
                "only detached checkouts supported",
            )
            root = Path(command(p, "rev-parse", "--absolute-git-dir"))
            check(
                root.resolve(strict=True) == root
                and (root / "gitdir").read_text().strip() == str(p / ".git"),
                "invalid Git worktree registration",
            )
            _valid_file(root / "index")
            old = command(p, "rev-parse", "--shared-index-path")
            check(bool(old) == (self.split and not first), "unexpected initial index format")
            return root

        self.dirs = parallel(inspect, self.paths)
        check(len(set(self.dirs)) == len(self.paths), "shared mutable Git index")

    def initialize(self):
        if self.split:
            parallel(lambda p: command(p, "update-index", "--split-index"), self.paths)
        self.verify()

    def verify(self):
        def inspect(pair):
            p, base = pair
            name = command(p, "rev-parse", "--shared-index-path")
            check(bool(name) == self.split, "unexpected index transition")
            if name:
                shared = Path(os.path.abspath(p / name))
                check(
                    shared.resolve(strict=True) == shared
                    and shared.parent == base
                    and shared.name.startswith("sharedindex."),
                    "unexpected shared index",
                )
                _valid_file(shared)

        parallel(inspect, list(zip(self.paths, self.dirs, strict=True)))

    def measure(self):
        changed = sum(_valid_file(base / "index") for base in self.dirs)
        tables = [
            p
            for base in self.dirs
            for p in base.glob("sharedindex.*")
            if not p.name.endswith(".lock")
        ]
        return dict(
            mode="split" if self.split else "full",
            index=changed,
            shared=sum(_valid_file(p) for p in tables),
            files=len(tables),
            worktrees=len(self.dirs),
        )
