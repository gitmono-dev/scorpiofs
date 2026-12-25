# Versioned build worktrees on Linux

`script/update_worktrees.py` advances a group of private build views over a
fixed, authorized regular-file projection. Run it as an ordinary user with
user namespaces, mount namespaces and OverlayFS enabled. Use trusted commands
and a trusted private state directory. The mount namespace does not sandbox a
hostile build.

## Source transitions

Get the new **fixed** source mount and its corresponding full Git tree ID
from your existing workspace provider. Bind the same project, principal and
authorization policy to one private state directory and one `--scope`. A caller
must authorize the entire new manifest, including every locally reused blob.
The controller cannot authenticate an arbitrary Git tree supplied by a caller.

```sh
install -d -m 700 "$state"
python3 -B script/update_worktrees.py \
  --state "$state" --repo "$git_repo" --tree "$git_tree" \
  --source "$mounted_source" --paths "$input_list" --scope "$policy_scope" \
  --workspaces 16 --read-jobs 8 --max-bytes 209715200 \
  -- /usr/bin/python3 -B /absolute/path/to/consumer.py
```

For each subsequent revision supply the new tree, mount and list, and pass
`--expected` with the generation UUID from the last successful response.
Set the same number of worktrees. The list is newline-delimited and relative to
the supplied tree. It defines **all** visible source inputs. A missing name in
a later list is a deletion. There is no VCS metadata in the mounted projection.
Omitting the command performs a source-only advance without new user edits.

1. Under an exclusive directory lock, validate the head checksum, scope and
   predecessor. Inventory the new Git tree and rehash local files using the
   repository's Git object format, including the blob header. Same path, mode
   and blob can share the prior inode. A move can copy verified local bytes
   under a fresh timestamp. Stage new content from the authorized mount
   through the normal no-follow reader and Git verification path.
2. Rebase the sparse Upper of every slot using old Lower, private contents and
   new Lower. One-sided changes and identical edits are deterministic. Use
   `git merge-file` for disjoint text changes. Infer moves only for one
   removed and one added path with identical blob and mode. Reject ambiguous
   edit/delete, divergent add/add, conflicting text, conflicting binary and
   file/directory collisions. Exit 3 emits a JSON conflict map before any
   builder runs. Retry the old generation with a resolution command, then
   retry the upstream transition with the newly returned UUID.
3. Install each patch in a fresh private OverlayFS mount, then run the command
   with `SCORPIO_VIEW_INDEX` set to its zero-based slot. After exit collect
   ordinary files, executable bits and file deletions from that private layer.
   Each slot has a 16 MiB budget for captured regular files. Symlinks, hard
   links, nonstandard file modes, directory whiteouts and unsupported
   attributes fail the run. Empty directories, directory metadata and
   timestamps are outside the patch format. Direct build outputs outside
   source. Private output mounts are disposable.
4. Atomically replace the single `current` pointer only after all consumers
   succeed and the shared output is verified. Failed commands can still have
   side effects outside these views. History is retained, with no automatic
   deletion. The protocol provides atomic visibility on one filesystem and
   does not claim durability across power loss. The old daemon mount stays
   fixed. An already running process, an open descriptor or edits in an
   unrelated v3 Upper do not migrate automatically.

This implementation inventories the Git tree and checks the prior projection
locally. The incremental metric is source payload fetched, not the number of
local metadata operations. It uses the existing v3 mount as a source and
does not add a refresh-in-place HTTP route.

## Reuse an existing build base

Use `--build recipe.json` on the **first** and every subsequent invocation.
The initial revision must match a verified base previously published by
`build_view.py`. The following is the shape of the recipe. Use literal paths
and the exact seed arguments, tool paths and environment from that build.

```json
{
  "seed": {
    "tree": "<initial full tree ID>",
    "base_cache": "/private/cache",
    "cache_scope": "toolchain-and-dependencies-v1",
    "tool": ["/opt/rust/bin/rustc", "/project/seed.py"],
    "command": ["/usr/bin/python3", "-B", "/project/seed.py"],
    "artifact": "debug/app"
  },
  "tools": ["/project/incremental.py"],
  "producer": ["/usr/bin/python3", "-B", "/project/incremental.py"]
}
```

The producer is a trusted incremental builder running with a read-only source,
a writable output and stable view paths. It must run its own dependency
checks, including any generated files and build scripts, and return a
self-contained output tree accepted by the existing seal checks. Keep its
tools and all external dependencies pinned. Consumer-only edits go through
the consumer command after the new producer output is ready. A changed
toolchain, environment or recipe requires a fresh series. If dependency or
build semantics make the previous target directory unsafe, start from a new
seed. A successful producer must validate its artifact; the file manifest
checks structural integrity, not compiler correctness.

The first projected input change makes one independent producer copy using
`cp -a --reflink=auto`. Budget a full extra base on ext4. On later revisions
the producer works on the detached private copy. The controller never
writes through to the published seed. Verified unchanged projections skip
the producer even across Git tree changes. The new target is shared read-only
under 16 private output overlays. The copy is a disposable accelerator,
not immutable output history. An interrupted consumer can force recovery from
the seed. Corrupt seals fail closed. Ordinary operation does not need sudo.
The existing opt-in `--metacopy` helper requires noninteractive mount privileges
for private output overlays only.

