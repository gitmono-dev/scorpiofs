# Test & performance scripts

Helper scripts for local development, load generation, and performance
measurement. None of them are required to build or run ScorpioFS, and none use
developer-local paths (test data is created under `/tmp`).

| Script | Purpose | Run |
|---|---|---|
| `mktestdirs.sh` | Create empty scratch dirs for overlay/FUSE experiments. | `script/mktestdirs.sh` |
| `run.sh` | Generate a small deep directory tree (10 × 1 MB files) under `/tmp`. | `script/run.sh` |
| `run_1000_files.sh` | Generate a larger tree (~1000 files) under `/tmp`. | `script/run_1000_files.sh` |
| `test_installer.sh` | Exercise installer input and safety validation without system changes. | `script/test_installer.sh` |
| `test_installer_systemd.sh` | Verify generated mount cleanup and upgrade restart using mocked systemd commands. | `sudo script/test_installer_systemd.sh <version> <release-url> <test-root>` |
| `fuse_test.py` | Python FUSE throughput/latency benchmark with plots. | `python3 script/fuse_test.py --help` |
| `log_analysis.py` | Extract abnormal/unmatched request IDs from a ScorpioFS log (writes `output.txt`). | `python3 script/log_analysis.py` |

## Read benchmark (integrated as a cargo example)

The former `script/run.rs` is now a first-class cargo target at
[`examples/fs_read_perf.rs`](../examples/fs_read_perf.rs). It walks a directory
and reports directory-load, `stat`, and read timings — run it against a native
path and against a ScorpioFS/FUSE mount to compare:

```bash
# 1. generate a test tree
script/run.sh                       # creates /tmp/test_<timestamp>/...

# 2. measure (native, then via a mount)
cargo run --release --example fs_read_perf -- /tmp/test_<timestamp>
```

The Python scripts need `matplotlib`, `seaborn`, and `numpy`
(`pip install matplotlib seaborn numpy`).

## Batched Git blob prefetch (optional)

For a trusted local Git clone made with `--filter=blob:none --no-checkout`,
supply exact paths before checking out a sparse selection. Run from the
ScorpioFS repository with Python 3.9+ and a Git server that accepts object IDs.

```sh
printf '%s\n' src/main.rs src/lib.rs | python3 script/prefetch_git_blobs.py /path/to/clone --revision HEAD
python3 script/test_prefetch_git_blobs.py
```

Use one literal repository-relative blob path per line with LF endings. Directories,
submodules, wildcards as patterns and newline-containing names are unsupported.
The helper resolves the revision once, includes tracked ancestor
`.gitattributes` files and requests missing object IDs from the clone's
`origin` in a single Git fetch. A second run reports zero requested objects
when everything is already present. Split large selections into batches of at
most 4,096 names and 128 KiB including ancestors and argument terminators.
The helper does not set sparse patterns or check out files. Check out the same
revision with your normal Git commands. It operates only on the Git object
database. The MST/2 client and its verified directory and content caches
remain independent.

## One build base per batch (Linux experiment)

`build_view.py` stages a fixed set of authorized regular files with
`stage_hot_view.py`, runs one producer, then starts N isolated views of the
same paths. Each consumer runs the build command again so Cargo can check
freshness. An optional driver can make repeated edits in that view.
By default, all build state is disposable. Edits stay inside the view.

Run as an ordinary user with Python 3.11+, Git, util-linux, GNU du, and a
kernel allowing unprivileged user namespaces and OverlayFS with userxattr.
Use a trusted source, a private local parent outside it, a fixed toolchain,
and a complete, self-contained input list. Run only trusted, foreground
commands with no background writers. Namespace mounts and per-view paths
prevent accidental write-through. They do not isolate hostile jobs running
under the same host identity. If these constraints are not met, keep the
existing per-workspace build path.

For example, in a small dependency-free Rust binary project named `probe`
with a committed lockfile, use the following from the ScorpioFS repository.
`src` may instead point to its matching fixed ScorpioFS mount.

