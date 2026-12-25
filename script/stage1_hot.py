"""Bound the memory used by the selected incremental caches in a disposable VM."""

import os
from pathlib import Path
import shutil
from stage1_units import hot_candidates


def stage(inc, order, work, budget_mib):
    # The caller supplies a private, size-limited tmpfs, never the entire /dev/shm.
    root = Path(os.environ["SCORPIO_HOT_ROOT"])
    if (
        not root.is_absolute()
        or root.resolve() != root
        or root.stat().st_uid != os.geteuid()
        or root.stat().st_mode & 0o077
    ):
        raise ValueError("expected a private tmpfs")
    if any(root.iterdir()):
        raise ValueError("expected an empty hot root")
    limit = budget_mib * 1024**2
    if limit <= 0 or limit > shutil.disk_usage(root).free // 2:
        raise ValueError("insufficient space for a second generation")
    selected = []
    try:
        for d in hot_candidates(order, inc, limit):
            target = root / d.name
            if any(p.is_symlink() for p in d.rglob("*")):
                raise ValueError("unexpected incremental symlink")
            shutil.copytree(d, target)
            saved = work / ("seed-" + d.name)
            if saved.exists():
                raise FileExistsError(saved)
            d.rename(saved)
            selected.append(d)
            d.symlink_to(target)
    except BaseException:
        restore(selected, work)
        raise
    return selected


def restore(paths, work):
    # This directory belongs to one replay. Revert to the seed only after
    # the last round, when there will be no more reads of this Cargo target.
    root = Path(os.environ["SCORPIO_HOT_ROOT"])
    for d in paths:
        if d.is_symlink():
            if d.readlink() != root / d.name:
                raise ValueError("unexpected hot cache link")
            d.unlink()
        (work / ("seed-" + d.name)).rename(d)


def link_scratch(release, lib, work, limit_mib=1400):
    """Stage just the Cargo driver link in RAM in a throwaway build namespace.

    Caller owns the whole seed exclusively and must discard it after exit.
    The previous release remains visible via a private bind, so other Cargo
    units keep their inode identities. Publish only the checked Buck2 copy.
    """
    import ctypes
    import subprocess

    if (
        os.geteuid() == 0
        or os.readlink("/proc/self/ns/mnt") == os.environ["SCORPIO_PARENT_MNT"]
        or any(
            " shared:" in s.partition(" - ")[0]
            for s in Path("/proc/self/mountinfo").read_text().splitlines()
        )
    ):
        raise ValueError("need an isolated, private mount namespace")
    if (
        release.resolve(strict=True) != release
        or release.name != "release"
        or not (release.parents[1] / "CACHEDIR.TAG").is_file()
        or not 512 <= limit_mib <= 2048
        or not lib.is_relative_to(release / "build/rustc_driver")
        or lib.resolve(strict=True) != lib
        or not lib.is_file()
        or not lib.samefile(release / "librustc_driver.so")
        or lib.stat().st_size * 3 > limit_mib * 1024**2
    ):
        raise ValueError("expected a disposable Cargo seed with one linked driver")
    bind = ctypes.CDLL(None, use_errno=True).mount
    bind.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    bind.restype = ctypes.c_int

    def keep(old, new):
        if old.is_symlink():
            raise ValueError("unexpected seed link")
        if old.is_dir():
            new.mkdir()
        elif old.is_file():
            new.touch(exist_ok=False)
        else:
            raise ValueError("unexpected seed type")
        if os.environ.get("SCORPIO_STAGE1_GENERATIONS"):
            import stage1_scratch

            stage1_scratch.bind(old, new)
        elif bind(os.fsencode(old), os.fsencode(new), None, 4096, None):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(new))

    cold = work / "disk-release"
    keep(release, cold)
    if os.environ.get("SCORPIO_STAGE1_GENERATIONS"):
        from stage1_scratch import tmpfs

        tmpfs(release, limit_mib, execute=True)
    else:
        subprocess.run(
            [
                "/usr/bin/mount",
                "-t",
                "tmpfs",
                "-o",
                f"size={limit_mib}M,mode=0700,nodev,nosuid",
                "tmpfs",
                release,
            ],
            check=True,
        )
    for p in cold.iterdir():
        if p.name in ("build", "librustc_driver.so"):
            continue
        if p.is_dir() or p.name.endswith("-lock"):
            keep(p, release / p.name)
        elif p.is_file() and not p.is_symlink():
            shutil.copy2(p, release / p.name)
        else:
            raise ValueError("unexpected top-level entry")
    (release / "build").mkdir()
    active = lib.relative_to(release).parts[2]
    for p in (cold / "build").iterdir():
        dest = release / "build" / p.name
        if p.name != "rustc_driver":
            keep(p, dest)
            continue
        dest.mkdir()
        for gen in p.iterdir():
            if gen.name != active:
                keep(gen, dest / gen.name)
                continue
            if gen.is_symlink() or any(x.is_symlink() for x in gen.rglob("*")):
                raise ValueError("unexpected link in driver tree")
            shutil.copytree(gen, dest / gen.name, copy_function=shutil.copy2)
    os.link(lib, release / "librustc_driver.so")
