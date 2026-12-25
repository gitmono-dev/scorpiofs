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
| Producer, checked input projection (unless using `--tmpfs-inputs`), immutable build base, rolling copy and update generation records | Original scratch, base and state filesystems |
| Scoped crate/action cache, exported binaries and logs | Existing caller-selected directories |
| Optional rustc private incremental deltas | Same tmpfs mount as the Upper |

Only the build controllers change. General ScorpioFS mounts do not inherit
this setting. Keep the real source and state on persistent storage.
`update_worktrees.py` still captures its supported source changes and
publishes a generation after success. A failed or interrupted build can
lose private work. Never keep the sole copy of a valuable edit in tmpfs.

## Staging read-only source inputs

Add `--tmpfs-inputs DIR` to `build_view.py` to stage the temporary verified
source tree once per invocation on a bounded tmpfs. The default staging
directory stays under `--parent`. A hit in `--base-cache` skips production
of the build base, but each invocation still checks and materializes the
authorized inputs. With many short invocations these temporary files can
reach disk before cleanup. This option keeps that traffic off the parent
device. It does not skip Git checks or cache source content across calls.

Use an existing private directory (mode 0700, owned by the build user)
outside the source, base cache, layer store and private incremental layers.
For example, add these arguments to an existing shared build invocation:

```sh
--tmpfs-inputs "$inputs" --tmpfs-upper "$uppers" --tmpfs-min-free 536870912
```

The two options work independently. Separate bounded mounts keep source
staging out of the upper pool's eviction watermarks. Both count towards
host and cgroup memory use. On a shared mount, the combined allocations
affect both free space and the idle monitor. The minimum-free check is for
consumer uppers and does not reserve input space. Allow for page rounding
of each file and enough inodes in addition to the logical `--max-bytes`
budget. A tmpfs may use swap unless the host provides a noswap mount.

The controller binds the verified tree read-only for the build, restores
input timestamps on a base hit and removes the temporary tree on exit.
An unavailable or full input mount fails the build without silently
falling back to disk. Omit the option to return to the original behavior.
The JSON field `input_storage` is `parent`, `tmpfs` or `casfs`. The option
is mutually exclusive with `--casfs-parent`. Persistent update generations
in `update_worktrees.py` keep their existing storage and reuse semantics.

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

Without a disk tier the private deltas can survive separate invocations
for the life of this pool. They disappear when it is unmounted or the machine reboots. Keep
using disk mode for incremental persistence across a reboot. Plan for old
profiles to accumulate until operators remove them with all clients idle.

## Automatic idle spill and restore

For long-lived builders run one foreground monitor as the **ordinary build
user**. Use one dedicated pair of directories for a trusted pool. Keep them
out of the repository, build base, state, log and action cache. Do not share
the same disk directory between different live pools. Prepare the tmpfs
pool as above. On a local ext4, XFS or Btrfs volume create the store once.

```sh
store="$HOME/.cache/scorpio/rustc-idle"
mkdir -p -m 700 "$store"
python3 -B script/idle_layers.py --private-layers "$pool/layers" \
    --layer-store "$store" --idle-seconds 900 --poll-seconds 30
```

Supervise this process for the lifetime of the pool. With `--once` it scans
once and returns nonzero on a spill error. The controller never starts a
detached daemon. Without a monitor it can still read existing archives.
Stop the monitor and consumers before unmounting. Neither a shutdown hook
nor a system service is installed.

Use the same directories in the existing shared build command before
the command separator. For example, add these options for two forks.

```sh
--tmpfs-upper "$pool/views" --tmpfs-min-free 8589934592 \
--private-layers "$pool/layers" --layer-store "$store" \
--workspace-id fork-a --workspace-id fork-b \
--layer-profile "$pinned_consumer_recipe" \
--incremental-dir x86_64-unknown-linux-gnu/stage1-rustc/x86_64-unknown-linux-gnu/release/incremental
```

* The monitor considers only sealed, unleased slots from that store. The
  idle clock starts when the controller publishes the successful slot. A
  running build holds the lease even between edits. A different recipe,
  base, workspace identity, device or store inode starts a different slot.
  The first run after opting in starts cold. Keep one stable, authorized
  ID per workspace and pin the consumer inputs as described in the README.