```sh
repo=/path/to/probe
src="$repo"
tmp=$(mktemp -d)
tree=$(git -C "$repo" rev-parse 'HEAD^{tree}')
printf '%s\n' Cargo.toml Cargo.lock src/main.rs > "$tmp/paths"
export RUSTUP_TOOLCHAIN=$(rustup show active-toolchain | cut -d' ' -f1)
python3 -B script/build_view.py --repo "$repo" --tree "$tree" --source "$src" \
  --parent "$tmp" --paths "$tmp/paths" --workspaces 4 --artifact debug/probe \
  --tool "$(rustup which rustc)" --tool "$(rustup which cargo)" \
  -- cargo build --offline --locked
```

Add `--independent` before `--` for N fresh targets. Add
`--after 'python3 /absolute/path/to/driver.py'` to run a driver in each
consumer after its first successful build. It receives the zero-based
`SCORPIO_VIEW_INDEX`, the private `CARGO_HOME` and `CARGO_TARGET_DIR`, and
the private source tree as its working directory. Use fixed absolute tool
paths or explicitly pin the toolchain before changing directories. Standard
output is a single JSON result. Build and driver output goes to stderr.

* Inputs are only the listed files. Provide a complete recipe, including
  vendored dependencies when needed. The producer sees read-only sources.
  Tool files listed with `--tool` are fingerprinted around the build.
  This does not establish a hermetic build or validate omitted inputs.
* Only one producer exists in this invocation. After success, the controller
  checks the required output and records file hashes, modes, mtimes and
  internal hard links. It rejects symlinks, special files, external hard
  links and overlay metadata. A same-filesystem rename precedes fan-out.
  Consumers bind the lower read-only, write to separate upper directories,
  and drop namespace capabilities before invoking the recipe.
* Without a base cache, all outputs are temporary. Failed batches emit
  no success result. A fresh run never discovers a crashed run's scratch
  directory. A forced kill may leave scratch data. Cleanup is local to the
  run on normal exit.
* `stage_s` measures validated input projection. `prepare_s` includes it
  plus tool checks and any producer. `total_s` ends after the last consumer
  and final verification. `output_bytes` counts allocated blocks for build
  outputs only, with hard links deduplicated. It excludes source, Cargo
  homes, mount workdirs, peak memory and the trailing disk sample.
* `--read-jobs` selects 1–16 readers (batch default 8, standalone hot
  staging default 1). All readers charge a single byte budget before
  reading. Jobs finish or cancel before cleanup or publication. No module
  installation, daemon configuration or system-wide mount is needed.

Run `python3 -B -m unittest discover -s script -p 'test_*view.py'`.

### Publishing lazy directory hints in the background (opt-in)

For a source tree mounted by ScorpioFS, start the owning daemon with
`scorpio serve --workspace-async-hints` before creating a lazy workspace.
The default remains synchronous. The flag only affects the best-effort
disk cache of verified subdirectory pages. The root, full delivery, proof
and lease checks, the Git input manifest and build-base validation keep
their existing behavior.

This can reduce input staging time when independent lookups spend time
waiting for cache writes. An admitted writer retains the original store,
byte credits, directory miss ownership and one of four process-wide job
slots through IO. The file is still synced and renamed atomically. A busy
writer pool can skip more hints, so a later workspace may fetch more
metadata. A successful lookup does not promise persistence of these hints.
Compare `stage_s` and subsequent metadata requests on your workload. Omit
the flag on the next daemon start to switch back.

### Sharing output data on metadata changes (opt-in)

On Linux, the input reader now pins directories with `O_PATH` and reads up
to 16 siblings per task. Leaf opens still reject symlinks. Every file must
match the selected Git blob and executable bit, fit the shared byte budget
and pass the destination readback. This optimization needs no privileges.

A separate switch, `--metacopy`, reduces disk traffic when a tool such as
Rust bootstrap hard-links a large inherited file into a private sysroot.
Add it before `--` in the shared example above. On supported OverlayFS
kernels the upper file can refer to the lower data until a real data write.
New files, rewrites and truncation still consume private space. The JSON
field `metacopy` indicates use of this mount mode. The producer cache
key stays the same. Performance history is kept separate.

* Off by default. Only shared consumers use the extra mount. Independent
  builds and the producer do not use sudo. The main ScorpioFS service and
  ordinary mounts are unchanged.
* Use on a trusted private Linux host with an existing noninteractive
  sudo authorization, `/proc`, memfd support and a compatible local
  filesystem. Linux does not support this mode with `userxattr` on the
  tested kernel. The helper uses `sudo -n` to create a private mount
  namespace, mount one output overlay with `nosuid,nodev` and clean up
  its work directory on exit. Never grant a sudoers exception for this
  command. Keep ancestors, lower, upper and work directories trusted and
  free of other writers. Do not run untrusted builds.
