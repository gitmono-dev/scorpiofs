"""Scoped, seed-relative action results for an exclusive local stage1 builder.

Only a complete rustc action can hit. Identical native object bytes can also
reduce the size of *different* results without authorizing a compiler skip.
Each result refers directly to the read-only seed and never to another result.
"""

import ctypes
import fcntl
import functools
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import tempfile
import time

import build_action as files
from rustc_frontier import side
from stage1_public import require, ordinary, check_evidence

FORMAT = "stage1-public-v2-zstd"
LIMIT = 256 << 20
MAX_INDEX = 1 << 20
MAX_DEP = 4 << 20
PATH_TOKEN = b"/__scorpio_buck_public__/"
HEX = re.compile(r"[a-f0-9]{64}\Z")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def native(buf):
    """Yield the payloads of Rust .o members, preserving every byte around them.

    This is only a compression dictionary. Ignore non-GNU layouts rather
    than inferring semantics from a member name or from an object offset.
    """
    if buf[:8] != b"!<arch>\n":
        return
    i = 8
    table = b""
    while i < len(buf):
        header = buf[i : i + 60]
        if len(header) != 60 or header[58:] != b"\x60\n" or not header[48:58].strip().isdigit():
            return
        name = header[:16].rstrip()
        n = int(header[48:58])
        i += 60
        if i + n > len(buf):
            return
        if name == b"//" and n <= MAX_INDEX:
            table = buf[i : i + n]
        elif name.startswith(b"/") and name[1:].isdigit():
            start = int(name[1:])
            end = table.find(b"/\n", start)
            if 0 <= end - start <= 512 and table[start:end].endswith(b".rcgu.o") and n:
                yield i, n
        elif name.endswith(b".rcgu.o/") and n:
            yield i, n
        i += n + n % 2


def references(seed, archive):
    by_hash = {}
    for offset, n in native(seed):
        by_hash[n, sha(memoryview(seed)[offset : offset + n])] = offset
    result = []
    for offset, n in native(archive):
        pos = by_hash.get((n, sha(memoryview(archive)[offset : offset + n])))
        if pos is not None and seed[pos : pos + n] == archive[offset : offset + n]:
            result.append([offset, n, pos])
    require(len(result) <= 4096, "unexpected object count")
    return result


def canonical_dep(raw, root):
    require(0 < len(raw) <= MAX_DEP and PATH_TOKEN not in raw, "unsupported dependency file")
    return raw.replace(os.fsencode(root) + b"/", PATH_TOKEN)


def rebase_dep(dep, root, declared):
    """Rebind a local Buck output root, including its per-attempt isolation.

    Only the private namespace can vary. Preserve the cell, configuration,
    target and filename. check_evidence subsequently verifies every resolved
    active compiler input and the depfile's own exact destination. A mixed
    namespace must never be normalized into a single apparent producer.
    """
    physical = os.fsencode(root) + b"/"
    targets = [p.relative_to(root).parts for p in declared]
    if not targets or all(len(t) == 1 for t in targets):
        return dep.replace(PATH_TOKEN, physical)
    require(
        all(len(t) > 2 and t[1] == "art" for t in targets), "unrecognized Buck2 output tree"
    )
    current = {os.fsencode(t[0]) for t in targets}
    origins = set()
    for token in dep.split(PATH_TOKEN)[1:]:
        name, sep, suffix = token.partition(b"/")
        require(sep and suffix.startswith(b"art/"), "unsupported Buck2 dep-info path")
        origins.add(name)
    require(
        len(current) == len(origins) == 1
        and all(re.fullmatch(rb"[0-9A-Za-z_][0-9A-Za-z_.-]*", s) for s in origins | current),
        "mixed or invalid Buck2 isolation directories",
    )
    return dep.replace(PATH_TOKEN + origins.pop() + b"/", physical + current.pop() + b"/")


