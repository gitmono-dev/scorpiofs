#!/usr/bin/env python3
"""Local, opt-in single-flight for trusted, deterministic, single-output actions."""
import argparse
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def key(value):
    return hashlib.sha256(encode(value)).hexdigest()


def regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"expected regular file: {path}")
    return info


def digest(path):
    regular(path)
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def private(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise ValueError(f"expected a private action directory: {path}")
    return path


def copy_out(src, dest, sha, mode):
    """Verify the actual bytes delivered. Never lend a writable cache inode."""
    regular(src)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        pending = Path(folder) / "output"
        shutil.copyfile(src, pending)
        if digest(pending) != sha:
            raise ValueError("action object failed verification")
        pending.chmod(mode)
        pending.replace(dest)


def inspect_output(path):
    st = regular(path)
    if st.st_nlink != 1:
        raise ValueError("expected independent action output")
    return digest(path), 0o755 if st.st_mode & 0o111 else 0o644


def record(action, sha, mode):
    return dict(action=action, sha256=sha, mode=mode,
                checksum=key([action, sha, mode]))


def read_entry(slot, objects, dest):
    path = slot / "entry"
    if regular(path).st_size > 1024:
        raise ValueError("oversized action manifest")
    entry = json.loads(path.read_bytes())
    sha, mode = entry["sha256"], entry["mode"]
    if (not re.fullmatch("[a-f0-9]{64}", sha) or mode not in (0o755, 0o644)
            or entry != record(slot.name, sha, mode)):
        raise ValueError("invalid action manifest")
    copy_out(objects / sha, dest, sha, mode)
    return sha


def publish(slot, objects, result, sha, mode):
    # The CAS and manifest are in one private filesystem. An interrupted
    # writer may leave an orphan blob, never a reference to partial data.
    with tempfile.TemporaryDirectory(dir=slot) as folder:
        tmp = Path(folder)
        blob = tmp / "blob"
        shutil.copyfile(result, blob)
        if digest(blob) != sha:
            raise ValueError("output changed during publication")
        blob.chmod(0o400)
        try:
            os.link(blob, objects / sha)
        except FileExistsError:
            if digest(objects / sha) != sha:
                raise ValueError("invalid existing action object")
        entry = tmp / "entry"
        entry.write_bytes(encode(record(slot.name, sha, mode)))
        entry.chmod(0o400)
        entry.rename(slot / "entry")


def acquire(slot, objects, dest, build):
    start = time.monotonic()
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    waited = False
    try:
        while not os.path.lexists(slot / "entry"):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                waited = True
                # Successful followers read concurrently. Retry leader
                # election if the previous writer died without publishing.
                fcntl.flock(fd, fcntl.LOCK_SH)
                fcntl.flock(fd, fcntl.LOCK_UN)
                continue
            if not os.path.lexists(slot / "entry"):
                delay = time.monotonic() - start
                result, sha, mode = build()
                publish(slot, objects, result, sha, mode)
                copy_out(result, dest, sha, mode)
                return "executed", sha, delay
            break
        delay = time.monotonic() - start
        return "joined" if waited else "hit", read_entry(slot, objects, dest), delay
    finally:
        os.close(fd)


# One action per process. POSIX range locks vanish on process exit. Addresses
# only coordinate requests; the full digest is always used to read an object.
_PRIVATE_AFTER = 16


def history(fd, reused=None):
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        raw = os.pread(fd, 1, 0)
        misses = raw[0] if raw and raw[0] <= _PRIVATE_AFTER else 0
        if reused is not None:
            new = 0 if reused else min(_PRIVATE_AFTER, misses + 1)
            if new != misses:
                os.pwrite(fd, bytes([new]), 0)
        return misses >= _PRIVATE_AFTER
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


class SmallActions:
    """One scope-local WAL for admitted tiny binaries and their receipts.

    Keep one connection for the session, so a wave of concurrent compilers
    appends to the same log instead of checkpointing after each publication.
    Larger objects and legacy hits still use the regular object store.
    """
    limit = 64 << 10

    def __init__(self, root, *, hot=None):
        self.root = root
        self.hot = hot
        self.commit_rows = 0
        self.db = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.db is not None:
            self.db.close()

    def connect(self):
        if self.db is not None:
            return self.db
        import sqlite3

        path = self.root / "small-v1.db"
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Changing journal mode races other first-time openers.
            fcntl.flock(fd, fcntl.LOCK_EX)
            if os.path.lexists(path):
                st = regular(path)
                if st.st_uid != os.geteuid() or st.st_nlink != 1:
                    raise ValueError("expected a private action database")
            db = sqlite3.connect(path, timeout=30)
            try:
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise ValueError("small action cache requires local WAL support")
                db.execute("PRAGMA synchronous=NORMAL")
                if self.hot is not None:
                    # Delay automatic checkpoints during concurrent bursts.
                    # The final close still checkpoints a quiescent session.
                    db.execute("PRAGMA wal_autocheckpoint=4096")
                db.execute("CREATE TABLE IF NOT EXISTS outputs ("
                           "id TEXT PRIMARY KEY, manifest BLOB NOT NULL, data BLOB NOT NULL"
                           ") WITHOUT ROWID")
                self.db = db
            except BaseException:
                db.close()
                raise
        finally:
            os.close(fd)
        return self.db

    def read(self, action, dest):
        row = self.connect().execute(
            "SELECT manifest, data FROM outputs WHERE id=?", (action,)).fetchone()
        if row is None:
            return None
        raw, data = row
        sha = hashlib.sha256(data).hexdigest()
        mode = json.loads(raw)["mode"]
        if (len(data) > self.limit or mode not in (0o644, 0o755)
                or raw != encode(record(action, sha, mode))):
            raise ValueError("invalid packed action")
        with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
            pending = Path(folder) / "output"
            pending.write_bytes(data)
            pending.chmod(mode)
            pending.replace(dest)
        return sha

    def put(self, action, result, sha, mode):
        if regular(result).st_size > self.limit:
            return False
        with result.open("rb") as src:
            data = src.read(self.limit + 1)
        if len(data) > self.limit or hashlib.sha256(data).hexdigest() != sha:
            raise ValueError("output changed during packing")
        row = (action, encode(record(action, sha, mode)), data)
        self.commit_rows = 0
        if self.hot is not None:
            try:
                return self._group(row)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                # A full tmpfs must not prevent direct WAL publication.
        self._commit([row])
        return True

    def _commit(self, rows):
        with self.connect() as db:
            db.executemany("INSERT INTO outputs VALUES(?, ?, ?)", rows)
        self.commit_rows = len(rows)

    def _peer(self, path):
        # Pending entries are visible only after the atomic rename. A crashed
        # publisher drops its lock, so the next leader discards the orphan.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_nlink != 1 or st.st_size > self.limit + 1024):
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raw, sep, data = os.pread(fd, st.st_size, 0).partition(b"\n")
            else:
                path.unlink(missing_ok=True)
                return None
        finally:
            os.close(fd)
        if not sep or len(data) > self.limit:
            return None
        ident = path.name[:64]
        sha = hashlib.sha256(data).hexdigest()
        if any(raw == encode(record(ident, sha, mode)) for mode in (0o644, 0o755)):
            return ident, raw, data
        return None

    def _group(self, row):
        # The caller still owns the per-action gate. A peer only publishes
        # verified bytes, never its own output path or a writable inode.
        if not re.fullmatch(r"[a-f0-9]{64}", row[0]):
            raise ValueError("invalid small action id")
        stat_root = self.root.stat()
        identity = key(["small-wal-v1", str(self.root.resolve()), stat_root.st_dev, stat_root.st_ino])
        queue = private(private(self.hot) / ("wal-" + identity), True)
        lock = os.open(queue, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with tempfile.NamedTemporaryFile(dir=queue, delete=False) as f:
                pending = Path(f.name)
                try:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    f.write(row[1] + b"\n" + row[2])
                    f.flush()
                    ready = queue / (row[0] + "." + pending.name + ".ready")
                    pending.rename(ready)
                    pending = ready
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    db = self.connect()
                    found = db.execute("SELECT manifest, data FROM outputs WHERE id=?",
                                       (row[0],)).fetchone()
                    if found is not None:
                        if found != row[1:]:
                            raise ValueError("conflicting grouped action")
                        return True
                    # Bound both the extra latency and the leader's payload.
                    time.sleep(0.012)
                    rows = [row]
                    files = []
                    for path in queue.glob("*.ready"):
                        if path == pending or not re.fullmatch(r"[a-f0-9]{64}\.tmp\w+\.ready", path.name):
                            continue
                        peer = self._peer(path)
                        # A previous leader can die after COMMIT but before
                        # cleaning up. The publisher will check its own row.
                        if peer and not db.execute("SELECT 1 FROM outputs WHERE id=?",
                                                   (peer[0],)).fetchone():
                            rows.append(peer)
                            files.append(path)
                            if len(rows) == 64:
                                break
                    self._commit(rows)
                    # No acknowledgement is inferred from a missing file.
                    # Each waiting owner verifies its exact committed row.
                    for path in files:
                        path.unlink(missing_ok=True)
                    return True
                finally:
                    pending.unlink(missing_ok=True)
        finally:
            os.close(lock)


def adaptive(root, action, family, dest, build, *, small=None):
    """After a streak of unique builds, admit only results with a waiter."""
    actions = private(root / "actions", True)
    slot = actions / action
    objects = private(root / "objects", True)
    traffic = private(root / "traffic", True)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    hint = os.open(traffic / family, flags, 0o600)
    try:
        info = os.fstat(hint)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ValueError("expected an independent hint file")
        gate = os.open(traffic / "active", flags, 0o600)
        try:
            start = time.monotonic()
            offset = 2 * int(action[:15], 16)
            joined = False
            try:
                fcntl.lockf(gate, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
            except BlockingIOError:
                # Announce interest while waiting. The private producer
                # promotes the result if another process is waiting.
                joined = True
                fcntl.lockf(gate, fcntl.LOCK_SH, 1, offset + 1)
                fcntl.lockf(gate, fcntl.LOCK_EX, 1, offset)
                fcntl.lockf(gate, fcntl.LOCK_UN, 1, offset + 1)
            wait = time.monotonic() - start
            if os.path.lexists(slot):
                private(slot)
                if os.path.lexists(slot / "entry"):
                    fcntl.lockf(gate, fcntl.LOCK_UN, 1, offset)
                    sha = read_entry(slot, objects, dest)
                    history(hint, True)
                    return "joined" if joined else "hit", sha, wait

            if small is not None:
                sha = small.read(action, dest)
                if sha is not None:
                    history(hint, True)
                    return "joined" if joined else "hit", sha, wait

            if history(hint) and not joined and not slot.exists():
                result, sha, mode = build()
                try:
                    fcntl.lockf(gate, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset + 1)
                except BlockingIOError:
                    # Publish through the normal immutable path. The same
                    # process must not execute this command twice.
                    built = result, sha, mode

                    def completed():
                        return built

                    build = completed
                else:
                    # Work is already under dest.parent. No shared inode,
                    # extra copy, object, manifest, or per-action directory.
                    result.chmod(mode)
                    result.replace(dest)
                    return "private", sha, wait

            if small is not None and not os.path.lexists(slot):
                # The per-action gate stays locked through the transaction.
                built = build()
                result, sha, mode = built
                if small.put(action, result, sha, mode):
                    copy_out(result, dest, sha, mode)
                    history(hint, joined)
                    return "executed", sha, wait

                def completed_large():
                    return built

                build = completed_large
            status, sha, delay = acquire(private(slot, True), objects, dest, build)
            history(hint, status != "executed" or joined)
            return status, sha, wait + delay
        finally:
            os.close(gate)
    finally:
        os.close(hint)


def prepare(inputs, work):
    files = {}
    for logical, source in inputs:
        if (any(p in ("", ".", "..") for p in logical.split("/"))
                or logical in files or logical.split("/")[0] == "out"):
            raise ValueError("expected distinct relative file names outside out")
        src, dest = Path(source), work / logical
        st = regular(src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        mode = 0o555 if st.st_mode & 0o111 else 0o444
        dest.chmod(mode)
        os.utime(dest, ns=(0, 0))
        files[logical] = [digest(dest), mode]
    return files


def run(args):
    start = time.monotonic()
    if not args.tool.is_absolute() or not args.output.parent.is_dir():
        raise ValueError("expected absolute tool and existing output parent")
    tool = args.tool.resolve(strict=True)
    if args.adaptive and (not args.cache or not args.family):
        raise ValueError("adaptive policy requires a cache and target family")
    if args.cache and (not args.scope or not args.platform or not args.cache.is_absolute()):
        raise ValueError("sharing requires absolute cache, scope and platform")
    if args.cache and any(p and p.resolve().is_relative_to(args.cache.resolve())
                          for p in (args.output, args.receipt)):
        raise ValueError("outputs must be outside the action cache")
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC"}
    for name, value in args.env:
        if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("invalid environment variable name")
        env[name] = value
    with tempfile.TemporaryDirectory(dir=args.output.parent) as directory:
        work = Path(directory).resolve()
        files = prepare(args.input, work)
        tool_sha = digest(tool)
        action = key(["scorpio-local-action-v1", args.scope, args.platform,
                      list(os.uname()), os.geteuid(), os.getegid(), str(args.tool),
                      str(tool), tool_sha, args.argv, env, files])

        def build():
            # The ephemeral Buck isolation and staging paths must not
            # survive in compiler metadata. Only expand the explicit
            # remapping option, never arbitrary command arguments.
            argv = [a.replace("{work}", str(work), 1)
                    if a.startswith("--remap-path-prefix={work}=") else a
                    for a in args.argv]
            subprocess.run([args.tool, *argv], cwd=work, env=env,
                           check=True, stdin=subprocess.DEVNULL, umask=0o022)
            if args.tool.resolve(strict=True) != tool or digest(tool) != tool_sha:
                raise ValueError("tool changed while executing")
            result = work / "out"
            return result, *inspect_output(result)

        if args.cache:
            root = private(private(args.cache) / key(args.scope), True)
            if args.adaptive:
                family = key([args.platform, args.family, str(tool), tool_sha, sorted(files)])
                status, sha, wait = adaptive(root, action, family, args.output, build)
            else:
                objects = private(root / "objects", True)
                slot = private(private(root / "actions", True) / action, True)
                status, sha, wait = acquire(slot, objects, args.output, build)
        else:
            result, sha, mode = build()
            copy_out(result, args.output, sha, mode)
            status, wait = "bypass", 0
        return dict(action=action, sha256=sha, status=status, wait_s=wait,
                    elapsed_s=time.monotonic() - start)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tool", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--receipt", type=Path)
    p.add_argument("--input", nargs=2, action="append", default=[])
    p.add_argument("--env", nargs=2, action="append", default=[])
    p.add_argument("--cache", type=Path)
    p.add_argument("--adaptive", action="store_true")
    p.add_argument("--family")
    p.add_argument("--scope")
    p.add_argument("--platform")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.argv[:1] == ["--"]:
        args.argv.pop(0)
    info = run(args)
    if args.receipt:
        args.receipt.write_bytes(encode(info))
    else:
        print(json.dumps(info))


if __name__ == "__main__":
    main()
