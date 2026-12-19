# Linux tmpfs storage for ScorpioFS build views

`--tmpfs-upper DIR` on `build_view.py` or `update_worktrees.py` selects an
already mounted tmpfs for the consumer scratch directories. It works with
the standard user-namespace OverlayFS path and the optional trusted
`--metacopy` helper. A single bounded mount can serve all 16 consumers.
Each view still gets its own writable directories. Without this flag the
controller uses its original storage.

| Data | Location with this option |
|---|---|
| Consumer source and output Upper, their OverlayFS workdirs and private Cargo home | Per-view directories on the specified tmpfs |
| Independent consumer outputs without an output lower | Same tmpfs |
| Producer, checked input projection, immutable build base, rolling copy and update generation records | Original scratch, base and state filesystems |
| Scoped crate/action cache, exported binaries and logs | Existing caller-selected directories |
| Optional rustc private incremental deltas | Same tmpfs mount as the Upper |

Only the build controllers change. General ScorpioFS mounts do not inherit
this setting. Keep the real source and state on persistent storage.
`update_worktrees.py` still captures its supported source changes and
publishes a generation after success. A failed or interrupted build can
lose private work. Never keep the sole copy of a valuable edit in tmpfs.

## Provision a pool

The build process runs as an ordinary user. An administrator can mount
one dedicated pool. Example for an otherwise idle 512 GiB Linux builder
with a sufficiently large memory cgroup and a kernel supporting `noswap`

```sh
pool=$(sudo mktemp -d /run/scorpio-upper.XXXXXXXX)
opts="mode=0700,uid=$(id -u),gid=$(id -g),nosuid,nodev,noswap"
sudo mount -t tmpfs -o "$opts,size=32G,nr_inodes=2000000" tmpfs "$pool"
findmnt -T "$pool" -o TARGET,FSTYPE,OPTIONS
df -h "$pool"
df -i "$pool"
mkdir -m 700 "$pool/views" "$pool/layers"
```

These commands do not change fstab or the system /dev/shm mount.
Use a different private pool per trust boundary. Keep the parent directory
owned by the build UID and inaccessible to group and other users. The
tmpfs needs extended attributes and valid directory entry types. A
`noexec` mount can interfere with builds that execute staged tools.
`noswap` requires Linux 6.4 or later or a backport. Omit it at initial
mount on older kernels and account for possible swap traffic. Changing
the swap policy requires a new mount.

Add the following before the command separator of an existing controller
invocation. The optional minimum is expressed in bytes.

```sh
--tmpfs-upper "$pool/views" --tmpfs-min-free 8589934592
```

Keep `--parent` and `--base-cache` on their existing filesystem. For
[private incremental reuse](../script/README.md#private-rustc-incremental-layers)
use `--private-layers "$pool/layers"` with the normal workspace IDs, paths
and profile. Both must be on the same mount because the lease transfers
verified OverlayFS deltas by atomic rename. Bind mounts with distinct
mount IDs cannot be used for this transfer. A disk cache cannot be moved
across devices by simply copying an Upper. Whiteouts, links and metadata
carry overlay semantics.

The private deltas can survive separate invocations for the life of this
pool. They disappear when it is unmounted or the machine reboots. Keep
using disk mode for incremental persistence across a reboot. Plan for old
profiles to accumulate until operators remove them with all clients idle.

## Sizing and capacity

* Start with a measured peak under the target concurrency, include retained
  deltas and other tenants, then leave headroom. The 32 GiB example is a
  starting budget shared across consumers. Mounting it does not reserve
  32 GiB. Do not multiply the same budget by the worktree count.
* The kernel default is usually 50% of physical RAM per tmpfs if no size
  is given. An explicit `size=` can exceed 50%. For example, `size=320G`
  would allow an individual mount to exceed the default on a 512 GiB
  machine. That leaves far less headroom for compilers and other services
  if the pool fills. Avoid `size=0` and `nr_inodes=0` on shared hosts.
  Those disable the corresponding per-mount accounting limit only. Neither
  changes physical RAM, swap, container or cgroup limits.
* `--tmpfs-min-free` is a preflight check at setup and before each group.
  It cannot reserve blocks against concurrent jobs. A positive threshold
  rejects a filesystem that cannot report a bounded available size.
  `batch_results[].tmpfs` or the update result's `tmpfs` reports the
  pre-group capacity, free bytes and free inodes. Null means unreported.
  The usual `private_bytes` covers allocated private output blocks, not
  the entire pool or its peak. Monitor the mount with `df` and `df -i`.
  On insufficient space or inode exhaustion the build can fail with
  ENOSPC. No automatic switch to a different device is attempted.
* Track `MemAvailable`, memory pressure and the workload's effective
  cgroup limits including ancestors. On cgroup v2, tmpfs counts against
  memory. `memory.high` throttles under pressure and `memory.max` can
  trigger a cgroup OOM. Keep space for peak rustc and linker memory,
  FUSE processes, memory-backed files and the system. A larger filesystem
  limit cannot provide that memory. Reduce concurrency or select disk
  mode if the budget is too small. A filesystem free-space check cannot
  prevent OOM.

To raise the ceiling on the example pool while retaining its swap policy,
or to release it after all users and mounted views are gone

```sh
sudo mount -o "remount,$opts,size=64G,nr_inodes=4000000" "$pool"
df -h "$pool"
df -i "$pool"
# Only after all consumers exit and any needed data is exported:
sudo umount "$pool"
sudo rmdir "$pool"
```

## Offline checks

```sh
python3 -B -m unittest discover -s script -p 'test_*.py' -k tmpfs -v
```

On trusted Linux hosts with passwordless permission for the existing
mount helpers, set `SCORPIO_TEST_METACOPY=1` and
`SCORPIO_TEST_TINY_TMPFS=1` to exercise metacopy and a deliberately full
4 MiB mount in an isolated namespace. The ordinary tests use an isolated
temporary subdirectory under /dev/shm.

References

- [Kernel tmpfs limits, swapping and remount](https://docs.kernel.org/filesystems/tmpfs.html)
- [OverlayFS upper and workdir requirements](https://docs.kernel.org/filesystems/overlayfs.html)
- [Memory control for cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- [Linux tmpfs(5) mount options](https://man7.org/linux/man-pages/man5/tmpfs.5.html)