class Zstd:
    """Single bounded frame; the Linux fixture already depends on libzstd."""

    def __init__(self):
        lib = ctypes.CDLL("libzstd.so.1")
        size = ctypes.c_size_t
        ptr = ctypes.c_void_p
        for name, inputs, output in [
            ("compressBound", [size], size),
            ("compress", [ptr, size, ptr, size, ctypes.c_int], size),
            ("getFrameContentSize", [ptr, size], ctypes.c_ulonglong),
            ("findFrameCompressedSize", [ptr, size], size),
            ("decompress", [ptr, size, ptr, size], size),
            ("isError", [size], ctypes.c_uint),
        ]:
            f = getattr(lib, "ZSTD_" + name)
            f.argtypes = inputs
            f.restype = output
        self.lib = lib

    def compress(self, chunks):
        raw = b"".join(chunks)
        bound = self.lib.ZSTD_compressBound(len(raw))
        require(0 < bound <= 3 * LIMIT, "oversized public frame")
        buffer = ctypes.create_string_buffer(bound)
        count = self.lib.ZSTD_compress(buffer, bound, raw, len(raw), 1)
        require(not self.lib.ZSTD_isError(count), "public compression failed")
        return buffer[:count]

    def expand(self, data, length):
        # Length comes from a separately bounded and checked object layout.
        # Reject concatenated frames and unknown-size frames before allocation.
        require(
            0 < length <= 2 * LIMIT + MAX_DEP
            and self.lib.ZSTD_getFrameContentSize(data, len(data)) == length
            and self.lib.ZSTD_findFrameCompressedSize(data, len(data)) == len(data),
            "truncated or oversized public pack",
        )
        buffer = ctypes.create_string_buffer(length)
        count = self.lib.ZSTD_decompress(buffer, length, data, len(data))
        require(count == length, "corrupt public frame")
        return memoryview(buffer).cast("B")


@functools.lru_cache(maxsize=1)
def codec():
    return Zstd()


def pack(seed, obj, metadata, dep):
    """Encode only bytes not already present in the anchor generation."""
    require(0 < len(obj) <= LIMIT and 0 < len(metadata) <= LIMIT, "oversized crate")
    refs = references(seed, obj)
    # Metadata usually also appears verbatim in the ELF wrapper of lib.rmeta.
    offset = obj.find(metadata)
    encoded = [dep]
    if offset < 0:
        encoded.append(metadata)
    cursor = 0
    for start, n, _ in refs:
        encoded.append(memoryview(obj)[cursor:start])
        cursor = start + n
    encoded.append(memoryview(obj)[cursor:])
    data = codec().compress(encoded)
    info = dict(
        size=len(obj),
        sha256=sha(obj),
        msize=len(metadata),
        meta=sha(metadata),
        offset=offset,
        dsize=len(dep),
        dep=sha(dep),
        refs=refs,
        packed=sha(data),
    )
    return info, data


def decode(info, data, seed, dest):
    """No output escapes the staging directory until all digests match."""
    n, m, d, pos = (info[k] for k in ("size", "msize", "dsize", "offset"))
    require(
        all(type(x) is int for x in (n, m, d, pos))
        and 0 < n <= LIMIT
        and 0 < m <= LIMIT
        and 0 < d <= MAX_DEP
        and (pos == -1 or 0 <= pos <= n - m),
        "bad object lengths",
    )
    refs = info["refs"]
    require(
        isinstance(refs, list) and len(refs) <= 4096 and sha(data) == info["packed"],
        "bad sealed object pack",
    )
    cursor = 0
    remaining = n + d + (m if pos < 0 else 0)
    for start, size, origin in refs:
        require(
            all(type(x) is int for x in (start, size, origin))
            and cursor <= start
            and 0 < size <= n - start
            and 0 <= origin <= len(seed) - size,
            "out of bounds object reference",
        )
        cursor = start + size
        remaining -= size
    buf = codec().expand(data, remaining)
    dep = bytes(buf[:d])
    require(sha(dep) == info["dep"], "bad dependency manifest")
    ptr = d + (m if pos < 0 else 0)
    cursor = 0
    with dest.open("xb") as out:
        for start, size, origin in refs:
            length = start - cursor
            out.write(memoryview(buf)[ptr : ptr + length])
            out.write(memoryview(seed)[origin : origin + size])
            cursor = start + size
            ptr += length
        out.write(memoryview(buf)[ptr:])
    require(
        ordinary(dest) == n and files.digest(dest) == info["sha256"],
        "archive verification failed",
    )
    if pos >= 0:
        with dest.open("rb") as f:
            f.seek(pos)
            meta = f.read(m)
    else:
        meta = bytes(buf[d : d + m])
    require(len(meta) == m and sha(meta) == info["meta"], "metadata verification failed")
    return meta, dep


