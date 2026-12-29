"""Scoped, local crate sharing for a pinned Linux rustc leaf build.

Use inside an exclusive, already verified build_view. The caller owns the
complete closure of immutable inputs and the explicit, fixed compiler plan.
"""
from contextlib import contextmanager, ExitStack
import errno
import fcntl
import gzip
import hashlib
import json
import mmap
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import zlib

import build_action as action
import crate_chunks as chunks


def stamp(path):
    st = action.regular(path)
    if st.st_nlink != 1 or st.st_mode & 0o222:
        raise ValueError("expected a sealed crate without writable aliases")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def unpack(slot, name, dest, expected=None, *, group=None, live=None):
    """Read a retained library into a new, unpublished destination."""
    if os.path.lexists(slot / chunks.FORMAT):
        if group is None:
            raise ValueError("chunk restore requires a scoped library identity")
        return chunks.restore(slot, group, name, dest, expected, live=live)
    obj = slot / "packed"
    token = stamp(obj)
    with gzip.open(obj, "rb") as stream:
        line = stream.readline(4096)
        if not line.endswith(b"\n"):
            raise ValueError("invalid compressed library header")
        version, filename, length, record = json.loads(line)
        sha = record["sha256"]
        if (version != 1 or filename != name or type(length) is not int or length < 0
                or record != action.record(slot.name, sha, 0o400)
                or (expected is not None and sha != expected)):
            raise ValueError("mismatched compressed library")
        with dest.open("xb") as out:
            remaining = length
            while remaining:
                buf = stream.read(min(remaining, 1 << 20))
                if not buf:
                    raise ValueError("truncated compressed library")
                out.write(buf)
                remaining -= len(buf)
            if stream.read(1):
                raise ValueError("trailing compressed library data")
    if stamp(obj) != token or action.digest(dest) != sha:
        raise ValueError("restored library failed verification")
    return sha


def compression_level(path, size):
    """Sample spread-out blocks. Stored DEFLATE keeps the v1 reader compatible."""
    block = 32768
    if size < 4 * block:
        return 1
    with path.open("rb") as src:
        encoded = 0
        for i in range(4):
            src.seek(i * (size - block) // 3)
            encoded += len(zlib.compress(src.read(block), 1))
    return 0 if encoded >= 4 * block * 0.95 else 1


def member_encoder(level):
    """Use the system gzip encoder when available, preserving v1 members."""
    def standard(data):
        return gzip.compress(data, level, mtime=0)

    try:
        import ctypes as c
        lib = c.CDLL("libdeflate.so.0")
        alloc = lib.libdeflate_alloc_compressor
        bound = lib.libdeflate_gzip_compress_bound
        compress = lib.libdeflate_gzip_compress
        free = lib.libdeflate_free_compressor
    except (ImportError, OSError, AttributeError):
        return standard

    alloc.argtypes, alloc.restype = [c.c_int], c.c_void_p
    bound.argtypes, bound.restype = [c.c_void_p, c.c_size_t], c.c_size_t
    compress.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t, c.c_void_p, c.c_size_t]
    compress.restype = c.c_size_t
    free.argtypes, free.restype = [c.c_void_p], None

    def encode(data):
        # A libdeflate compressor must never be used concurrently.
        codec = alloc(6)
        if not codec:
            return standard(data)
        try:
            capacity = bound(codec, len(data))
            if not 0 < capacity <= len(data) * 2 + 8192:
                return standard(data)
            out = c.create_string_buffer(capacity)
            length = compress(codec, data, len(data), out, capacity)
            if not 0 < length <= capacity:
                return standard(data)
            return out[:length]
        finally:
            free(codec)

    return encode


