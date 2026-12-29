"""Local immutable build generations for trusted, private Linux build views."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from build_policy import private_dir


def _encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()


def _private_child(parent, name):
    path = parent / name
    path.mkdir(mode=0o700, exist_ok=True)
    private_dir(path)
    return path


def _key(args, names, tools, env, inputs, digest):
    # The producer sees the same logical paths across invocations. Its recipe
    # cannot depend on the number of consumers or the consumer-only hook.
    files = [(name, stat.S_IMODE((inputs / name).stat().st_mode), digest(inputs / name))
             for name in names]
    process_env = {k: v for k, v in env.items()
                   if k not in ("PWD", "CARGO_HOME", "CARGO_TARGET_DIR")}
    identity = [
        "scorpio-build-base-v1", args.cache_scope, str(args.base_cache),
        args.tree, files, args.artifact, args.command,
        [(str(p.absolute()), str(p.resolve(strict=True)), h)
         for p, h in zip(args.tool, tools)],
        sorted(process_env.items()), list(os.uname()), os.geteuid(), os.getegid(),
    ]
    return hashlib.sha256(_encode(identity)).hexdigest()


class BaseCache:
    """No in-place updates or eviction. Only a producer holds an exclusive lock."""

    def __init__(self, args, names, tools, env, inputs, digest):
        self.inputs = inputs
        self.names = sorted(set(names))
        self.artifact = args.artifact
        self.key = _key(args, self.names, tools, env, inputs, digest)
        self.slot = args.base_cache / self.key
        self.active = self.slot / "active"
        self.generation = self.slot / "generation"
        self.output = self.generation / "base"
        self.status = "unused"
        self.wait_s = 0.0

    def available(self):
        # A hint for auto mode only. Never use an entry before verifying it.
        return self.generation.exists()

    def _read(self, seal):
        private_dir(self.generation)
        manifest = self.generation / "manifest.json"
        st = manifest.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 1024 * 1024:
            raise ValueError("invalid build base manifest")
        data = json.loads(manifest.read_bytes())
        if (not isinstance(data, dict) or data.get("key") != self.key
                or not stat.S_ISDIR(self.output.lstat().st_mode)):
            raise ValueError("invalid build generation")
        stamps = data.get("mtimes")
        if (not isinstance(stamps, list) or len(stamps) != len(self.names)
                or any(type(t) is not int for t in stamps)):
            raise ValueError("invalid build input timestamps")
        actual = seal(self.output, self.artifact)
        if data.get("seal") != actual or data.get("checksum") != self._checksum(actual, stamps):
            raise ValueError("build base verification failed")
        # Different checkouts can have different mtimes. Only touch the new
        # verified projection, never the workspace or Cargo's fingerprints.
        for name, ns in zip(self.names, stamps):
            path = self.inputs / name
            st = path.stat()
            if st.st_mtime_ns != ns:
                os.utime(path, ns=(st.st_atime_ns, ns), follow_symlinks=False)
                if path.stat().st_mtime_ns != ns:
                    raise ValueError("cannot restore verified input timestamp")
        self.status = "hit"
        return actual

    def _checksum(self, seal, stamps):
        return hashlib.sha256(_encode([self.key, seal, stamps])).hexdigest()

    def acquire(self, produce, seal):
        _private_child(self.slot.parent, self.key)
        _private_child(self.slot, "active")
        fd = os.open(self.slot, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            start = time.monotonic()
            # Published entries are never replaced. Readers can verify in
            # parallel without waiting for another reader to hash the tree.
            if not self.available():
                fcntl.flock(fd, fcntl.LOCK_EX)
            self.wait_s = time.monotonic() - start
            if os.path.lexists(self.generation):
                return self._read(seal)
            stamps = [(self.inputs / name).stat().st_mtime_ns for name in self.names]
            output, fingerprint = produce()
            with tempfile.TemporaryDirectory(dir=self.slot, prefix=".pending-") as tmp:
                pending = Path(tmp) / "generation"
                pending.mkdir(mode=0o700)
                output.rename(pending / "base")
                record = dict(key=self.key, mtimes=stamps, seal=fingerprint,
                              checksum=self._checksum(fingerprint, stamps))
                (pending / "manifest.json").write_bytes(_encode(record))
                pending.rename(self.generation)
            self.status = "published"
            return fingerprint
        finally:
            os.close(fd)
