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
freshness. An optional driver can make repeated edits in that view. The
state is intentionally disposable. This neither edits the source mount
nor exports changes to the user's workspace.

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
* No persistent artifact keys, leases, cross-batch cache or GC. Failed batches emit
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

### Adaptive build selection

Pass `--strategy auto` before the command separator. Omitting the option
keeps the original shared-base behavior. Explicit `--strategy independent`
(or `--independent`), `--strategy shared` and `--strategy shared-casfs`
pin the strategy for a batch. Selection never runs a second build to
collect a comparison.

* One workspace always uses an independent output in auto mode. Without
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