def write_checkpoint(raw, path, header, level):
    h = hashlib.sha256()
    with path.open("rb") as src:
        # Independent gzip members can be encoded in parallel and are readable
        # by gzip.open(), including older exporters. Bound the in-flight input.
        if level and header[2] >= 16 << 20:
            from concurrent.futures import ThreadPoolExecutor

            pending = []
            encode = member_encoder(level)
            with ThreadPoolExecutor(2) as pool:
                prefix = action.encode(header) + b"\n"
                for buf in iter(lambda: src.read(2 << 20), b""):
                    h.update(buf)
                    pending.append(pool.submit(encode, prefix + buf))
                    prefix = b""
                    if len(pending) == 3:
                        raw.write(pending.pop(0).result())
                for job in pending:
                    raw.write(job.result())
        else:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                               mtime=0, compresslevel=level) as z:
                z.write(action.encode(header) + b"\n")
                for buf in iter(lambda: src.read(1 << 20), b""):
                    h.update(buf)
                    z.write(buf)
    return h.hexdigest()


def checkpoint(slot, path, sha, *, group=None):
    """One publisher per key. Readers may use a verified hot file meanwhile."""
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        packed = slot / "packed"
        token = stamp(path)
        if group is not None and (os.path.lexists(slot / chunks.FORMAT) or
                                  (token[2] >= chunks.MIN_FILE and not os.path.lexists(packed))):
            level = compression_level(path, token[2])
            encode = member_encoder(level) if level else lambda b: gzip.compress(b, 0, mtime=0)
            return chunks.save(slot, group, path, sha, encode)
        header = [1, path.name, token[2], action.record(slot.name, sha, 0o400)]
        if os.path.lexists(packed):
            stamp(packed)
            with gzip.open(packed, "rb") as f:
                if f.readline(4096) != action.encode(header) + b"\n":
                    raise ValueError("conflicting compressed library")
            return
        with tempfile.TemporaryDirectory(dir=slot) as tmp:
            pending = Path(tmp) / "compressed"
            level = compression_level(path, token[2])
            with pending.open("xb", buffering=256 << 10) as raw:
                actual = write_checkpoint(raw, path, header, level)
                if actual != sha or stamp(path) != token:
                    raise ValueError("crate changed during checkpoint")
                raw.flush()
                os.fchmod(raw.fileno(), 0o400)
                os.fsync(raw.fileno())
            pending.rename(packed)
            os.fsync(fd)
    finally:
        os.close(fd)


def casfs_export(path, alias, sha):
    """Take a native Git blob snapshot and open an independent CASFS name for it."""
    oid = os.getxattr(path, "casfs.hash")
    if len(oid) != 40 or any(c not in b"0123456789abcdef" for c in oid):
        raise ValueError("invalid CASFS blob identity")
    alias.touch(mode=0o600, exist_ok=False)
    os.setxattr(alias, "casfs.hash", oid)
    alias.chmod(0o400)
    if (os.getxattr(alias, "casfs.hash") != oid or stamp(alias)[2] != path.stat().st_size
            or mapped_sha(alias) != sha):
        raise ValueError("CASFS snapshot digest mismatch")
    return oid


def mapped_sha(path):
    """Hash the actual private read mapping without copying it through Python."""
    with path.open("rb") as stream:
        if not os.fstat(stream.fileno()).st_size:
            return hashlib.sha256(b"").hexdigest()
        with mmap.mmap(stream.fileno(), 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ) as pages:
            return hashlib.sha256(pages).hexdigest()


class StrippedLibrary:
    """Render into the unpublished slot. Cargo may have hard-linked its own outputs."""

    def __init__(self, path, tool, env):
        self.path, self.tool, self.env = path, tool, env
        self.before = action.regular(path)
        self.pin = action.digest(Path(tool).resolve(strict=True))

    def write(self, dest):
        space = os.statvfs(dest.parent)
        if space.f_bavail * space.f_frsize < self.before.st_size:
            raise OSError(errno.ENOSPC, "insufficient staging space")
        subprocess.run([self.tool, "--strip-debug", "-o", dest, self.path],
                       env=self.env, check=True)
        after = action.regular(self.path)
        if (not os.path.samestat(after, self.before)
                or after.st_ctime_ns != self.before.st_ctime_ns
                or action.digest(Path(self.tool).resolve(strict=True)) != self.pin):
            raise ValueError("library or strip tool changed during publication")
        if action.regular(dest).st_size == 0:
            raise ValueError("empty stripped library")
        return action.digest(dest)