* The helper clears groups and drops to the invoking UID and GID before
  reading the build request from an anonymous file or executing any project
  code. Commands requiring supplementary groups may fail. If setup fails,
  the batch reports an error. Omit the flag to use ordinary copy-up.
  A killed mount helper may leave root-owned scratch files.
* Test the privileged path explicitly on a suitable host with
  `SCORPIO_TEST_METACOPY=1 python3 -B -m unittest discover -s script -p 'test_build_view.py'`.
  The test checks allocation upon linking, data copy-up on first write,
  deletion of inherited files, isolation, reuse and cleanup.

### Persistent build bases (opt-in)

For trusted repeated builds, create one private directory per project and
authorization domain, on the same local filesystem as `--parent` and outside
the source. Use the same directory and scope across invocations. For example,
after setting the variables in the example above, run this with two different
checkouts of the same tree and the same shell environment.

```sh
cache=$(mktemp -d "$tmp/bases.XXXXXXXX")
build_views() {
  python3 -B script/build_view.py --repo "$repo" --tree "$tree" --source "$1" \
    --parent "$tmp" --paths "$tmp/paths" --workspaces "$2" --artifact debug/probe \
    --tool "$(rustup which rustc)" --tool "$(rustup which cargo)" \
    --base-cache "$cache" --cache-scope probe-linux-v1 --strategy "$3" \
    -- cargo build --offline --locked
}
build_views "$src" 4 shared
git -C "$repo" worktree add --detach "$tmp/second" HEAD
build_views "$tmp/second" 1 auto
```

* Use an existing directory owned by the invoking user, mode 0700. Provide
  `--cache-scope` as a non-secret identifier for the project, access boundary
  and version of external build inputs. Change it when any otherwise
  untracked dependency, system library, compiler configuration, host feature
  or permission changes. Pin every external recipe, tool and configuration
  file with `--tool`. Builds must be reproducible from these fixed inputs.
  The full inherited build environment is hashed conservatively, except for
  paths set by the controller. Use a stable, minimal environment. Only
  trusted builds by a single user are supported. The cache is not a sandbox.
* Every run stages and verifies all current source inputs first. The key
  covers the Git tree, exact selected paths, file modes, SHA-256 content,
  artifact, producer argv, tool paths and digests, scope and host identity.
  Workspace count and the consumer-only `--after` hook do not change it.
  Source and build paths remain stable across invocations via private bind
  mounts. On a hit the controller restores the original source times on the
  freshly validated projection only. It never rewrites Cargo fingerprints.
* Per-key locking serializes cold producers. A successful producer publishes
  a sealed base plus its manifest by same-filesystem directory rename.
  Consumers use read-only lowers and private upper directories. Every hit
  verifies the manifest and rehashes the base before use. Each batch checks
  it again after all consumers finish. A corrupt generation is an error.
  A failed producer publishes nothing. Failed consumer edits never enter
  the base. A forced kill can leave unreferenced staging files.
* With the cache enabled, `--strategy auto` prefers a matching base even for
  one consumer. On a miss normal cold selection still applies. Use
  `--strategy shared` to seed a new base explicitly. `--independent` bypasses
  reuse. Warm timings are excluded from cold strategy training. There is no
  automatic eviction. Keep the cache private and quiesce all users before
  moving or removing an obsolete or corrupt generation.
* The JSON fields `cache_status` (disabled, unused, published or hit),
  `cache_key`, `cache_wait_s`, `base_bytes` and `private_bytes` distinguish
  the one persistent output from all per-view output blocks.
  `output_bytes = base_bytes + private_bytes` within a batch. Count each
  key only once across batches. The manifest and empty mountpoint add
  a small amount of disk space. By default, only the clean base persists.
  New views can opt in to private compiler state as described below.

### Optional tmpfs uppers

Pass `--tmpfs-upper DIR` to `build_view.py` or `update_worktrees.py` to
place consumer source and output uppers, workdirs and Cargo homes in a
private directory on tmpfs. The producer and verified base stay on their
original filesystem. For repeated calls to `build_view.py`, the separate
`--tmpfs-inputs DIR` option stages the shared read-only source on a bounded
tmpfs. It preserves Git verification and the base key. See
[pool setup and limits](../docs/tmpfs-upper.md).

