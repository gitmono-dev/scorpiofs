"""Optional consumer storage. Never mount or resize a host filesystem here."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile

from build_policy import private_dir


def options(parser):
    parser.add_argument("--tmpfs-upper", type=Path,
                        help="existing private directory on tmpfs for all consumer uppers")
    parser.add_argument("--tmpfs-min-free", type=int, default=0, metavar="BYTES",
                        help="require this much free space on tmpfs before each group")


def mount_id(folder):
    info = subprocess.check_output(
        ["/usr/bin/findmnt", "-rn", "-o", "ID,FSTYPE", "-T", folder], text=True)
    identity, kind = info.split()
    if kind != "tmpfs":
        raise ValueError("expected tmpfs for consumer upper storage")
    return int(identity)


def input_dir(args):
    """An explicit, bounded scratch location for the verified source lower."""
    private_dir(args.tmpfs_inputs)
    folder = args.tmpfs_inputs.resolve(strict=True)
    if any(c in str(folder) for c in ",:\\\n"):
        raise ValueError("invalid tmpfs input path")
    for path in (args.source, args.base_cache, args.private_layers, args.layer_store):
        if path is not None:
            other = path.resolve(strict=True)
            if folder.is_relative_to(other) or other.is_relative_to(folder):
                raise ValueError("keep tmpfs inputs separate from source, base and private layers")
    mount_id(folder)
    st = os.statvfs(folder)
    if not st.f_blocks or not st.f_bavail or (st.f_files and not st.f_favail):
        raise ValueError("tmpfs inputs require bounded storage with free space and inodes")
    return folder


def validate(args, work, base_cache):
    parent = args.tmpfs_upper
    if args.tmpfs_min_free < 0 or (args.tmpfs_min_free and parent is None):
        raise ValueError("--tmpfs-min-free needs --tmpfs-upper and a nonnegative byte count")
    if parent is None:
        return work
    private_dir(parent)
    parent = parent.resolve(strict=True)
    if any(c in str(parent) for c in ",:\\\n"):
        raise ValueError("invalid tmpfs upper path")
    for path in (args.source, base_cache, getattr(args, "state", None)):
        if path is not None:
            other = Path(path).resolve(strict=True)
            if parent.is_relative_to(other) or other.is_relative_to(parent):
                raise ValueError("keep tmpfs scratch separate from source, base and state")
    identity = mount_id(parent)
    if args.private_layers is not None and mount_id(args.private_layers) != identity:
        raise ValueError("private layers need the same tmpfs mount as --tmpfs-upper")
    args.tmpfs_upper = parent
    return parent


def check_space(args, folder):
    st = os.statvfs(folder)
    free = st.f_bavail * st.f_frsize if st.f_blocks else None
    if args.tmpfs_min_free and (free is None or free < args.tmpfs_min_free):
        raise ValueError("insufficient measured free bytes on upper tmpfs")
    if st.f_files and not st.f_favail:
        raise ValueError("no free inodes on upper tmpfs")
    return dict(capacity_bytes=st.f_blocks * st.f_frsize or None, free_bytes=free,
                free_inodes=st.f_favail if st.f_files else None)


@contextmanager
def consumers(args, work):
    """Leave the producer, base, generation pointer and lower on the original device."""
    if args.tmpfs_upper is None:
        yield work
        return
    with tempfile.TemporaryDirectory(dir=args.tmpfs_upper, prefix="scorpio-upper-") as tmp:
        root = Path(tmp)
        mount_id(root)
        check_space(args, root)
        yield root