def publish(slot, target, name, original, sha, *, group=None, live=None):
    """Publish either the producer output or a checked cold restore."""
    with tempfile.TemporaryDirectory(dir=target) as scratch:
        stage = Path(scratch) / "next"
        stage.mkdir(mode=0o700)
        blob = Path(scratch) / 'source' if live else stage / name
        if original is None:
            sha = unpack(slot, name, blob, group=group, live=live)
        elif isinstance(original, StrippedLibrary):
            sha = original.write(blob)
        else:
            shutil.copyfile(original, blob)
            if not live and action.digest(blob) != sha:
                raise ValueError("crate changed during publication")
        if live:
            casfs_export(blob, stage / name, sha)
        else:
            blob.chmod(0o400)
        (stage / "manifest").write_bytes(action.encode(action.record(slot.name, sha, 0o400)))
        stage.rename(target / "ready")
    return sha


class CrateStore:
    """Return a verified, read-only dependency path. Never lend it as an output."""

    def __init__(self, cache, scope, platform, *, tmpfs=None, casfs=None, hot_keep=None):
        if not scope or not platform or not cache.is_absolute():
            raise ValueError("expected a private cache, scope and platform")
        self.root = action.private(action.private(cache) / action.key(scope), True)
        self.context = ["scorpio-crate-v1", scope, platform, list(os.uname()),
                        os.geteuid(), os.getegid()]
        self.last = None
        self.hot = None
        if tmpfs is not None:
            if not tmpfs.is_absolute() or tmpfs.resolve(strict=True) != tmpfs:
                raise ValueError("expected an absolute, canonical crate tmpfs")
            action.private(tmpfs)
            cache = cache.resolve(strict=True)
            if tmpfs.is_relative_to(cache) or cache.is_relative_to(tmpfs):
                raise ValueError("separate crate tmpfs from the action cache")
            kind = subprocess.check_output(
                ["/usr/bin/findmnt", "-nro", "FSTYPE", "-T", tmpfs], text=True).strip()
            st = os.statvfs(tmpfs)
            if kind != "tmpfs" or not st.f_blocks:
                raise ValueError("expected bounded tmpfs for crate storage")
            info = self.root.stat()
            pool = action.key(["hot-v1", str(cache), info.st_dev, info.st_ino, self.context])
            self.hot = action.private(tmpfs / pool, True)

        self.live = self.hot
        self.pool = None
        if hot_keep is not None:
            if self.hot is None or casfs is not None:
                raise ValueError("hot retention requires a plain crate tmpfs")
            from crate_hot import HotPool
            self.pool = HotPool(self.root, self.hot, self.context, hot_keep)
            self.live = self.pool.live
        self.casfs = casfs
        if casfs is not None:
            if (not self.hot or not casfs.is_absolute() or casfs.resolve(strict=True) != casfs
                    or any(casfs.is_relative_to(p) or p.is_relative_to(casfs) for p in (tmpfs, cache))):
                raise ValueError("use a separate private CASFS mount with a crate tmpfs")
            action.private(casfs)
            kind = subprocess.check_output(
                ["/usr/bin/findmnt", "-nro", "FSTYPE", "-T", casfs], text=True).strip()
            if kind != "casfs":
                raise ValueError("expected a trusted CASFS mount")
            self.live = action.private(casfs / pool, True)

    @contextmanager
    def batch(self):
        """Keep borrowed dependencies alive through verification and checkpointing."""
        if self.pool is None:
            yield
            return
        with self.pool.batch():
            try:
                yield
            finally:
                self.last = None

    def reader_fds(self, key):
        """Keep a synchronous child protected even if its parent is killed."""
        return self.pool.reader_fds(key) if self.pool else ()

    def persist(self, path, dep):
        if self.live and path.is_relative_to(self.live):
            checkpoint(self.root / "crates" / dep["key"], path, dep["sha256"],
                       group=chunks.family(self.context, path.name))
            if self.pool:
                self.pool.persisted(path, dep)

    def _digest(self, path):
        if self.casfs and path.is_relative_to(self.live):
            return mapped_sha(path)
        return action.digest(path)

    def require(self, recipe, name, produce):
        if Path(name).name != name or not name.endswith((".so", ".rlib", ".rmeta")):
            raise ValueError("expected a single Rust library filename")
        key = action.key([self.context, recipe, name])
        if self.pool:
            # Pin before the first stat of a hot path, even on a cache hit.
            self.pool.pin(key)
        if self.last and self.last[0] == key:
            _, path, token, sha = self.last
            # A same-size rewrite can complete within one filesystem timestamp tick.
            if stamp(path) != token or self._digest(path) != sha or stamp(path) != token:
                raise ValueError("crate changed in an active session")
            return path, dict(key=key, sha256=sha, status="resident", wait_s=0)

        store = action.private(self.root / "crates", True)
        slot = action.private(store / key, True)
        try:
            hot = action.private(self.live / key, True) if self.live else None
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            hot = None
        if hot and name.endswith(".so") and os.statvfs(hot).f_flag & os.ST_NOEXEC:
            raise ValueError("a shared library needs an executable tmpfs")

        def location():
            if hot and os.path.lexists(hot / "ready"):
                return hot
            if os.path.lexists(slot / "ready"):
                return slot
            return None

        target = location()
        start = time.monotonic()
        status = "hit"
        fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not target:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    status = "joined"
                    fcntl.flock(fd, fcntl.LOCK_EX)
                target = location()
            wait = time.monotonic() - start
            if not target:
                group = chunks.family(self.context, name)
                if os.path.lexists(slot / "packed") or os.path.lexists(slot / chunks.FORMAT):
                    original = sha = None
                    status = "restored"
                else:
                    original = produce()
                    sha = None if isinstance(original, StrippedLibrary) else action.digest(original)
                    status = "executed"
                target = hot or slot
                try:
                    sha = publish(slot, target, name, original, sha, group=group,
                                  live=self.live if self.casfs and target == hot else None)
                except OSError as exc:
                    if target == slot or exc.errno != errno.ENOSPC:
                        raise
                    # The producer ran once. Reuse its output if tmpfs fills.
                    target = slot
                    sha = publish(slot, slot, name, original, sha, group=group)
        finally:
            os.close(fd)
        ready = target / "ready"
        path = ready / name
        # Concurrent readers hash their own view outside the producer lock.
        action.private(ready)
        manifest = ready / "manifest"
        if action.regular(manifest).st_size > 1024:
            raise ValueError("oversized crate manifest")
        token = stamp(path)
        if status != "executed":
            sha = self._digest(path)
        if (json.loads(manifest.read_bytes()) != action.record(key, sha, 0o400)
                or stamp(path) != token):
            raise ValueError("crate verification failed")
        if self.pool and target == hot:
            os.utime(hot, None, follow_symlinks=False)
        self.last = key, path, token, sha
        return path, dict(key=key, sha256=sha, status=status, wait_s=wait)