### Private rustc incremental layers

For trusted local builds, add these options to a two-workspace invocation of
`build_view.py --strategy shared --base-cache ... --cache-scope ...` or
`update_worktrees.py --build ...` before the command separator:

```sh
--private-layers "$layers" --workspace-id fork-a --workspace-id fork-b \
  --layer-profile "$pinned_consumer_recipe" \
  --incremental-dir x86_64-unknown-linux-gnu/stage1-rustc/x86_64-unknown-linux-gnu/release/incremental
```

* Use an existing private mode-0700 directory on the same mount as the
  consumer upper. A tmpfs-only cache lasts until unmount or reboot.
  Keep it separate from the source, shared build cache and action cache.
  Never give untrusted workers the same UID or access to this directory.
  Each workspace ID must be unique in the batch. Use stable, authorized IDs,
  one per slot. The update controller still tracks source patches by slot.
  Keep the ID order fixed for that source series. The independent build view
  can change the slot order between invocations.
* Pin consumer flags, toolchain, target, dependencies, permissions and recipe
  in the profile. Keep it stable across ordinary edits. The private identity
  also includes the verified build context, base seal and inode, OS, mount
  mode and path list. A changed identity starts cold. Repeat the path option
  for disjoint directories ending in `incremental` under `view/out`. Only
  the selected private OverlayFS deltas survive. No Cargo fingerprints,
  full build directories, writable sibling state or linked binaries are shared.
  Changes to the base never replay a stale Upper over new build outputs.
