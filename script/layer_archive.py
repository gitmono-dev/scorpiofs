"""A single bounded record stream for trusted, private rustc cache directories."""
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from write_budget import ArchiveWriter

MAGIC = b"scorpio-idle-v1\0"
OPAQUE = "user.overlay.opaque"


def transfer(src, dst, size):
    while size:
        buf = src.read(min(size, 1 << 20))
        if not buf:
            raise ValueError("truncated incremental archive")
        dst.write(buf)
        size -= len(buf)


def write_record(f, value):
    f.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")


def read_record(f):
    line = f.readline(65536)
    if not line.endswith(b"\n"):
        raise ValueError("invalid incremental record")
    return json.loads(line)


def pack_sparse(f, dest, size):
    """Skip holes in rustc dep-graph.bin instead of materializing zero pages."""
    pos = 0
    while pos < size:
        try:
            start = os.lseek(f.fileno(), pos, os.SEEK_DATA)
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise
            break
        end = min(size, os.lseek(f.fileno(), start, os.SEEK_HOLE))
        if not pos <= start < end:
            raise ValueError("invalid tmpfs extent")
        write_record(dest, [start, end])
        f.seek(start)
        transfer(f, dest, end - start)
        pos = end
    write_record(dest, None)


def unpack_sparse(src, f, size):
    pos = 0
    while (extent := read_record(src)) is not None:
        start, end = extent
        if not 0 <= pos <= start < end <= size:
            raise ValueError("invalid incremental extent")
        f.seek(start)
        transfer(src, f, end - start)
        pos = end
    f.truncate(size)


def pack(folder, dest):
    """Never archive a device payload or follow an alias outside the cache."""
    links = {}

    def visit(root):
        for p in sorted(root.iterdir()):
            st = p.lstat()
            name = str(p.relative_to(folder))
            mode = st.st_mode
            ident = st.st_dev, st.st_ino
            attrs = os.listxattr(p, follow_symlinks=False)
            opaque = ""
            if attrs:
                if attrs != [OPAQUE] or not stat.S_ISDIR(mode):
                    raise ValueError("unsupported incremental xattr")
                opaque = os.getxattr(p, OPAQUE).decode("ascii")
                if opaque not in ("x", "y"):
                    raise ValueError("invalid opaque directory")
            if mode & 0o7000:
                raise ValueError("unsupported incremental mode")
            if stat.S_ISDIR(mode):
                write_record(dest, ["dir", name, mode, st.st_mtime_ns, opaque])
                visit(p)
            elif ident in links:
                write_record(dest, ["link", name, links[ident]])
            else:
                links[ident] = name
                if stat.S_ISREG(mode):
                    sparse = st.st_size > st.st_blocks * 512
                    kind = "sparse" if sparse else "file"
                    write_record(dest, [kind, name, mode, st.st_mtime_ns, st.st_size])
                    with p.open("rb", buffering=0) as f:
                        if sparse:
                            pack_sparse(f, dest, st.st_size)
                        else:
                            transfer(f, dest, st.st_size)
                elif stat.S_ISCHR(mode) and st.st_rdev == 0:
                    write_record(dest, ["whiteout", name, mode, st.st_mtime_ns, 0])
                else:
                    raise ValueError("unexpected incremental entry")

    visit(folder)
    write_record(dest, None)


def unpack(src, folder):
    dirs = []
    links = {}
    while (record := read_record(src)) is not None:
        kind, name, *meta = record
        if not isinstance(name, str) or any(x in ("", ".", "..") for x in name.split("/")):
            raise ValueError("unsafe incremental path")
        p = folder / name
        if kind == "link":
            p.hardlink_to(links[meta[0]])
            continue
        mode, when, value = meta
        perm = mode & 0o777
        if kind == "dir":
            p.mkdir(mode=0o700)
            if value:
                if value not in ("x", "y"):
                    raise ValueError("invalid opaque directory")
                os.setxattr(p, OPAQUE, value.encode("ascii"))
            dirs.append((p, perm, when))
            continue
        if kind in ("file", "sparse") and isinstance(value, int) and value >= 0:
            with p.open("xb") as f:
                if kind == "sparse":
                    unpack_sparse(src, f, value)
                else:
                    transfer(src, f, value)
            p.chmod(perm)
        elif kind == "whiteout" and value == 0 and perm == 0:
            # Exactly OverlayFS's 0:0 marker. Never accept arbitrary devices.
            os.mknod(p, stat.S_IFCHR, 0)
        else:
            raise ValueError("invalid incremental entry")
        links[name] = p
        os.utime(p, ns=(when, when))
    if src.read(1):
        raise ValueError("trailing incremental data")
    for p, perm, when in reversed(dirs):
        os.utime(p, ns=(when, when))
        p.chmod(perm)


def checksum(f, key):
    digest = hashlib.sha256(MAGIC + key.encode("ascii"))
    for buf in iter(lambda: f.read(1 << 20), b""):
        digest.update(buf)
    return digest.digest()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(ready, cold, seal, *, budget=None):
    # Publish one checksummed object. Keep hot data until both renames and
    # the directory entry for a newly created disk slot are durable.
    with tempfile.TemporaryDirectory(dir=cold) as tmp:
        target = Path(tmp) / "archive"
        with target.open("x+b") as f:
            dst = ArchiveWriter(f, budget) if budget else f
            dst.write(bytes(32))
            with gzip.GzipFile(filename="", fileobj=dst, mode="wb", compresslevel=1, mtime=0) as z:
                write_record(z, seal)
                pack(ready / "data", z)
            dst.flush()
            f.seek(32)
            value = checksum(f, cold.name)
            f.seek(0)
            dst.write(value)
            dst.flush()
            os.fsync(f.fileno())
        os.replace(target, cold / "archive")
        sync_dir(cold)
        sync_dir(cold.parent)
    return (cold / "archive").stat().st_size


def restore(cold, ready):
    obj = cold / "archive"
    if not stat.S_ISREG(obj.lstat().st_mode):
        raise ValueError("invalid incremental archive")
    ready.mkdir(mode=0o700)
    data = ready / "data"
    data.mkdir(mode=0o700)
    with obj.open("rb") as f:
        if f.read(32) != checksum(f, cold.name):
            raise ValueError("incremental archive checksum mismatch")
        f.seek(32)
        with gzip.GzipFile(fileobj=f, mode="rb") as z:
            seal = read_record(z)
            unpack(z, data)
    (ready / "seal").write_text(seal)
    return obj.stat().st_size