### Single-pass seed copy on low-I/O storage

For trusted, same-user Linux build bases on filesystems without reflinks,
add `--low-io-seed` to `update_worktrees.py --build ...`. This only affects
the first detached producer copy and recovery when a rolling copy is missing.
The default remains `cp -a --reflink=auto` after verification. Keep the
default for reflink-capable storage unless measurements favor streaming.

The opt-in path hashes each distinct regular file once while writing a
private copy. It uses the existing seal order and digest format, recreates
internal hard links only within the copy, preserves modes, times and ordinary
extended attributes, and restores directory metadata after the children.
It does not reproduce ownership across users. Unsupported file types, overlay
attributes, external hard links, copy errors and a seal mismatch abort before
the producer starts. Temporary files belong to the unpublished work directory.
The producer and final verification passes are unchanged. The new copy is
serial even when `--verify-jobs` requests parallel read-only verification.

When detaching, `seed_prepare_s` covers verification, copying and disk accounting.
`seed_copy_fused` identifies the method. `seed_stream_bytes` counts source file
bytes hashed by the streaming method, once per inode. `seed_copy_bytes` still
uses allocated blocks measured by `du` after copying. None of these counters
alone measures device traffic.

To compare on the target device, supply an existing trusted seed, its recorded
seal and a private scratch directory outside the seed with room for a full copy.

```sh
python3 -B script/bench_seed_copy.py --base "$base" --artifact "$artifact" \
  --expected-seal "$base_sha256" --parent "$scratch" --rounds 3
```

The comparison alternates methods, verifies each result outside the timed
window and removes its private copy. Linux `/proc/self/io` includes waited-for
children. `rchar` counts logical read bytes, while `read_bytes` measures
storage reads charged to the process. Cache hits can drive the latter to zero.
The benchmark does not flush caches or wait for durable writes. WSL counters
describe guest activity and cannot establish physical host HDD performance.

## Buck2 and Orion2

For local Buck projects, include the root configuration, rules, toolchains,
BUCK files and declared sources in the projection. Supply a fresh private
results directory outside the source each time. Use the following consumer
instead of the example consumer above, without the Cargo build recipe.

```sh
-- /usr/bin/python3 -B /absolute/path/to/script/buck2_view.py \
    --binary /absolute/path/to/buck2 --results /private/results-for-this-run \
    -- //example:target
```

Each attempt gets a distinct isolation directory and temporary HOME.
The adapter runs a one-shot build, checks regular-file output locations and
exports a per-slot manifest with SHA-256 digests. Reserve `buck-out` for Buck.
A failed group can leave successful per-slot exports. Accept them only after
the controller returns a successful generation. This adapter does not share
a live Buck daemon or turn a Cargo seed into a Buck action cache.

For opt-in local single-flight across these private attempts, see
[Sharing Buck2 actions](buck2-action-sharing.md). The companion rule shares
declared file outputs under an explicit trust scope without modifying the seed.

The integration check uses an actual Orion2 fixture and agent. It binds
loopback only, creates a disposable fixed full workspace, verifies two private
edits inside real Buck actions and checks cleanup before destroying that
specific test workspace. Pass four absolute binary paths.

```sh
python3 -B script/smoke_orion_buck2.py --fixture "$orion_mst2_fixture" \
    --worker "$orion_worker" --scorpio "$scorpio" --buck2 "$buck2"
```

### Deployment boundary checked against Orion2 0f58664 and Mega2 8a7d6ca

* Mega2 sends CL activity to Orion2's
  `POST /v1/integrations/mega2/cl-webhooks`. Keep the current signed callback,
  outbox and revision checks. A task source binds repository path and commit,
  with CL link and head revision together. Do not replace that commitment with
  a current branch tip.
* Orion2's `crates/orion-worker/src/scorpio.rs` and Mega2's
  `src/ceres/snapshot/view.rs` agree on the view digest. Hash the bytes of
  `mega.mst2.namespaceview`, a NUL and the ASCII commit hex using SHA-256.
  A view ID, snapshot ID, Git tree ID and Buck action digest serve different
  purposes. Keep all four in provenance. The Git projection still needs the
  verified subtree and input manifest for the requested scope.
* Orion2 already provisions `POST /v3/workspaces` with a fixed view, full
  delivery and a private upper. Its provider validates the mount and owns
  cleanup. The checked Mega2 resolver in `src/api/router/snapshot_router.rs`
  accepts full delivery and compares the requested view against the selected
  published head. If it cannot serve an older queued CL, retain a resolvable
  published view or fail and reschedule that exact revision. Never silently
  fall back to latest.
* Retain Orion2's attempt isolation, reconcile epoch and cleanup contract.
  The worker's Buck2 Agent removes the attempt output directory before
  reporting exit. Upload or validate artifacts during the build, before
  cleanup. For shared Buck outputs, integrate Buck's own verified action
  cache/CAS under a policy-specific namespace. Never import arbitrary
  workspace upper edits into a clean CI job.
* For persistent developer worktrees, associate each private state directory
  with a single owner and project. Publish a validated projection generation
  after a successful update. Move CI consumers to it only when their task
  source and policy match. Keep the existing mounted generation pinned until
  its last consumer exits. The local smoke does not run the Mega2 service,
  Orion scheduler/database, webhooks or a remote execution backend.
