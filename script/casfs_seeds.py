"""Opt-in local, pinned Git projections for a trusted CASFS mount."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile


def projection_hash(names, rows):
    """Git tree of the *selection*, including Git's slash directory ordering."""
    root = {}
    for name in names:
        parts = os.fsencode(name).split(b"/")
        folder = root
        for part in parts[:-1]:
            folder = folder.setdefault(part, {})
        mode, oid = rows[name]
        folder[parts[-1]] = (stat.S_IFREG | mode, bytes.fromhex(oid))

    def tree(folder):
        records = []
        for name, entry in folder.items():
            directory = isinstance(entry, dict)
            mode, digest = (0o40000, tree(entry)) if directory else entry
            records.append((name + (b"/" if directory else b""),
                            b"%o %s\0" % (mode, name) + digest))
        payload = b"".join(value for _, value in sorted(records))
        return hashlib.sha1(b"tree %d\0" % len(payload) + payload).digest()

    return tree(root).hex().encode("ascii")


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def private(path):
    st = path.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077
            or st.st_uid != os.geteuid()):
        raise ValueError("expected a private CASFS seed directory")
    return st


def pinned(seeds, scope, source, parent, tree, names, rows, budget, create):
    """A verified seed stays on the mount. Only fresh forks are returned."""
    seeds = Path(seeds)
    if (not scope or seeds.resolve(strict=True) != seeds
            or seeds.is_relative_to(source) or source.is_relative_to(seeds)
            or private(seeds).st_dev != parent.stat().st_dev):
        raise ValueError("separate private seeds on this CASFS mount and scope required")
    expected = projection_hash(names, rows)
    key = hashlib.sha256(encode(["casfs-v1", scope, tree, names])).hexdigest()
    slot = seeds / key
    slot.mkdir(mode=0o700, exist_ok=True)
    private(slot)
    ready = slot / "ready"
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.lexists(ready):
            fcntl.flock(fd, fcntl.LOCK_EX)
        status = "hit"
        if not os.path.lexists(ready):
            with tempfile.TemporaryDirectory(dir=slot) as tmp:
                pending = Path(tmp) / "pending"
                pending.mkdir(mode=0o700)
                # The ordinary staging path checks Git modes, blob IDs and budget.
                result = create(pending)
                (Path(result["root"]) / "hot").rename(pending / "tree")
                Path(result["root"]).rmdir()
                if os.getxattr(pending / "tree", "casfs.hash") != expected:
                    raise ValueError("CASFS seed differs from Git projection")
                stamps = [(pending / "tree" / name).stat().st_mtime_ns for name in names]
                data = [key, result["logical_bytes"], stamps]
                (pending / "index").write_bytes(encode([data, hashlib.sha256(encode(data)).hexdigest()]))
                pending.rename(ready)
            status = "published"
        private(ready)
        index = ready / "index"
        st = index.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1 << 20:
            raise ValueError("invalid CASFS index")
        data, seal = json.loads(index.read_bytes())
        identity, size, stamps = data
        if (identity != key or hashlib.sha256(encode(data)).hexdigest() != seal
                or type(size) is not int or not 0 <= size <= budget
                or not isinstance(stamps, list) or len(stamps) != len(names)
                or any(type(x) is not int for x in stamps)
                or not stat.S_ISDIR((ready / "tree").lstat().st_mode)
                or os.getxattr(ready / "tree", "casfs.hash") != expected):
            raise ValueError("invalid CASFS projection or byte budget")
    finally:
        os.close(fd)
    return expected, size, list(zip(names, stamps)), status
