"""Mounts for the opt-in generation replay in a disposable private VM.

The publisher, Buck2 and the scratch volumes have to share one mount
namespace. Keep the ordinary user-namespace path unchanged in other runs.
All callers must already have verified their seed and scratch roots.
"""

import os
from pathlib import Path
import subprocess

from worktree_generation import check_isolated, mount, mounted


def validate(*paths):
    lab = Path.cwd() / "lab"
    check_isolated(lab / "layout")
    if (
        os.environ["SCORPIO_STAGE1_GENERATIONS"] not in ("erofs", "layerfs")
        or not (lab / "layout/active.json").is_file()
        or not (lab / "layout/transport.json").is_file()
    ):
        raise ValueError("no managed source cohort")
    for path in paths:
        if (
            path.resolve(strict=True) != path
            or path.stat().st_uid != os.getuid()
            or not (path.is_file() or path.is_dir())
        ):
            raise ValueError("unexpected scratch target")


def tmpfs(path, mib, *, execute=False):
    validate(path)
    if mounted(path) or not 256 <= mib <= 2048:
        raise ValueError("existing or unbounded scratch")
    options = f"size={mib}M,nodev,nosuid,mode=0700,uid={os.getuid()},gid={os.getgid()}"
    if not execute:
        options += ",noexec"
    mount("-t", "tmpfs", "-o", options, "tmpfs", path)


def bind(old, new):
    validate(old, new)
    if mounted(new):
        raise ValueError("overlapping scratch")
    mount("--bind", old, new)


def unmount(path):
    validate(path)
    if not mounted(path):
        raise ValueError("lost scratch")
    subprocess.run(["sudo", "-n", "/usr/bin/umount", "-i", path], check=True, env={})
