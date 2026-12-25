"""Immutable, scoped, flat pack references for large Rust library checkpoints."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import zlib

import build_action as action

FORMAT = "chunks-v2"
MIN_FILE = 32 << 20
BLOCK = 256 << 10
WINDOW = 32 << 10
HISTORY = 4
MAX_INDEX = 32 << 20
HEX = re.compile("[a-f0-9]{64}")


def family(context, name):
    return action.key([FORMAT, context, name])


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _seal(path):
    st = action.regular(path)
    if st.st_nlink != 1 or st.st_mode & 0o222 or st.st_uid != os.geteuid():
        raise ValueError("unsealed chunk store file")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(path, limit):
    token = _seal(path)
    if token[2] > limit:
        raise ValueError("oversized chunk metadata")
    with path.open("rb") as f:
        raw = f.read(limit + 1)
    if len(raw) != token[2] or _seal(path) != token:
        raise ValueError("chunk metadata changed")
    return json.loads(raw)


def _finish(stream):
    stream.flush()
    os.fchmod(stream.fileno(), 0o400)
    os.fsync(stream.fileno())


def _write(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        _finish(stream)


def _sync(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _manifest(slot, group, name, expected=None):
    folder = action.private(action.private(slot) / FORMAT)
    body, seal = _read(folder / "index", MAX_INDEX)
    version, domain, filename, size, receipt, rows = body
    digest = receipt["sha256"]
    if (action.key(body) != seal or version != FORMAT or domain != group
            or filename != name or not HEX.fullmatch(digest)
            or type(size) is not int or size < 1
            or receipt != action.record(slot.name, digest, 0o400)
            or expected is not None and digest != expected
            or not isinstance(rows, list) or len(rows) > 4 * (size // BLOCK + 2)):
        raise ValueError("mismatched chunk manifest")
    total = 0
    for sha, length, owner, pos, stored, checksum, anchor in rows:
        if (not all(HEX.fullmatch(k) for k in (sha, owner, checksum))
                or type(length) is not int or not 0 < length <= BLOCK
                or type(pos) is not int or pos < 64 or pos >= 1 << 63
                or type(stored) is not int or not 0 < stored <= 2 * BLOCK + 8192
                or len(bytes.fromhex(anchor)) != min(length, 32)):
            raise ValueError("invalid chunk reference")
        total += length
    if total != size:
        raise ValueError("wrong library size")
    return digest, size, rows


def checkpoint_stamps(slot, group, name, sha):
    """Detect changed or absent backing files before retiring a sealed hot copy.

    This is a retention guard only. Restore still verifies every chunk and
    the resulting library digest. A v2 index may depend on older packs.
    """
    if not os.path.lexists(slot / FORMAT):
        return _seal(slot / "packed")
    index = action.private(slot / FORMAT) / "index"
    token = _seal(index)
    _, _, rows = _manifest(slot, group, name, sha)
    owners = sorted({row[2] for row in rows})
    packs = []
    for key in owners:
        folder = action.private(action.private(slot.parent / key) / FORMAT)
        packs.append((key, _seal(folder / "data")))
    if token != _seal(index):
        raise ValueError("checkpoint changed during inspection")
    return token, packs


class Packs:
    """A row points directly at bytes. No earlier manifest is needed to restore."""
    def __init__(self, crates, group):
        self.crates, self.group = crates, group
        self.handles = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for stream, _ in self.handles.values():
            stream.close()

    def read(self, row):
        _, _, owner, pos, size, checksum, _ = row
        if owner not in self.handles:
            slot = action.private(self.crates / owner)
            path = action.private(slot / FORMAT) / "data"
            token = _seal(path)
            stream = path.open("rb", buffering=0)
            if stream.read(64) != self.group.encode("ascii"):
                stream.close()
                raise ValueError("wrong chunk pack domain")
            if len(self.handles) >= 16:
                self.handles.pop(next(iter(self.handles)))[0].close()
            self.handles[owner] = stream, token
        stream, token = self.handles[owner]
        if pos + size > token[2]:
            raise ValueError("truncated chunk pack")
        data = os.pread(stream.fileno(), size, pos)
        if len(data) != size or _sha(data) != checksum:
            raise ValueError("corrupt compressed chunk")
        return data


def _available_ranges(slot, group, name, live):
    # The recent list is just a hint. A missing hot generation uses the durable pack.
    recent = slot.parent.parent / "chunk-pools" / group / "recent"
    refs = {}
    try:
        keys = _read(recent, 1024)
    except (FileNotFoundError, ValueError):
        return refs
    if not isinstance(keys, list) or len(keys) > HISTORY:
        return refs
    for key in keys:
        if not isinstance(key, str) or not HEX.fullmatch(key) or key == slot.name:
            continue
        try:
            ready = action.private(action.private(live / key) / "ready")
            source = ready / name
            token = _seal(source)
            _, size, rows = _manifest(slot.parent / key, group, name)
        except (FileNotFoundError, ValueError):
            continue
        if token[2] == size:
            offset = 0
            for row in rows:
                refs.setdefault((row[0], row[1]), (source, offset, token))
                offset += row[1]
    return refs


def _send(target, hit, length, opened):
    """Try CASFS splice operations. Never mix a partial transfer and a retry."""
    path, offset, token = hit
    stream = opened.get(path)
    if stream is None:
        try:
            stream = path.open("rb", buffering=0)
        except FileNotFoundError:
            return False
        opened[path] = stream
        if _seal(path) != token:
            raise ValueError("changed CASFS donor")
    sent = 0
    while sent < length:
        try:
            n = os.sendfile(target.fileno(), stream.fileno(), offset + sent, length - sent)
        except OSError as exc:
            if not sent and exc.errno in (errno.EINVAL, errno.ENOSYS, errno.EXDEV, errno.EOPNOTSUPP):
                return False
            raise
        if not n:
            raise ValueError("short CASFS transfer")
        sent += n
    return True


def restore(slot, group, name, dest, expected, *, live=None):
    digest, _, rows = _manifest(slot, group, name, expected)
    refs = _available_ranges(slot, group, name, live) if live else {}
    opened = {}
    try:
        with Packs(slot.parent, group) as packs, dest.open("xb", buffering=0) as target:
            for row in rows:
                donor = refs.get((row[0], row[1]))
                if donor and _send(target, donor, row[1], opened):
                    continue
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = decoder.decompress(packs.read(row), row[1] + 1)
                if (not decoder.eof or decoder.unused_data or len(data) != row[1]
                        or _sha(data) != row[0]):
                    raise ValueError("invalid library chunk")
                if target.write(data) != len(data):
                    raise OSError(errno.EIO, "short library write")
    finally:
        for stream in opened.values():
            stream.close()
    if action.digest(dest) != digest:
        raise ValueError("restored library failed verification")
    return digest


def _cuts(src, size, previous):
    """Recover boundaries shifted by a linker. Anchors never authorize hits."""
    offset = shift = start = 0
    for row in previous:
        predicted = offset + shift
        offset += row[1]
        if row[1] <= BLOCK // 2 or not start < predicted < size:
            continue
        anchor = bytes.fromhex(row[-1])
        if os.pread(src.fileno(), len(anchor), predicted) != anchor:
            lo = max(start + 1, predicted - WINDOW)
            buf = os.pread(src.fileno(), min(size, predicted + WINDOW) - lo, lo)
            match = buf.find(anchor)
            if match < 0:
                continue
            shift += lo + match - predicted
            predicted = lo + match
        while predicted - start > BLOCK:
            yield BLOCK
            start += BLOCK
        if predicted > start:
            yield predicted - start
            start = predicted
    while start < size:
        yield min(BLOCK, size - start)
        start += BLOCK


def _build(slot, group, source, token, digest, encode, prior, temp):
    previous = []
    known = {}
    for key in prior:
        _, _, rows = _manifest(slot.parent / key, group, source.name)
        if not previous:
            previous = rows
        for row in rows:
            known.setdefault((row[0], row[1]), row)
    whole = hashlib.sha256()
    result = []
    jobs = deque()
    with source.open("rb") as src, (temp / "data").open("xb", buffering=1 << 20) as out, \
            ThreadPoolExecutor(2) as workers, Packs(slot.parent, group) as packs:
        out.write(group.encode("ascii"))

        def write_one():
            ref, job = jobs.popleft()
            blob = job.result()
            ref[3:6] = out.tell(), len(blob), _sha(blob)
            out.write(blob)

        checked = set()
        for length in _cuts(src, token[2], previous):
            block = src.read(length)
            if len(block) != length:
                raise ValueError("library truncated during checkpoint")
            whole.update(block)
            ident = _sha(block), length
            row = known.get(ident)
            if row is None:
                row = [ident[0], length, slot.name, 0, 0, "", block[:32].hex()]
                known[ident] = row
                jobs.append((row, workers.submit(encode, block)))
                if len(jobs) >= 3:
                    write_one()
            elif row[2] != slot.name and ident not in checked:
                packs.read(row)
                checked.add(ident)
            result.append(row)
        while jobs:
            write_one()
        if whole.hexdigest() != digest or _seal(source) != token:
            raise ValueError("library changed during chunking")
        _finish(out)
    body = [FORMAT, group, source.name, token[2], action.record(slot.name, digest, 0o400), result]
    raw = action.encode([body, action.key(body)])
    if len(raw) > MAX_INDEX or len(result) > 4 * (token[2] // BLOCK + 2):
        raise ValueError("too many chunk references")
    _write(temp / "index", raw)
    _sync(temp)


def save(slot, group, source, digest, encode):
    """Caller holds the action slot. Serialize version selection within one family."""
    if not HEX.fullmatch(slot.name) or not HEX.fullmatch(group):
        raise ValueError("invalid chunk identity")
    token = _seal(source)
    final = slot / FORMAT
    if os.path.lexists(final):
        if _manifest(slot, group, source.name, digest)[1] != token[2]:
            raise ValueError("conflicting chunked library")
        return
    pools = action.private(slot.parent.parent / "chunk-pools", True)
    pool = action.private(pools / group, True)
    lock = os.open(pool, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        recent = pool / "recent"
        prior = _read(recent, 1024) if os.path.lexists(recent) else []
        if (not isinstance(prior, list) or len(prior) > HISTORY
                or not all(HEX.fullmatch(k) for k in prior)):
            raise ValueError("invalid chunk history")
        with tempfile.TemporaryDirectory(dir=slot) as scratch:
            tmp = Path(scratch) / "pending"
            tmp.mkdir(mode=0o700)
            _build(slot, group, source, token, digest, encode, prior, tmp)
            tmp.rename(final)
            _sync(slot)
        # This is only a bounded lookup hint. The full manifest is authoritative.
        with tempfile.TemporaryDirectory(dir=pool) as scratch:
            pending = Path(scratch) / "recent"
            _write(pending, action.encode([slot.name, *prior[:HISTORY - 1]]))
            pending.replace(recent)
            os.fsync(lock)
    finally:
        os.close(lock)
