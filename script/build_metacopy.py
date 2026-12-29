"""Opt-in Linux OverlayFS metacopy for *trusted* private build outputs only.

No privileged daemon, installation or sudoers rule. The caller must already
be authorized to run the fixed, noninteractive mount command as root.
"""
import json
import os
from pathlib import Path
import subprocess
import sys


# One overlay in a short-lived, private mount namespace. In particular,
# no compiler, user-supplied executable, environment or Python module runs
# with the mount helper's privileges. Keep build arguments out of sudo logs.
_MOUNT_OUTPUT = r"""
set -eu
cd -P "$1"
[ ! -L out ] && [ ! -L out-work ] && [ ! -L merged ] || exit 1
[ ! -e out-work/work ] && [ ! -L out-work/work ] || exit 1
/usr/bin/mount -in -t overlay overlay -o \
    "lowerdir=$2,upperdir=$PWD/out,workdir=$PWD/out-work,metacopy=on,index=off,nosuid,nodev" merged
# Pin the kernel-created work directory before starting the user process.
# Deleting lower files can leave a kernel whiteout in this mode-000 directory.
exec 3<out-work/work
[ "$(/usr/bin/stat -Lc '%u:%a:%F' /proc/self/fd/3)" = '0:0:directory' ]
status=0
/usr/bin/setpriv --reuid="$3" --regid="$4" --clear-groups \
    --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all \
    -- /usr/bin/python3 -I -B "$5" "$3" "$4" "$6" 3<&- || status=$?
/usr/bin/umount -in merged
/usr/bin/chown "$3:$4" /proc/self/fd/3
exit "$status"
"""


def run(part, base, argv, env):
    if not os.getuid() or os.geteuid() != os.getuid() or os.getegid() != os.getgid():
        raise ValueError("metacopy requires an ordinary user")
    for path in (part, base):
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or path.stat().st_uid != os.getuid() or not path.is_dir()
                or any(c in str(path) for c in ",:\\\n")):
            raise ValueError("invalid local metacopy directory")
    (part / "merged").mkdir()
    # A crashed launcher must not leave credentials in a scratch file. The
    # unprivileged child reopens the caller's anonymous descriptor via procfs,
    # so sudo can close inherited FDs and the build can keep its original stdin.
    with os.fdopen(os.memfd_create("scorpio-launch"), "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump((argv, env), stream, default=os.fspath)
        stream.flush()
        request = f"/proc/{os.getpid()}/fd/{stream.fileno()}"
        return subprocess.run([
            "/usr/bin/sudo", "-n", "--", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
            "/usr/bin/unshare", "--mount", "--propagation", "private",
            "/bin/sh", "-c", _MOUNT_OUTPUT, "build-metacopy",
            part, base, str(os.getuid()), str(os.getgid()), Path(__file__).resolve(), request,
        ], env={"PATH": "/usr/bin:/bin"}, stdout=sys.stderr)


def resume():
    uid, gid = map(int, sys.argv[1:3])
    if (not uid or os.getresuid() != (uid,) * 3 or os.getresgid() != (gid,) * 3
            or not os.path.ismount("merged")):
        raise RuntimeError("expected unprivileged credentials and a mounted output")
    argv, env = json.loads(Path(sys.argv[3]).read_bytes())
    os.execve(argv[0], argv, env)


if __name__ == "__main__":
    resume()