def existing(root, relative):
    if not relative or any(p in ("", ".", "..") for p in relative.split("/")):
        raise ValueError("expected a normalized relative file")
    path = root / relative
    if path.resolve(strict=True) != path:
        raise ValueError("unexpected symlink in plan")
    action.regular(path)
    return path


class RustcSession:
    """One shared library and one private executable with a stable crate graph."""

    def __init__(self, store, src, out, producer, library, leaf, argv, binary, env,
                 leaf_env, common_files, adaptive=True, strip_debug=None, producer_state=None,
                 stage1_driver=None):
        self.store = store
        self.src, self.out = src.resolve(strict=True), out.resolve(strict=True)
        if any(root.is_relative_to(view) or view.is_relative_to(root)
               for root in (store.root, store.hot, store.live) if root for view in (self.src, self.out)):
            raise ValueError("keep shared storage outside the private view")
        self.library = existing(self.out, library)
        self.leaf = existing(self.src, leaf)
        self.clean = self.leaf.read_bytes()
        self.common = {p: existing(self.src, p) for p in common_files}
        if not self.common or self.leaf in self.common.values():
            raise ValueError("expected disjoint shared and private sources")
        self.producer, self.argv = list(producer), list(argv)
        if (not binary or Path(binary).name != binary or binary in (".", "..")
                or not Path(argv[0]).is_absolute() or not Path(producer[0]).is_absolute()
                or argv.count("--out-dir") != 1 or leaf not in argv):
            raise ValueError("unsupported leaf plan")
        self.binary = binary
        self.output_arg = self.argv.index("--out-dir") + 1
        self.extern_arg, = [i for i, v in enumerate(argv)
                            if i and argv[i-1] == "--extern" and v.endswith("=" + str(self.library))]
        self.env, self.leaf_env = dict(env), dict(env, **leaf_env)
        self.adaptive = adaptive
        self.small = None
        self._private_outputs = {}
        self.tools = [Path(x[0]) for x in (self.producer, self.argv)]
        self.strip_debug = strip_debug
        if strip_debug:
            if not Path(strip_debug).is_absolute():
                raise ValueError("expected an absolute strip tool")
            self.tools.append(Path(strip_debug))
        self.pins = self.check_tools()
        self.shared = [self.producer, self.env, self.pins, library, leaf,
                       hashlib.sha256(self.clean).hexdigest(), str(self.src), str(self.out)]
        self.plan = action.key([self.argv, self.leaf_env, self.pins, self.binary, self.strip_debug])

        self.producer_env = self.env
        self.driver = None
        if stage1_driver is not None:
            from stage1_driver import DriverBuild
            self.driver = DriverBuild(self, **stage1_driver)
            self.producer = self.driver.argv
            self.producer_env = self.driver.env
            self.shared.append(self.driver.identity)

        self.producer_state = None
        if producer_state is not None:
            from crate_state import ProducerState
            self.producer_state = ProducerState(self, **producer_state)

    def check_tools(self):
        return [action.digest(p.resolve(strict=True)) for p in self.tools]

    def remember_private(self, path, receipt):
        """Index verified executables only while an ordered batch owns its scratch files."""
        leaf = receipt["leaf"]
        # Shared hits must still inform adaptive admission. Intercepting
        # those requests can suppress publication and lose a later revert
        # after the batch ends. Index only results kept entirely private.
        if leaf["status"] != "private":
            return
        # Keep paths, never executable bytes or a shared cache entry. Bounded
        # even if a controller streams a very long edit sequence.
        recent = self._private_outputs
        if len(recent) >= 8:
            recent.pop(next(iter(recent)))
        recent[leaf["key"]] = path, leaf["sha256"]

    def build(self, common, leaf, dest, *, on_dependency=None):
        if (common.keys() != self.common.keys() or os.path.lexists(dest)
                or dest.resolve().is_relative_to(self.store.root)
                or (self.store.hot and dest.resolve().is_relative_to(self.store.hot))
                or (self.store.live and dest.resolve().is_relative_to(self.store.live))):
            raise ValueError("invalid source set or output destination")
        if self.pins != self.check_tools():
            raise ValueError("compiler or producer changed")
        for rel, data in common.items():
            path = self.common[rel]
            if path.read_bytes() != data:
                path.write_bytes(data)
        inputs = {k: action.digest(p) for k, p in self.common.items()}
        if any(p.read_bytes() != common[k] for k, p in self.common.items()):
            raise ValueError("shared input changed")

        incremental = None

        def produce():
            nonlocal incremental
            # Never expose a fork's private main to a shared producer.
            if self.leaf.read_bytes() != self.clean:
                self.leaf.write_bytes(self.clean)
            if self.driver:
                self.driver.verify()
            previous = action.regular(self.library)
            if self.producer_state is None:
                subprocess.run(self.producer, env=self.producer_env, cwd=self.src, check=True)
            else:
                incremental = lease.enter_context(self.producer_state.run(inputs))
            if self.driver:
                self.driver.verify()
            if (self.pins != self.check_tools() or self.leaf.read_bytes() != self.clean
                    or any(action.digest(p) != inputs[k] for k, p in self.common.items())):
                raise ValueError("producer inputs changed")
            current = action.regular(self.library)
            if ((current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns)
                    == (previous.st_dev, previous.st_ino, previous.st_mtime_ns, previous.st_ctime_ns)):
                raise ValueError("producer left the old library untouched")
            if self.driver and self.driver.strip_debug:
                return StrippedLibrary(self.library, self.strip_debug, self.env)
            return self.library

        # The action lock elects a producer first. Only an actual miss may
        # mutate the compatible family. Commit after the library is verified.
        with ExitStack() as lease:
            lib, info = self.store.require([self.shared, inputs], self.library.name, produce)
        if incremental is not None:
            info["incremental"] = incremental
        if on_dependency:
            on_dependency(lib, info)
        if self.leaf.read_bytes() != leaf:
            self.leaf.write_bytes(leaf)
        leaf_sha = action.digest(self.leaf)
        if leaf_sha != hashlib.sha256(leaf).hexdigest():
            raise ValueError("private input changed")
        key = action.key(["scorpio-leaf-v1", self.store.context, self.plan, info["key"],
                          info["sha256"], leaf_sha])
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            def compile_leaf():
                args = self.argv.copy()
                args[self.output_arg] = str(Path(temp).resolve())
                args[self.extern_arg] = args[self.extern_arg].split("=", 1)[0] + "=" + str(lib)
                subprocess.run(args, env=self.leaf_env, cwd=self.src, check=True,
                               pass_fds=self.store.reader_fds(info["key"]))
                result = Path(temp) / self.binary
                if self.strip_debug:
                    action.inspect_output(result)
                    subprocess.run([self.strip_debug, "--strip-debug", result.resolve()],
                                   env=self.leaf_env, cwd=self.src, check=True)
                if self.pins != self.check_tools() or action.digest(self.leaf) != leaf_sha:
                    raise ValueError("leaf inputs changed")
                return result, *action.inspect_output(result)

            root = self.store.root
            if self.small is not None:
                self.small.commit_rows = 0
            previous = self._private_outputs.get(key)
            if previous is not None and previous[0].parent == dest.parent:
                # The normal tool, input and public-library checks above also
                # apply to repeats and reverts. Verify the copy before rename.
                path, sha = previous
                action.copy_out(path, dest, sha, 0o755)
                status, wait = "replayed", 0
            elif self.adaptive:
                status, sha, wait = action.adaptive(root, key, self.plan, dest, compile_leaf,
                                                    small=self.small)
            else:
                objects = action.private(root / "objects", True)
                slot = action.private(action.private(root / "actions", True) / key, True)
                status, sha, wait = action.acquire(slot, objects, dest, compile_leaf)
        return lib, dict(dependency=dict(info, name=lib.name, context=action.key(self.store.context)),
                         leaf=dict(key=key, sha256=sha, status=status, wait_s=wait,
                                   **({"commit_rows": self.small.commit_rows} if self.small else {})))
