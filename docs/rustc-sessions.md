# Sharing a Rust dependency across local Buck2 edit batches

Use this opt-in path when workspaces build private executables against one
large common Rust library. It keeps the Buck client and x.py out of the
per-edit loop. Each workspace runs one local Buck action for one ordered
list of edits. It does not start a daemon. The caller must know that list
when submitting the action.

## What the session runs

1. A producer command such as x.py builds a library against a clean entry
   source in its own private view. The elected producer publishes just one
   named `.so`, `.rlib` or `.rmeta` file. It may compile several crates,
   run build scripts, or build the clean executable as a side effect. Count
   those executions when measuring savings.
2. The other views wait on the same key, verify a complete immutable library
   and pass it to rustc with an explicit `--extern`. Subsequent edits in one
   session check the last verified inode, timestamps, mode, size and link
   count and verify the library SHA-256. A dependency edit invalidates
   the key. A failing producer cannot install partial data. A waiter can
   become the next producer.
3. Each workspace writes its own entry source, invokes the fixed leaf
   compiler directly on misses and can use a private `-C incremental=...`
   directory. The leaf action key also binds the shared key and library
   digest. [Adaptive admission](buck2-action-sharing.md#adaptive-admission)
   applies to the small leaf actions. The large library is always admitted.
4. The session runs every executable with the exact dependency directory
   first in the library search path. The result archive becomes visible only
   after all checks succeed. It holds the ordered executables and receipts.
   Each library stays in the scoped store. A later private export makes
   ordinary verified copies of the selected pair.

## Trusted build contract

* Run in an exclusive Linux build view with a verified immutable source and
  output base. Use a private local mode-0700 cache outside those views and
  the exported results. Each workspace has its own source edits, writable
  output, Cargo home and Buck isolation directory. Keep stable absolute paths
  via the mount namespaces provided by `build_view.py`. The shared key
  includes these paths. Arbitrary unrelated checkout paths do not coalesce.
* Pin the complete remaining closure in `--action-platform`. Include the
  source projection, base seal, Cargo.lock, configuration, compiler sysroot,
  libraries, linker, external tools and build scripts. Scope must be a
  trusted project and account boundary. Only use inputs and artifacts
  authorized for that boundary. This is a cooperating same-UID cache.
  A hostile peer must have an isolated identity and storage.
* Limit the edits to the named UTF-8 files. Keep one library, one entry
  source and the same compiler plan for the batch. Include every mutable
  dependency source and script in `common_files`. The clean entry must
  already be present on opening the session. The producer must rebuild the
  selected library on a shared miss. Other producer side effects are private.
* Obtain the exact downstream argv from a validated full build. Preserve
  the compiler path, flags, explicit dependencies, metadata, sysroot and
  code generation settings. The runner replaces only the declared
  `--extern name=path` and the single `--out-dir`. Pin all the other
  lookup paths to the unchanged base. Do not embed an untracked mutable
  environment, a second changing library or consumer-specific build-script
  side effects. If such inputs, features, target graph, generated code,
  build flags or dynamic dependencies change, run the normal build again
  and prepare a new plan and platform. There is no automatic Cargo graph
  discovery or inference of safe invalidations.
* This works for a runnable leaf with one executable output. Supply explicit
  non-secret environment variables, expected stdout prefix and exact stderr.
  Keep `runtime_lib` a colon-separated list of trusted runtime directories.
  If bootstrap uses `strip --strip-debug`, set the optional `strip_debug`
  to the absolute strip executable. The archive contains built code. Use
  only trusted plans, runners, caches, receipts and executables.
* These are local locks and verified file copies. Cache entries can survive
  a failed batch. Disk retention is manual. Keep checkpoints until the
  last dependent archive has been exported. Quiesce clients before cleaning
  up. The protocol does not depend on REAPI or a shared writable buck-out.

## Buck2 integration

Place `scorpio_action.bzl`, `rustc_batch.py`, `crate_session.py`, `crate_chunks.py` and
`build_action.py` in the Buck package alongside the generated plan.

```python
load("//:scorpio_action.bzl", "scorpio_rustc_session")

scorpio_rustc_session(name = "series", plan = "plan.json")
```

The [two-view test](../script/test_buck2_session.py) constructs a complete
version 1 plan with real rustc options. The required JSON fields are

| Field | Content |
|---|---|
| `version` | Integer 1 |
| `runtime_lib` | Dynamic library search path after the selected dependency |
| `recipe.src`, `recipe.out` | Stable absolute private view paths |
| `recipe.producer` | Complete command array starting with an absolute executable |
| `recipe.library` | Existing regular library path relative to out |
| `recipe.leaf`, `recipe.common_files` | Entry path and disjoint source path list relative to src |
| `recipe.argv`, `recipe.binary` | Direct leaf compiler arguments and expected output filename |
| `recipe.env`, `recipe.leaf_env` | Trusted producer environment and extra leaf overrides |
| `edits[]` | Full source text in `leaf`, a path-to-text map in `common` and the runtime `check` |
| `check` | `args` array, optional `env` map, `stdout_prefix` and exact `stderr` including newlines |

Example commands for a consumer with `SCORPIO_VIEW_INDEX` supplied by the
controller and a later export of the third executable from slot zero

```sh
python3 -B "$scripts/buck2_view.py" --binary "$buck2" --results "$results" \
  --action-cache "$cache" --action-scope team1-project1 \
  --action-platform "$pinned" --action-policy adaptive -- //:series

python3 -IB "$scripts/rustc_export.py" --results "$results/0" \
  --cache "$cache" --scope team1-project1 --platform "$pinned" \
  --target root//:series --index 2 --name app --output "$fresh"
```

The new directory holds `bin/app`, `lib/<dependency>` and `receipt.json`.
Set the dynamic loader search path to the exported library directory if the
executable does not already use `$ORIGIN/../lib`. Additional immutable runtime
dependencies such as LLVM and the sysroot still come from the pinned host.

## Verify locally

```sh
python3 -B -m unittest discover -s script -p test_crate_session.py -v
SCORPIO_TEST_BUCK2="$buck2" python3 -B -m unittest discover \
  -s script -p test_buck2_session.py -v
```

The second command needs an absolute Buck2 path, Git, rustc, an ordinary
Linux user, mount and user namespaces and OverlayFS. It checks two
simultaneous views, three edits per view, exactly two library producers,
six private binaries and exports that work after both views have exited.

## Optional shared crate hot storage

For short-lived trusted build pools, pass `--crate-tmpfs DIR` to
`buck2_view.py` alongside the three action-cache options. The local
`scorpio_rustc_session` rule forwards this setting to `rustc_batch.py`.
Without the option, the normal publication format and disk path continue
to work. Keep the action cache and results on persistent storage.

Use a separate, already mounted bounded tmpfs, owned by the build user,
mode 0700. Shared libraries need an executable mount. Every participant
must see the same absolute paths and use the same scope, cache and
toolchain pins. Enabling the option does not change a dependency key or
share incremental directories, final executables or writable outputs.

A producer copies a verified library into an isolated temporary directory,
seals it read-only, and atomically publishes it in the hot pool. Consumers
can use it while a worker writes a compressed checkpoint under the same
per-key disk lock. A successful session waits for all of its checkpoints
before publishing its archive. On a full tmpfs during publication, it
can publish on disk using the same producer output. Existing raw entries
continue to work without migration. The pool is bounded by the mount,
with idle retention enabled only by request. Size it for the libraries
needed concurrently. Quiesce the clients before unmounting or reclaiming it.

With an empty pool, the first reader checks the compressed record and
the restored SHA-256, then atomically publishes the recovered library.
`rustc_export.py` can export directly from compressed storage with no
hot pool. It verifies the scope and exact library digest from the selected
receipt before publishing the private pair. Use the updated export tool
for compressed entries. For local recovery keep the disk cache, session archive and receipts.
The existing immutable runtime dependencies must still be available.

## Carry a public crate across producer changes

An exact hit already shares a finished library. When the public input changes,
the optional producer state keeps rustc's queries and work products across
distinct actions and workers on a single Linux host. Use the existing
`--crate-tmpfs` option. Place `crate_state.py` next to the runner and add
`producer_state = True` to the `scorpio_rustc_session` rule to declare the
additional module. Put the following field inside the plan's `recipe`.

```json
{
  "producer_state": {
    "seed": "/srv/verified/seed-123/base",
    "profile": "seed-123-linux-toolchain-flags-features-v1",
    "directories": ["release/incremental/example_shared-abc123"]
  }
}
```

Select the actual crate directories in the verified seed. The matching
directories in the output view must exist at the same relative paths.
The caller pins the seed, toolchain, flags, features, generated files,
target and all external inputs through the existing platform and profile.
Rotate the profile when compatibility changes. Only public dependencies
of a trusted clean producer belong here. No path may contain symlinks.
Keep the leaf crate, Cargo fingerprints, generated executables and private
state outside these directories.

A profile selects compatible **incremental state only**. It never changes
the exact action key. For every switch that can affect output, rotate the
existing action platform or other exact input pin as well. A verified seed
must be immutable for the lifetime of those pins. No selection is automatic.
See the [refactoring goals and measurements](plan/scorpiofs-refactor.zh-CN.md).

* The existing dependency key includes the exact declared source hashes.
  On a hit no producer state is opened. Changing a public input selects
  a new action, even when the same incremental state is eligible.
* A separate compatibility key binds the scope, host, producer, pinned
  tools, clean entry, layout, public file names, seed and profile. The
  stable directory resides in `producer-v1` in the scoped crate tmpfs.
  All consumers use the same apparent paths inside their private views.
* After winning the action lock the producer takes an exclusive family
  lock. Only its child mount namespace sees the selected directories
  replaced with the writable copy. The mount helper drops capabilities
  before running the original argv. The leaf sees its original output
  view. The kernel must allow nested user and mount namespaces.
* The first writer copies the selected directories from the immutable seed.
  A subsequent writer moves the last published state to staging under
  the lock. It checks a local metadata fingerprint before reuse. The
  trusted writer must be synchronous and must never leave background jobs.
  A successful producer and a verified library allow an atomic rename
  back to `ready`. An aborted update costs the warm state. The next writer
  can reseed. A hard kill can leave an unreachable staging directory.
  Clean it only after quiescing the pool. There is no durable state
  guarantee across tmpfs loss.
* The producer receipt records its family, generation, previous and current
  input identities and objects retaining the same device, inode, size and
  mtime under a different session path. Unchanged files staying at the same
  path are excluded from the relink count. This is evidence of reused work
  products, not an estimate of query hit rate. The count is cumulative
  across generations.

Run `python3 -B -m unittest discover -s script -p test_crate_state.py -v`.
The managed Buck2 test above also checks continuity of the generation
history. Give the tmpfs enough space for the state and recent libraries.
Library retention never evicts producer state. Downgrade by omitting the
recipe field and the optional rule flag.

### Adaptive handoff

Use `"policy": "adaptive"` inside the same `producer_state` object to
let individual crate directories return to the private output view. Omitting
the policy preserves fixed handoff. Omitting the entire object still disables
producer state. The action identity and the immutable seed do not change.

The first public miss copies the declared seed. On later misses the policy
examines the .o and .bc files linked into a new session path. It counts an
object only once per crate and requires the same device, inode, length and
mtime. A hard link already present in the seed earns no credit, since every
worker can start from that seed. An exact action hit never runs this policy.
The per-crate receipt records the observed bytes in `new_relinked_bytes`
and logical state size in `state_bytes`, counting all paths for the latter.

* The default `min_reuse_percent` is 1. The credited bytes must be positive
  and reach this fraction of the logical state for the miss to qualify.
  The threshold accepts integer percentages from 0 to 100.
* A qualifying miss resets the loss streak. After two consecutive misses
  below threshold the producer drops only that crate from its staging area.
  The next 16 successful public misses use the ordinary private view for it.
  When no crate qualifies, the controller also skips the nested bind mounts.
* The next probe starts from the verified seed. Other qualifying crates can
  stay hot throughout. A failed attempt cannot publish its decisions. After
  an interruption the next writer can reseed. Changing the policy or threshold
  selects a new state family. History beyond 8 MiB is discarded.
* This policy measures additional linked work-product bytes. Query reuse,
  avoided OverlayFS copy-up, link times and CPU savings cannot be inferred
  from inode evidence. Use fixed handoff when reducing private disk growth
  matters more than this metric. Benchmark the relevant workload before
  adopting a policy.

For a trade-off between retained disk space and memory, optionally set
`"min_private_growth_mib": 16` alongside `"policy": "adaptive"`. The number
is a positive integer in MiB. Omit it to use only linked-object evidence.
With this option the first ordinary build after a loss streak measures
allocated blocks in that crate's output directory before and after running
the producer. Hard links within the directory count once. When the increase
reaches the threshold, the next miss copies the seed and resumes handoff for
16 public misses. Object evidence can keep the state after that period.
This second signal measures net allocation visible in the view. It does not
measure physical writes, or predict their latency. Repeated edits in one
workspace can behave differently from rotating producers. The option has a
separate compatibility family and never changes the exact action key.

See the [stage1 comparison](plan/adaptive-crates.zh-CN.md) for the tested
settings and the remaining limits.

### Reuse a prepared bootstrap plan for the stage1 driver

The optional Linux producer builds just the shared `rustc_driver` in a
trusted, prepared stage1 view. Leave `recipe.stage1_driver` absent for
normal `x.py` builds. Keep the original `recipe.producer`, `argv`,
`library`, source inputs and per-leaf environment. In the Buck2 package,
include `stage1_driver.py` from this revision next to `crate_session.py`:

```python
scorpio_rustc_session(
    name = "edits",
    plan = "edits.json",
    producer_state = True,
    stage1_driver = True,
)
```

Construct the optional JSON field in the trusted seed builder. When
preparing a matching clean seed with `x.py build --stage 1 ... compiler/rustc`,
record its final successful **compiler** Cargo command, with the complete
environment of that invocation, from a dedicated offline build with a
minimal environment and no credentials. Do not use a login shell environment
or a general diagnostic trace as a build plan. Keep the plan private.
Use the same absolute source and output paths inside each mount namespace.
For example, given the recorded arguments, environment and view seal:

```python
recipe["stage1_driver"] = {
    "argv": compiler_cargo_argv,
    "env": compiler_cargo_env,
    "profile": verified_seed["seal"],
    "strip_debug": True,  # Match the prepared bootstrap policy.
}
```

This requires a native host/target pair, a locked release build, the
bootstrap wrapper and stage0 compiler from the view, and a prepared
`stage1-rustc` directory. Select the final Cargo build of
`compiler/rustc/Cargo.toml`, including its features and encoded flags.
Do not add package or target selectors to the captured invocation. The
session adds `-p rustc-main -p rustc_driver --lib`. Main participates in
feature resolution. Cargo builds the driver and its build dependencies.
This avoids building an unused executable, assembling a second compiler
distribution and refreshing the sysroot for each public action. The leaf
still uses its own compiler invocation, environment, output and verification.

The coordinator must validate the seed, toolchain, sysroot, bootstrap inputs,
Cargo configuration and all undeclared dependencies as immutable before
opening each session. The profile is a trusted seal supplied by the caller.
The session additionally binds the command, producer environment, wrapper,
Cargo, compiler manifests, lock and bootstrap config to the public recipe.
On a miss it rechecks the pinned files before and after the command, before
publication. A stale library or mismatched plan fails the action. Recreate
the session without this option when the plan is incompatible. Recapture
it after any bootstrap, manifest, toolchain, feature or layout change.

Use this only for edits whose complete effects are represented by the
declared public inputs and the private leaf. Changes to the private binary's
build script outputs, generated inputs, rustflags or link configuration
that require a new leaf command require a new plan. This path does not
produce a fresh installable sysroot. On x86_64 GNU/Linux, if bootstrap strips
the driver, configure the existing absolute recipe.strip_debug tool path and
set the nested boolean above. The strip tool writes directly to an unpublished
file. It never rewrites a Cargo hard link. Set the boolean to false for a seed
that retains driver debug information. The local tests and stage1 comparison
are documented in [the experiment report](plan/stage1-driver.zh-CN.md).

### Replay private executables within a batch

An ordered session can include `"local_replay": true` at the top level of
the version 1 plan. The default is off. This option matters when adaptive
admission has kept an executable private after a streak of different edits.
The session indexes at most eight verified private results by the full
leaf action key. It uses paths already owned by the batch. The scratch
directory and index expire together.

Every request still validates tools and public inputs, acquires a verified
library under the normal lease, and computes the leaf key from the plan,
scope, dependency key and digest, and current source bytes. On a local
match, the session copies the earlier output to a fresh file, checks the
digest before renaming it, and runs the requested executable check. The
receipt reports `replayed` and no database commit. No writable file is
shared with another workspace. Normal shared hits still reach the shared
cache so its admission history keeps working across remounts.

See the [commit replay benchmark](plan/stage1-history.zh-CN.md) for the
pinned corpus, the two recheck frequencies and order-balanced trials.

## Reclaim idle tmpfs libraries between edits

For a local pool whose participants use the lease-aware runner, add
`--crate-hot-keep N` alongside `--crate-tmpfs DIR` to `buck2_view.py` or
`rustc_batch.py`. Include `crate_hot.py` next to the other runner modules.
Omitting the option preserves existing paths and retention. Enabling it
uses a separate `leased-v1` subdirectory inside the scoped hot pool.
Legacy readers can continue using their copies safely. Disk action keys,
receipts, checkpoint formats and private incremental directories stay
unchanged. The optional CASFS backend still requires its own mount
lifecycle. Combining it with this option is rejected.

For example, a session can keep the two most recently used library
versions after its readers finish.

```sh
python3 -IB /path/to/script/rustc_batch.py \
  --cache "$CACHE" --scope "$SCOPE" --platform "$PLATFORM" \
  --crate-tmpfs "$HOT" --crate-hot-keep 2 \
  --plan plan.json --output results.zip
```

Use the same policy for all participants. The count applies to the
whole pool, across all library names. Zero retires every eligible idle
copy. Active readers, pending writes and missing checkpoint evidence
can keep additional copies alive. Keep the tmpfs size limit in place.
There is no background timer or hard byte quota.

Each batch pins a key with a shared Linux flock before the first lookup.
The lock directory lives in the durable slot, separate from the publisher
lock and the removable tmpfs files. The compiler and program under test
inherit just their dependency's read lease. The runner holds the current
key across adjacent edits. It drops older leases after the last use and a
successful asynchronous checkpoint, then checks for idle copies. It joins
the remaining writers before releasing the final leases. Python callers
using this option must wrap borrowed paths in `with store.batch():` and
finish all readers and writes before leaving that block.

The trimmer skips busy keys with a nonblocking exclusive lock, rechecks
recency and the checkpoint marker, and moves only an eligible ready
directory aside atomically. The marker identifies checkpoint file metadata,
including referenced v2 packs. This check assumes immutable local storage.
Restore still verifies data against the recorded digests. Failed writes
and abandoned staging directories can require offline cleanup. A later
successful batch retries eligible idle entries. There is no disk garbage
collection, and no part of the private build output is trimmed.

To exercise the lifecycle and late export, run the following in a Linux
development guest with unprivileged build views enabled.

```sh
python3 -B -m unittest discover -s script -p test_crate_leases.py -v
SCORPIO_TEST_BUCK2=/absolute/path/to/buck2 SCORPIO_TEST_LEASE_STRESS=1 \
  python3 -B -m unittest discover -s script -p test_buck2_session.py -v
```

The optional stress case builds a small Rust project across 16 concurrent
views, 20 private edits per view and 16 versions of a common library.
It runs and checks all 320 executables, checks one producer per version,
verifies that the managed pool is empty, then exports and runs the last
pair in every view from disk. This is a correctness test. It does not
measure a compiler bootstrap.

## Sharing unchanged ranges across versions

Large library checkpoints in the existing `--crate-tmpfs` path use
`chunks-v2` starting at 32 MiB. Small files and existing v1 `packed`
checkpoints keep their original representation. Disk-only publication
(including the fallback when tmpfs is full) still retains the whole file.
Neither the action identity nor the workspaces' private incremental
directories change. The hot pool still has one complete library per key.

The first version starts with 256 KiB blocks. The writer looks for
32-byte prefixes of the preceding version's blocks within 32 KiB of their
predicted positions. An insertion can move a later boundary without losing
all subsequent matches. Prefixes are hints. Reuse requires the full
SHA-256 and length of the uncompressed bytes in the same library family
(scope, platform, OS identity, uid/gid and exact filename). Only the last
four manifests are searched. An identical range may refer directly to a
much older pack. Each member has a compressed checksum, and the loader
checks the bounded decoded length, chunk digest and whole-file digest
before publication.

The action lock serializes publication for one key. Under that lock a
family directory lock serializes choosing prior versions and adding a
version. Different libraries can publish independently. New members are
appended to a private pack, then the pack and manifest are fsynced and
published together by directory rename. The recent list is replaced last.
Losing that hint on a crash can reduce subsequent reuse. A damaged entry
or missing pack can cause an error. Restore needs the selected manifest
and the packs it references directly, without following a delta chain.

Deploy `crate_chunks.py` together with the updated runner modules and
export tool. Old readers cannot restore v2. A v1 checkpoint remains
readable and is not repacked. Keep the entire authorized cache together.
Deleting even an old action slot can break newer libraries. This format
has no online reclamation. To discard a cache, stop clients and retire the
entire cache after preserving required exports.

Run the focused suite on Linux with a private tmpfs available.

```sh
python3 -B -m unittest discover -s script -p test_crate_chunks.py -v
```

## Native CASFS library generations (experimental Linux option)

On a trusted, private CASFS mount, pass `--crate-casfs /path/to/live`
together with `--crate-tmpfs /path/to/inbox` to `buck2_view.py` or
`rustc_batch.py`. All readers of an action sharing a pool must use the
same options, cache, platform pin and mount generation. The existing
tmpfs is still required for the small-result mailbox. Disk checkpoints
and action keys are unchanged. With neither option set, the disk path
remains available. Never put either pool in a source or output tree.

The deployment owns the mount and sets the backing cache on a bounded
executable tmpfs, separate from the mailbox path. Use a fresh cache per
trust domain. CASFS 0.1.23 inherits new inode ownership from its backing
directory. Set its owner to the build user **before** mounting. A parent
with mode 0700 must protect both the backing store and mount. Provide
the build user with a mode 0700 subdirectory on the mount. Keep other
users and untrusted clients away from the backing store. The switches
neither grant privileges nor mount a filesystem. On ENOSPC publication
can fall back to the existing ordinary slot. Other errors fail closed.

The producer closes its temporary file and asks CASFS for the Git blob
ID using `casfs.hash`. It derives the final file by assigning this
identity to a fresh name and checks the entire private read mapping
against the action SHA-256 before renaming the ready directory. Other
readers also verify their mapping. The kernel object ID is never the
sole authorization or content check. A detached write cannot change the
backing bytes for another CASFS name. Keep the published names sealed.

On a v2 restore, the client indexes at most the recent four manifests
for the same family. It can use a still-live donor with a matching
SHA-256 range and length. Linux sendfile transfers that range from
CASFS into the private new file using the kernel splice path. A missing
donor or unsupported operation before any transfer uses the regular
verified compressed pack. An incomplete transfer, other I/O failure or
final SHA-256 mismatch aborts publication. This optimization is specific
to recovery. It does not alias pages between different ELF versions or
change their cold storage representation. Direct ranges point to whole
resident files and never depend on another mutable working tree.

Use a quiescent generation barrier. Wait for all session processes,
checkpoint publishers, readers, exports and mappings to finish. Verify
durable receipts before unmounting the dedicated hot generation.
Only dispose of an isolated scratch backing store after successful
unmount. Never delete a live store, a source mount, a shared cache or a
disk pack referenced by other versions. Start a fresh generation for
the next set of sessions. The controller, not the filesystem, chooses
when it is safe to rotate. An application unable to enforce that barrier
must retain the mount. For this experiment the VM supervisor waits for
all 16 sessions once every five edits. No live eviction or crash-safe
lease service is implied.

A focused test can run in a disposable guest with CASFS already mounted.

```sh
SCORPIO_TEST_CASFS=/private/casfs/live python3 -B -m unittest discover -s script -p test_crate_casfs.py -v
```

## Reusing a CASFS directory projection

Use an existing, private CASFS mount owned by the build user. The controller
does not install modules, mount a filesystem, or fetch data from a remote
provider. For a previously authorized, immutable Git SHA-1 snapshot, create
a mode-0700 directory on that mount and pass these additional arguments to
`build_view.py`:

```sh
--strategy shared-casfs --casfs-parent /casfs/work \
--casfs-seeds /casfs/seeds --casfs-scope team/repo/toolchain-snapshot
```

The standalone `stage_hot_view.py` uses the two seed arguments with
`--parent /casfs/work --casfs-forks 1`. A build invocation forks one
verified source directory and shares it read-only under independent
OverlayFS uppers. No writable build directory or Cargo home is shared.
Seeded mode pins the first verified snapshot, including source timestamps.
The identity includes the exact scope, Git tree and sorted path selection.
On a hit the pinned Git snapshot is authoritative. Local checkout edits or
new mtimes are intentionally ignored. Change the tree for new content or the
scope to start a new timestamp epoch. Leave off both seed arguments to read
and verify every checkout again. Never share a writable seed directory with
an untrusted principal.

The first publisher verifies regular files, executable bits, Git blob IDs,
byte budget and the projected Git tree before renaming a complete directory
under an exclusive publisher lock. A warm lookup recomputes the subset tree
ID from the Git inventory, checks the sealed timestamp index, retained
directory hash and byte limit, then sets `casfs.hash` on a new directory.
The output includes `casfs_seed` (published or hit) and `casfs_tree`.
Timestamp restoration still visits files. A damaged or unavailable seed
fails closed. No live seed is replaced or garbage-collected. CASFS local
mount lifetime bounds reuse, and pinning does not back up the object cache.

## Adaptive storage and batched writes

* With `--crate-tmpfs`, checkpoint writers sample four separated 32 KiB
  ranges of libraries of at least 128 KiB. When trial compression saves
  less than about 5%, level 0 stores bytes in the existing gzip container.
  Compressible libraries use level 1. From 16 MiB to below 32 MiB two workers
  encode 2 MiB gzip members. Larger new checkpoints use independent
  members of up to 256 KiB. Both paths bound pending work to three chunks. When
  the system provides libdeflate.so.0, those workers use its level 6 gzip
  encoder. Otherwise they use Python gzip level 1. No installation is
  required. Each worker owns its compressor and uses the encoder's bound
  for its output size. Both implementations produce standard gzip members.
  The current reader validates the full restored SHA-256. Sampling chooses an
  encoding and never determines identity.
* In local Rust sessions using both `--action-policy adaptive` and
  `--crate-tmpfs`, admitted leaf outputs up to 64 KiB and their receipts
  go into a single SQLite database per scope. Concurrency uses the existing
  full action key and process locks. WAL with NORMAL synchronization allows
  concurrent readers and sequential log appends. A power loss can drop the
  newest cache entries. Workspaces get independent copies after SHA-256 and
  mode checks. Older entries and larger results retain the usual object
  store. Other policies may rebuild a small result stored only in this
  database. Use local storage with SQLite WAL support and Python sqlite3.
* Paced incremental archives coalesce small writes up to the existing
  budget chunk (at most 64 KiB) before throttling. Flush both the final
  partial chunk and the checksum before fsync. A failed checkpoint does
  not evict its source. The active-only benchmark can finish without any
  idle spills. Validate that path separately before attributing device I/O.

### Grouping small Rust outputs across sessions

A Rust session with adaptive admission and a crate tmpfs uses that private
pool as a mailbox for small results. Its name binds the canonical cache
root, device and inode inside the existing pool for this scope and platform.
One writer briefly collects other ready results, then appends up to 64
outputs and their receipts in one SQLite WAL transaction. Each transaction
has a 12 ms collection window. This increases latency for isolated cold
writes. Waiting for the publisher lock or for SQLite can take longer.
The limit applies to a single transaction, not to the number of clients.

The producer keeps both its action lock and an exclusive lock on its
temporary file. It renames the file only after writing the whole proposal.
The elected writer checks the key, size, mode, digest and manifest of
each peer proposal before admitting it. An unlocked proposal is stale.
Each follower checks its exact committed database row before reporting
success. If a writer dies after commit, the next writer skips existing keys.
A full tmpfs falls back to a direct transaction. A failed disk transaction
cannot publish part of a group. Temporary staging files from a crash before
rename may remain until the private tmpfs is released.

The database format and NORMAL synchronization remain unchanged. Automatic
WAL checkpointing is deferred to 4096 pages for these connections, with
normal final close handling. This is a threshold, not a hard size limit.
An unexpected power loss can still lose recent cache entries. Only use a
trusted, local filesystem that supports SQLite WAL and POSIX locks.

The optional leaf receipt field `commit_rows` counts rows committed by this
writer. For admitted results, zero means another process committed the row.
Hits and private outputs do not issue new transactions. Count nonzero
receipts to measure publishing transactions, independently of block writes.

### Buck2 fan-out for equivalent Rust plans

```python
load("//:scorpio_action.bzl", "scorpio_rustc_group")

scorpio_rustc_group(
    name = "stage1",
    members = {
        "base": "common.json",
        "fork": "common.json",
        "private": "private.json",
    },
    stage1_driver = True,
)
```

Build `//:stage1-base //:stage1-fork //:stage1-private` together. Within this
group only targets naming the same plan file share a Buck2 session. Give
different private edits distinct plans and writable views. A separate
plan path starts a separate session even when its initial bytes match.

The controller must verify one canonical view and pin all inputs, tools,
environment and checks for a shared plan. Change the plan or platform pin
when an input changes. Keep separate trust domains in separate configurations.
Buck2 can link or deduplicate archives. Read them as immutable and extract
private executables to fresh files outside buck-out. Verify their receipt
digests before execution. See the [continuous Git benchmark](plan/stage1-chain.zh-CN.md).
