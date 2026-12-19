"""Performance hints for disposable builds. Never used for authorization or cache hits."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from statistics import median
import tempfile
import time

MODES = ("independent", "shared", "shared-casfs")
WINDOW = 9
MIN_SAMPLES = 3
MAX_AGE = 14 * 24 * 3600


def workload_key(args, names, tools):
    """Separate workloads without writing commands, source names or environment values."""
    variables = ("RUSTUP_TOOLCHAIN", "RUSTC", "RUSTC_WRAPPER", "RUSTFLAGS",
                 "CARGO_ENCODED_RUSTFLAGS", "CARGO_INCREMENTAL", "CARGO_BUILD_JOBS",
                 "CARGO_BUILD_TARGET", "CARGO_PROFILE_DEV_DEBUG", "RUSTC_BOOTSTRAP")
    identity = [
        "scorpio-build-cost-v1", args.tree, sorted(set(names)), args.workspaces,
        args.command, args.after, args.artifact, args.read_jobs, tools,
        [os.environ.get(k) for k in variables], list(os.uname()[:3]),
        os.uname().machine, len(os.sched_getaffinity(0)), args.parent.stat().st_dev,
        str(args.casfs_parent) if args.casfs_parent else None,
    ]
    if getattr(args, "verify_jobs", 1) > 1:
        identity.append(["verify_jobs", args.verify_jobs])
    if getattr(args, "batches", 1) > 1:
        identity.append(["batches", args.batches])
    if getattr(args, "metacopy", False):
        identity.append("overlay-metacopy")
    if getattr(args, "tmpfs_upper", None):
        identity.append(["tmpfs", args.tmpfs_upper.stat().st_dev])
    return hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()


def cold_start(workspaces, files, logical_bytes):
    # Conservative defaults for verified build inputs, not whole repository size.
    if workspaces < 4:
        return "independent", "low_concurrency"
    if files < 128 or logical_bytes < 4 * 1024 * 1024:
        return "independent", "small_input"
    return "shared", "large_input"


def summarize(history):
    stats = {}
    for mode in MODES:
        rows = [r for r in history if r[0] == mode][-WINDOW:]
        if rows:
            stats[mode] = dict(samples=len(rows), seconds=median(r[2] for r in rows),
                               output_bytes=median(r[3] for r in rows))
    return stats


def choose(requested, workspaces, stats, casfs):
    """Select before projection. None defers a cold decision until inputs are verified."""
    if requested != "auto":
        return requested, "explicit"
    if workspaces == 1:
        return "independent", "single_workspace"
    ready = {m: r for m, r in stats.items() if r["samples"] >= MIN_SAMPLES}
    if not {"independent", "shared"} <= ready.keys():
        return None, "insufficient_history"
    a, b = ready["independent"], ready["shared"]
    if casfs and "shared-casfs" in ready:
        c = ready["shared-casfs"]
        if c["seconds"] <= 0.95 * min(a["seconds"], b["seconds"]):
            return "shared-casfs", "measured_casfs_gain"
    if b["seconds"] <= 0.95 * a["seconds"]:
        return "shared", "measured_time_gain"
    if (b["seconds"] <= 1.02 * a["seconds"] and a["output_bytes"] > 0
            and b["output_bytes"] <= 0.80 * a["output_bytes"]):
        return "shared", "measured_space_gain"
    return "independent", "no_clear_shared_gain"


def private_dir(folder):
    info = folder.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise ValueError("history needs a private directory owned by the current user")


def read_history(folder, key):
    """Readers see the previous or next complete file, even with concurrent writers."""
    private_dir(folder)
    try:
        fd = os.open(folder / (key + ".json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid performance history file")
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("oversized performance history")
    rows = json.loads(data)
    if not isinstance(rows, list) or len(rows) > WINDOW * len(MODES):
        raise ValueError("invalid performance history")
    now = time.time()
    valid = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            continue
        mode, timestamp, seconds, size = row
        if (mode in MODES and type(timestamp) is int and 0 <= now - timestamp <= MAX_AGE
                and type(seconds) in (int, float) and 0 < seconds < MAX_AGE
                and type(size) is int and 0 <= size < 2**64):
            valid.append(row)
    return valid


def record(folder, result):
    """Merge one successful batch under a short lock. Never lock through a build."""
    private_dir(folder)
    key = result["policy_key"]
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(folder / ".lock", flags, 0o600), "r+b") as guard:
        if not stat.S_ISREG(os.fstat(guard.fileno()).st_mode):
            raise ValueError("invalid history lock")
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rows = read_history(folder, key)
        rows.append([result["strategy"], int(time.time()), result["total_s"],
                     result["output_bytes"]])
        keep = []
        for mode in MODES:
            keep.extend([r for r in rows if r[0] == mode][-WINDOW:])
        with tempfile.TemporaryDirectory(dir=folder) as scratch:
            pending = Path(scratch) / "result"
            pending.write_text(json.dumps(keep, allow_nan=False))
            os.replace(pending, folder / (key + ".json"))
