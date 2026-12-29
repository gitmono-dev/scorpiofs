#!/usr/bin/env python3
"""A complete Buck2 artifact plus a bounded, disposable local working copy.

This adapter never makes a cache hit depend on a tmpfs path. The compressed
driver and receipt are declared Buck2 inputs. A cold reader can recover either
after the working mount has been replaced. Only use a trusted, frozen Linux experiment.
"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import tempfile

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_action as ac
from crate_session import CrateStore
import stage1_action


ZSTD = Path("/usr/bin/zstd")
FORMAT = "scorpio-driver-zstd-1"
MAX_FILE = 480 * 1024**2
MIB = 2**20
LIBRARY = re.compile(r"lib[A-Za-z0-9_.-]+\.so\Z")


def require(test, reason):
    if not test:
        raise ValueError(reason)


def memory_dir(cache):
    return Path(cache) / "driver-window"


def attach(cache, scope, platform):
    """The harness owns this mount namespace. Never mount over a live slot."""
    mount = Path("/proc/self/ns/mnt")
    require(
        os.geteuid() != 0
        and os.environ.get("SCORPIO_PARENT_MNT")
        and os.readlink(mount) != os.environ["SCORPIO_PARENT_MNT"]
        and not any(
            " shared:" in line.partition(" - ")[0]
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
        ),
        "expected an isolated user and mount namespace",
    )
    root = memory_dir(cache)
    require(
        root == root.resolve()
        and root.parent.stat().st_uid == os.geteuid()
        and root.parent.stat().st_mode & 0o077 == 0,
        "private cache required",
    )
    root.mkdir(mode=0o700, exist_ok=True)
    require(not root.is_mount() and not any(root.iterdir()), "not an empty mount point")
    sp.run(
        [
            "/usr/bin/mount",
            "-t",
            "tmpfs",
            "-o",
            "size=1024M,mode=0700,nodev,nosuid",
            "tmpfs",
            root,
        ],
        check=True,
    )
    (root / "authority").write_text(ac.key([scope, platform]))


@contextmanager
def lease(plan, name):
    root = memory_dir(plan["cache"])
    require(
        root.resolve() == root
        and root.is_mount()
        and any(
            row.split()[4] == str(root) and " - tmpfs " in row
            for row in Path("/proc/self/mountinfo").read_text().splitlines()
        ),
        "expected a private tmpfs",
    )
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        meta = os.fstat(fd)
        fs = os.fstatvfs(fd)
        require(
            meta.st_uid == os.geteuid()
            and stat.S_IMODE(meta.st_mode) == 0o700
            and fs.f_blocks * fs.f_frsize <= 1024 * MIB,
            "unbounded or shared working directory",
        )
        fcntl.flock(fd, fcntl.LOCK_EX)
        require(
            (root / "authority").read_text() == ac.key([plan["scope"], plan["platform"]])
            and set(os.listdir(fd)) <= {"authority", name},
            "wrong scope or unowned resident",
        )
        yield root
    finally:
        os.close(fd)


def codec(plan):
    require(plan["zstd_sha256"] == ac.digest(ZSTD.resolve(strict=True)), "pinned zstd changed")


def context(plan):
    return ac.key(CrateStore(Path(plan["cache"]), plan["scope"], plan["platform"]).context)


def validate(plan, archive, dep):
    codec(plan)
    name = dep["name"]
    require(
        dep["key"] == plan["root"]
        and dep["context"] == context(plan)
        and LIBRARY.fullmatch(name)
        and archive.name == name + ".zst"
        and dep["encoding"] == FORMAT
        and 0 < dep["size"] <= MAX_FILE
        and re.fullmatch("[0-9a-f]{64}", dep["sha256"])
        and ac.regular(archive.resolve(strict=True)).st_size == dep["packed_size"],
        "wrong driver artifact or authority",
    )


def pack(lib, archive, dep):
    require(
        0 < dep["size"] <= MAX_FILE and dep["size"] == ac.regular(lib).st_size,
        "unexpected driver size",
    )
    with archive.open("xb") as f:
        sp.run(
            [ZSTD, "-q", "-T4", "-1", "--check", "-c", "--", lib], stdout=f, env={}, check=True
        )
    archive.chmod(0o444)
    return dict(
        dep, encoding=FORMAT, packed_sha256=ac.digest(archive), packed_size=archive.stat().st_size
    )


def unpack(archive, dest, dep):
    """Never expose an interrupted, oversized or nonmatching expansion."""
    require(
        0 < dep["size"] <= MAX_FILE
        and ac.digest(archive.resolve(strict=True)) == dep["packed_sha256"],
        "invalid cold driver",
    )
    count = 0
    digest = hashlib.sha256()
    with (
        dest.open("xb") as fp,
        sp.Popen(
            [ZSTD, "-q", "-d", "--memory=128MB", "-c", "--", archive], stdout=sp.PIPE, env={}
        ) as proc,
    ):
        try:
            for chunk in iter(lambda: proc.stdout.read(MIB), b""):
                count += len(chunk)
                require(count <= dep["size"], "oversized driver")
                digest.update(chunk)
                fp.write(chunk)
            require(
                proc.wait() == 0 and count == dep["size"] and digest.hexdigest() == dep["sha256"],
                "incomplete or corrupt driver",
            )
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            raise
    dest.chmod(0o444)


def replaceable(raw):
    if not raw.exists() and not raw.is_symlink():
        return False
    info = ac.regular(raw)
    require(
        info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o444,
        "not a managed working copy",
    )
    return True


def prepare(root, archive, dep):
    # The single slot belongs to one driver and one coordinator. The former
    # generation remains intact until the new generation passes all checks.
    raw = root / dep["name"]
    if replaceable(raw) and raw.stat().st_size == dep["size"] and ac.digest(raw) == dep["sha256"]:
        return raw
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        f = Path(tmp) / dep["name"]
        unpack(archive, f, dep)
        f.replace(raw)
    return raw


@contextmanager
def resident(plan, archive, dep):
    validate(plan, archive, dep)
    with lease(plan, dep["name"]) as root:
        raw = prepare(root, archive, dep)
        before = stage1_action.file_identity(raw)
        yield raw
        require(stage1_action.file_identity(raw) == before, "working copy changed within lease")


def produce(plan, key, archive, receipt):
    codec(plan)
    name = archive.name.removesuffix(".zst")
    require(LIBRARY.fullmatch(name) and name != archive.name, "unsupported driver filename")
    with lease(plan, name) as root, tempfile.TemporaryDirectory(dir=root) as tmp:
        raw = Path(tmp) / name
        side = Path(tmp) / "driver.json"
        stage1_action.driver(plan, key, raw, side)
        dep = pack(raw, archive, json.loads(side.read_bytes()))
        validate(plan, archive, dep)
        replaceable(root / name)
        raw.replace(root / name)
        receipt.write_bytes(ac.encode(dep))


def main():
    mode, source, *args = sys.argv[1:]
    plan = json.loads(Path(source).read_bytes())
    if mode == "driver":
        key, archive, receipt = args
        if plan.get("instrument"):
            with (Path("logs") / ("driver-" + str(os.getpid()))).open("xb") as log:
                os.dup2(log.fileno(), 1)
                log.write(b'{"runner":"driver"}\n')
                log.flush()
        produce(plan, key, Path(archive), Path(receipt))
    elif mode in ("bridge", "activate"):
        import rustc_boundary

        archive = Path(args[0])
        dep = json.loads(Path(args[1]).read_bytes())
        with resident(plan, archive, dep) as rustc_driver:
            sys.argv[3] = str(rustc_driver)
            rustc_boundary.main()
    else:
        raise ValueError("only the producer and public readers accept packed drivers")


if __name__ == "__main__":
    main()