* A scan skips locked slots. The monitor checks the seal and writes a
  compressed archive on the disk volume. It binds the checksum to the slot,
  syncs the file, replaces the archive atomically and syncs its directory
  and parent before retiring the tmpfs copy. The age uses wall clock time.
  A clock adjustment can affect scheduling. A steady workload may keep
  many slots resident. This policy enforces no hard memory or disk quota.
* The next controller waits for any in-progress transfer and unpacks into
  private, unmounted scratch. It verifies the archive and reconstructed
  seal before invoking a consumer. A successful group replaces the hot
  state and removes its old archive. The archive survives a restore error
  or a failed consumer. There is no long-term backup of **active** slots.
  Reboot, a failed hot build or an interrupted transfer may leave a cold
  slot or a temporary file. Clean up obsolete profiles only while idle.
* Only the configured incremental deltas move. Hard links, nanosecond
  modification times, regular modes, sparse data extents, OverlayFS 0:0
  whiteouts and user opaque directory flags are supported. The monitor
  uses SEEK_DATA and SEEK_HOLE for sparse files. Unknown xattrs stop eviction
  and leave the hot copy in place. A kernel that forbids reconstructing
  whiteouts can refuse reactivation. The monitor logs per-slot errors.
  Trusted private directories are required. Checksums detect damage but
  provide no authentication against a malicious user with write access.
* JSON events include `spilled`, `archived_bytes`, `busy`, `errors` and
  scan `seconds`. The controller reports `disk_restored`, `archive_bytes`
  and `restore_s` under `layers`. Restore time covers loading and checking
  the selected hot and disk slots, excluding lock waits. An archive hit
  does not guarantee that rustc will reuse any particular query.

### Adaptive eviction and paced writes

The existing fixed idle timer stays the default. To keep private increments
in memory while the pool and machine have room, run this monitor **instead
of** the fixed timer. Use the same private paths as the build controller.

```sh
python3 -B script/idle_layers.py --private-layers "$pool/layers" \
    --layer-store "$store" --idle-seconds 900 --poll-seconds 30 \
    --adaptive --memory-high-percent 85 --memory-low-percent 75 \
    --pool-high-percent 80 --pool-low-percent 65 --write-mib-s 12
```

Each completed build publishes a new timestamp. The monitor never evicts
an active lease or a slot younger than `--idle-seconds`. Among eligible
slots it tries the oldest first, takes the same nonblocking locks as the
fixed policy and checks eligibility again. It samples three signals.

| Signal | Pressure estimate |
|---|---|
| Host | 100 × (1 − MemAvailable / MemTotal) |
| cgroup v2 | Maximum over the monitor's visible ancestry of (memory.current − inactive_file) / min(finite memory.high, memory.max), in percent |
| tmpfs | Allocated or unavailable blocks / capacity, in percent |

Run the monitor in the same cgroup as the workload, or a shared limited
ancestor. A separate service in another subtree cannot see the builder's
private limits. Unbounded cgroups and size-unlimited tmpfs mounts without
a capacity are omitted. The host signal remains available. This estimate
does not predict the next allocation, reclaim speed or OOM.

Reaching any high watermark enables eviction. The monitor checks pressure
after each transfer and stays active until every measured signal reaches
its low watermark or below. Watermark pairs must satisfy
`0 < low < high <= 100`. Keep the foreground monitor running to retain
hysteresis across polls. Optional `--max-idle-seconds 86400` also expires
very old slots under light load. Without it adaptive mode can keep them
indefinitely. A one-shot scan has no previous pressure state. Monitor
processes using this version take an exclusive lock on the pool directory.

`--write-mib-s` works with either policy. It paces the compressed byte stream,
including the header and final checksum rewrite, with one monotonic budget
across all slots and scans of this monitor. No long-idle credit is saved.
Each burst is limited to 64 KiB or one tenth of a second's budget, whichever
is smaller, with a minimum of one byte. No limit is enabled by default.
A low rate can extend the time an activation waits for a transfer already
in progress. The OS can batch buffered writes at fsync. Metadata, journal
traffic, other pools, compilers and restores are outside this byte limit.
Measure the backing device before choosing the rate.

Adaptive events include `initial` and `levels` percentages, `pressure`
after the scan, and the existing counts. Limited writes add
`written_bytes` and `throttle_s`. The latter is the time the monitor
slept, not extra foreground wall time. The controller API and on-disk
archive format are unchanged. To roll back, stop this monitor and restart
the previous command on the same pool. The new options are unnecessary
for reading existing archives.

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