def key_for(job, source, hashes):
    require(
        HEX.fullmatch(source)
        and len({p for p, _ in hashes}) == len(hashes)
        and all(HEX.fullmatch(h) for p, h in hashes),
        "invalid compiler input key",
    )
    # The authority supplies one immutable bootstrap domain. Reuse is local
    # to a pinned toolchain, exact src root, argument vector, and environment.
    # Resolve aliases and search order in the job. Ignore only the private
    # Buck output root, whose dep-info names are rebased during reconstruction.
    return files.key(
        [FORMAT, {k: v for k, v in job.items() if k != "cache_root"}, source, hashes]
    )


def write_file(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fchmod(f.fileno(), 0o400)
        os.fsync(f.fileno())


def sealed(path, limit):
    st = files.regular(path)
    require(
        st.st_uid == os.geteuid()
        and st.st_nlink == 1
        and not st.st_mode & 0o222
        and 0 < st.st_size <= limit,
        "unsealed cache record",
    )
    with path.open("rb") as f:
        data = f.read(limit + 1)
    require(len(data) == st.st_size, "changed cache record")
    return data


def syncdir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# A driver is useful only as an exact image. Keep it optional and separate
# from object borrowing. Bound the working set by decoding one frame at a time.
LINK_LIMIT = 512 << 20
FRAME = 4 << 20


def pack_link(path, dep):
    size = ordinary(path)
    require(0 < len(dep) <= MAX_DEP and size <= LINK_LIMIT, "oversized link result")
    frames = []
    lengths = []
    digest = hashlib.sha256()
    with path.open("rb") as f:
        remaining = size
        while remaining:
            chunk = f.read(min(FRAME, remaining))
            require(len(chunk) == min(FRAME, remaining), "short link output")
            digest.update(chunk)
            frame = codec().compress([chunk])
            frames.append(frame)
            lengths.append(len(frame))
            remaining -= len(chunk)
        require(not f.read(1), "growing link output")
    payload = b"".join([dep, *frames])
    require(len(payload) <= 3 * LIMIT, "oversized link pack")
    return dict(
        size=size,
        sha256=digest.hexdigest(),
        dsize=len(dep),
        dep=sha(dep),
        frames=lengths,
        packed=sha(payload),
    ), payload


def decode_link(info, data, pending):
    size, d, frames = info["size"], info["dsize"], info["frames"]
    require(
        type(size) is int
        and 0 < size <= LINK_LIMIT
        and type(d) is int
        and 0 < d <= MAX_DEP
        and type(frames) is list
        and len(frames) == (size + FRAME - 1) // FRAME
        and all(type(n) is int and 0 < n <= 2 * FRAME for n in frames)
        and d + sum(frames) == len(data)
        and sha(data) == info["packed"]
        and sha(data[:d]) == info["dep"],
        "bad link pack",
    )
    cursor = d
    remaining = size
    with pending.open("xb") as f:
        for n in frames:
            part = codec().expand(data[cursor : cursor + n], min(FRAME, remaining))
            f.write(part)
            cursor += n
            remaining -= len(part)
    require(
        ordinary(pending) == size and files.digest(pending) == info["sha256"],
        "wrong unstripped driver",
    )
    return data[:d]


class Result:
    """One immutable, fully validated public action under an exclusive lease."""

    link = False

    def __init__(self, job, source, bindings, buck_out):
        start = time.monotonic_ns()
        self.job = job
        self.buck_out = buck_out
        self.bindings = bindings
        self.anchor = Path(job["original"])
        require(
            HEX.fullmatch(job["domain"])
            and (job["name"] == "rustc_driver") == self.link
            and ordinary(self.anchor) <= (LINK_LIMIT if self.link else LIMIT),
            "a sealed seed is required",
        )
        root = Path(job["cache_root"])
        require(
            root.is_absolute() and root.resolve(strict=True) == root,
            "non-canonical public cache",
        )
        inputs = list(bindings)
        if self.link:
            inputs.extend(p.with_suffix(".rmeta") for p in bindings)
        hashes = [(p.name, files.digest(p)) for p in inputs]
        self.key = key_for(job, source, hashes)
        self.folder = files.private(files.private(root) / self.key, True)
        self.ready = self.folder / "ready"
        self.start = start

    def __enter__(self):
        fd = os.open(self.folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        self.wait = time.monotonic_ns() - self.start
        return self

    def __exit__(self, *exc):
        os.close(self.fd)

    def publish(self, info, data):
        body = [FORMAT, self.key, info]
        entry = files.encode([body, files.key(body)])
        require(
            len(entry) <= MAX_INDEX and not os.path.lexists(self.ready), "conflicting result"
        )
        with tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            folder = Path(tmp) / "pack"
            folder.mkdir(mode=0o700)
            write_file(folder / "pack", data)
            write_file(folder / "index", entry)
            syncdir(folder)
            folder.rename(self.ready)
            os.fsync(self.fd)
        return self.metrics("published", info, len(data) + len(entry))

    def load(self, dest):
        if not os.path.lexists(self.ready):
            return None
        folder = files.private(self.ready)
        index = sealed(folder / "index", MAX_INDEX)
        body, tag = json.loads(index)
        require(
            files.key(body) == tag and body[:2] == [FORMAT, self.key],
            "wrong crate cache domain",
        )
        info = body[2]
        data = sealed(folder / "pack", 3 * LIMIT)
        self.install(dest, info, data)
        return self.metrics("restored", info, len(data) + len(index))

    def metrics(self, mode, info, stored):
        return dict(
            cache=mode,
            key=self.key,
            packed=stored,
            archive=info["sha256"],
            materialized=info["size"] + info.get("msize", 0),
            input_ns=self.wait,
            borrowed=sum(n for _, n, _ in info.get("refs", [])),
            parts=len(info.get("refs", [])),
        )


class Store(Result):
    def save(self, dest):
        dep = canonical_dep(side(dest).read_bytes(), self.buck_out)
        meta = dest.with_suffix(".rmeta")
        require(ordinary(meta) <= LIMIT and ordinary(dest) <= LIMIT, "large public output")
        with (
            self.anchor.open("rb") as s,
            dest.open("rb") as f,
            mmap.mmap(s.fileno(), 0, access=mmap.ACCESS_READ) as seed,
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as obj,
        ):
            info, data = pack(seed, obj, meta.read_bytes(), dep)
        return self.publish(info, data)

    def install(self, dest, info, data):
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            pending = Path(tmp) / dest.name
            with (
                self.anchor.open("rb") as s,
                mmap.mmap(s.fileno(), 0, access=mmap.ACCESS_READ) as seed,
            ):
                meta, dep = decode(info, data, seed, pending)
            pending.with_suffix(".rmeta").write_bytes(meta)
            rebased = rebase_dep(dep, self.buck_out, [dest, *self.bindings])
            # Validate at the final lexical location before making any output
            # visible to Buck. The .d file names this invocation, not its owner.
            side(pending).write_bytes(rebased)
            check_evidence(self.job, dest, self.bindings, self.buck_out, staged=side(pending))
            for p, q in (
                (side(pending), side(dest)),
                (pending.with_suffix(".rmeta"), dest.with_suffix(".rmeta")),
                (pending, dest),
            ):
                require(not os.path.lexists(q), "refusing to overwrite a Buck2 artifact")
                p.rename(q)


class LinkStore(Result):
    """Exact relink cache. Only install into the private tmpfs link scratch.

    The stripped Buck artifact is still created and checked by its owner.
    The cached file is never directly mapped as a writable compiler output.
    """

    link = True

    def save(self, dest):
        require(dest == self.anchor, "wrong link destination")
        dep = canonical_dep(side(dest).read_bytes(), self.buck_out)
        return self.publish(*pack_link(dest, dep))

    def install(self, dest, info, data):
        require(
            dest == self.anchor and dest.parent.resolve(strict=True) == dest.parent,
            "wrong restore directory",
        )
        ordinary(dest)
        ordinary(side(dest))
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            pending = Path(tmp) / dest.name
            dep = decode_link(info, data, pending)
            side(pending).write_bytes(rebase_dep(dep, self.buck_out, self.bindings))
            check_evidence(self.job, dest, self.bindings, self.buck_out, staged=side(pending))
            # Never truncate an existing inode: it may have a Cargo alias.
            side(pending).replace(side(dest))
            pending.replace(dest)