* For automatic disk spill add `--layer-store DIR` and run the
  [idle monitor](../docs/tmpfs-upper.md#automatic-idle-spill-and-restore)
  with the same pool and store. For pressure-based selection and a shared
  archive write budget, see [adaptive eviction](../docs/tmpfs-upper.md#adaptive-eviction-and-paced-writes).
  Tiered builds wait for disk slot locks
  in key order. A restored disk archive survives a failed consumer.
* A nonblocking exclusive hot lease protects each identity. Before mounting, the
  controller checks the saved content and link structure and moves that state
  out of the cache. It rejects corruption, symlinks and external data links.
  Kernel deletion markers survive. Wait for all child processes to exit.
  After a successful group and base verification, the controller seals and
  renames the next generation into place per workspace. A failed or killed
  run may leave cold slots and unreferenced files. There is no multi-slot
  transaction, power-loss guarantee or automatic archive expiry. Quiesce all users
  before removing obsolete entries.
* See `batch_results[].layers` or the update result's `layers` for the
  restored and saved slot counts and the estimated retained data blocks in
  bytes. Restored sessions do not guarantee a rustc query hit. The sample of
  private output blocks already includes the deltas. Measure the cache after
  teardown for exact retained space including directories and seals. Use
  external wall time to include the final sample, save and cleanup.
* This works independently of [adaptive Buck2 action admission](../docs/buck2-action-sharing.md#adaptive-admission).
  Neither feature updates the immutable base.

### Successive groups on a fixed snapshot

Pass `--batches 2 --workspaces 16` before the command separator to open
two successive groups of 16 consumers. The maximum concurrency remains
16. The controller stages one immutable source projection, then creates
new private source, target and Cargo home directories for every group.
A shared run acquires or produces the base once. Each group verifies
the tools and output seal again before the next group can start.
Independent mode still builds each consumer separately.

* Use a single fixed, authorized source and trusted recipe throughout
  the invocation. Only changes inside a private view are supported.
  Reopen the controller when the snapshot, inputs or authorization change.
  A separate invocation always reads and verifies its own source again.
* The default is one group. Choose 1 to 64 groups. When more than one
  group is requested, the `--after` hook gets a zero-based
  `SCORPIO_VIEW_BATCH` as well as the zero-based `SCORPIO_VIEW_INDEX`.
  Use both to distinguish log files outside the view. The hook and build
  command must finish all work before returning. A failed group aborts
  the invocation without a success record.
* `batch_results` records consumer wall time, post-build verification,
  sampling and interim cleanup, and allocated output blocks for each
  group. The top-level byte counts refer to the last group. Adding all
  groups double-counts the base and already discarded private files.
  As before, `total_s` excludes the final disk sample and scratch cleanup.
  Measure command wall time for end-to-end comparisons.

### Calibrating immutable base verification

Use `--verify-jobs N` to read up to N large outputs concurrently while
sealing or verifying a base. N is 1 to 8, default 1. Files smaller than
1 MiB stay on the calling thread. The manifest remains in sorted path
order. Hard links share a single file hash. Verification parallelism
and group count affect cost history but do not change base identity.

A read-only helper measures the same output with 1, 2, 4 and 8 workers.
Use the key and seal recorded by a successful trusted build. Do this
while the storage device is otherwise idle.

```sh
python3 -B script/bench_build_verify.py \
  --base "$cache/$key/generation/base" --artifact debug/probe \
  --expected-seal "$base_sha256" --rounds 3
```

Every sample must match the expected SHA-256 seal. The order varies
across rounds. The helper recommends the lowest worker count whose
median time is within 3% of the fastest median. It does not change
settings or create a cache. Confirm the recommendation with full builds
under the intended concurrency and memory budget.

### Adaptive build selection

Pass `--strategy auto` before the command separator. Omitting the option
keeps the original shared-base behavior. Explicit `--strategy independent`
(or `--independent`), `--strategy shared` and `--strategy shared-casfs`
pin the strategy for a batch. Selection never runs a second build to
collect a comparison.

* With no matching cached base, one workspace uses an independent output. Without
  comparable timings, use shared output only for at least four views,
  128 distinct verified inputs and 4 MiB of verified input bytes. These
  conservative starting points are provisional. Repository size alone
  cannot predict compile cost.
* To learn from past invocations, pass `--history-dir /private/directory`
  to both forced and automatic runs. Use an existing directory owned by
  the current user with mode 0700 outside the source. Use one directory
  per trust domain, hardware and workload. Keep the command and driver
  arguments stable. A driver should use environment variables for
  per-run log paths. No implicit history is written.
* Once both local modes have at least three recent successful batches,
  compare median `total_s` including the producer, projection and final
  checks. Prefer sharing for at least 5% lower time, or at least 20% less
  output with at most 2% extra time. Otherwise prefer independent output.
  The advisory history includes at most nine samples per mode per key
  from the last 14 days. There is no background exploration. Unobserved
  alternatives require explicit runs to provide evidence.
* CASFS is optional. Supply the same `--casfs-parent` path to every
  comparable mode. The CASFS mode requires an existing private, writable
  CASFS directory outside the source and a Git SHA-1 tree. It stages one
  verified fork with the source timestamps and binds it read-only into
  each namespace. Build outputs stay on the ordinary local filesystem.
  Auto mode requires three CASFS samples and at least 5% lower median
  time than **both** local alternatives. This measures the whole batch,
  including projection, instead of guessing source hits from output
  size. An unavailable mount falls back to a local choice in auto mode.
  Explicit CASFS requests and validation failures fail closed. The
  controller never loads a kernel module or creates a CASFS mount.
* The JSON result includes `requested_strategy`, `strategy`, `decision`,
  `fallback`, `observations`, `history_status` and `policy_key`. With
  history enabled, the key hashes the tree, input list, command, driver,
  tool digests, selected environment and machine details. It can guide
  scheduling only. It grants no access and never retrieves artifacts.
  Only timing and output size samples are stored, after successful
  cleanup. Missing or invalid telemetry cannot bypass any build check.
  Concurrent updates are atomic and best effort. Busy writers may skip
  a sample. History files for old keys are not automatically deleted.

## Updating persistent worktrees and running Buck2

See [Versioned build worktrees](../docs/worktree-update.md) for the opt-in
`update_worktrees.py` controller, the same-scope source and Upper contract,
cross-revision producer reuse, Buck2 consumer and local Orion2 smoke.

For changes between authorized MST/2 snapshots, see
[Shared lower generations and Buck2 invalidation](../docs/plan/stage1-lower-generations.zh-CN.md).
Use `scorpio delta` for the verified change set. The opt-in
`update_worktrees.py --mst2-client` path checks the Git tree, snapshot and
previous generation before applying the next first-parent update. The
multi-mount replay requires an isolated Linux VM and a build barrier with
all writers stopped.
