"""Per-batch read leases and bounded idle retention for shared tmpfs crates.

The persistent slot outlives every incarnation of the hot copy. Its lease
directory is intentionally separate from the publisher/checkpoint lock.
"""
from contextlib import contextmanager, ExitStack
import errno
import fcntl
import json
import os
import re
import tempfile

import build_action as action
import crate_chunks as chunks


@contextmanager
def _lock(folder, flags):
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, flags)
        yield fd
    finally:
        os.close(fd)


class HotPool:
    """One owner per session. Multiple processes can use the same pool."""

    def __init__(self, root, hot, context, keep):
        if type(keep) is not int or keep < 0:
            raise ValueError("expected a nonnegative hot crate count")
        self.context = context
        self.keep = keep
        self.slots = action.private(root / "crates", True)
        # Older clients may borrow unleased paths and must never be evicted.
        self.live = action.private(hot / "leased-v1", True)
        self.stack = None
        self.keys = {}

    @contextmanager
    def batch(self):
        if self.stack is not None:
            raise RuntimeError("nested crate batch")
        with ExitStack() as stack:
            self.stack = stack
            try:
                yield
            finally:
                self.stack = None
                self.keys.clear()
        # Run only after a successful batch, with no lease left in this process.
        self.trim()

    def pin(self, key):
        if self.stack is None:
            raise RuntimeError("managed crates require a batch lease")
        if key not in self.keys:
            slot = action.private(self.slots / key, True)
            lock = action.private(slot / "readers-v1", True)
            lease = self.stack.enter_context(ExitStack())
            self.keys[key] = lease.enter_context(_lock(lock, fcntl.LOCK_SH)), lease

    def reader_fds(self, key):
        return (self.keys[key][0],)

    def release(self, key):
        """Drop this reader only once its subprocess and checkpoint have finished."""
        _, lease = self.keys.pop(key)
        lease.close()

    def _proof(self, slot, blob, sha):
        stamps = chunks.checkpoint_stamps(slot, chunks.family(self.context, blob.name),
                                          blob.name, sha)
        return blob.parent / ("sealed-" + action.key([slot.name, blob.name, sha, stamps]))

    def persisted(self, path, dep):
        """Publish eligibility only after checkpoint() returned successfully."""
        key = dep["key"]
        if key not in self.keys or path.parent != self.live / key / "ready":
            raise RuntimeError("checkpoint outside a pinned library")
        try:
            # Atomic empty marker. Repeated writers never modify the library.
            marker = self._proof(self.slots / key, path, dep["sha256"])
            marker.touch(mode=0o400, exist_ok=False)
        except FileExistsError:
            pass
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise

    def _retire(self, entry, age):
        slot = action.private(self.slots / entry.name)
        lock = action.private(slot / "readers-v1")
        with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB):
            # A completed acquisition between selection and locking wins.
            if action.private(entry).stat().st_mtime_ns != age:
                return 0
            ready = action.private(entry / "ready")
            files = set(ready.iterdir())
            blobs = [p for p in files if p.name.endswith((".so", ".rlib", ".rmeta"))]
            manifest = ready / "manifest"
            if len(files) != 3 or len(blobs) != 1 or manifest not in files:
                return 0
            for path in files:
                st = action.regular(path)
                if st.st_uid != os.geteuid() or st.st_nlink != 1:
                    return 0
            if manifest.stat().st_size > 1024:
                return 0
            blob, = blobs
            receipt = json.loads(manifest.read_bytes())
            sha = receipt["sha256"]
            if receipt != action.record(entry.name, sha, 0o400):
                return 0
            proof = self._proof(slot, blob, sha)
            if proof not in files or proof.stat().st_size:
                return 0
            size = blob.stat().st_size
            # Only retire this managed ready tree. A reader never sees half a pair.
            with tempfile.TemporaryDirectory(dir=self.live) as tmp:
                ready.rename(os.path.join(tmp, "retired"))
            try:
                entry.rmdir()
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
            return size

    def trim(self):
        """Return logical bytes retired. A busy or incomplete entry can exceed keep."""
        total = 0
        candidates = []
        with _lock(self.live, fcntl.LOCK_EX):
            for entry in self.live.iterdir():
                if not re.fullmatch("[a-f0-9]{64}", entry.name):
                    continue
                try:
                    age = action.private(entry).stat().st_mtime_ns
                    if os.path.lexists(entry / "ready"):
                        candidates.append((age, entry))
                except (OSError, ValueError):
                    continue
            for age, entry in sorted(candidates, reverse=True)[self.keep:]:
                try:
                    total += self._retire(entry, age)
                except (OSError, ValueError, TypeError, KeyError, IndexError):
                    # Eviction is opportunistic. Never invalidate a published
                    # result because an older key is pinned or incomplete.
                    continue
        return total
