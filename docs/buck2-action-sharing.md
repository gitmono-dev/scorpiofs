# Sharing local Buck2 actions across ScorpioFS worktrees

The unit of reuse is one deterministic file-producing action. Every checkout
keeps its own writable source, Buck isolation directory, output files and HOME.
A fork, parent or sibling can be the first producer. All three must already be
authorized to read every input and output in the selected trust scope.

The shared **action cache** is independent of a read-only build base. Publishing
an action never overwrites a base file, promotes an entire Upper, changes the
current generation, or copies a workspace's Cargo directory to its peers.
A changed dependency, build flag or private source yields a new action.
A different checkout can reuse that action only if it supplies identical
declared inputs in the same scope and under the same platform identity.

## Enable a rule

Copy `script/scorpio_action.bzl` and `script/build_action.py` into the Buck
cell, for example under `tools/` with a `tools/BUCK` package. Export the runner
from that package or place it beside the consuming BUCK file. This example
uses the latter layout with both files at the root.

```python
load("//:scorpio_action.bzl", "scorpio_action")

scorpio_action(
    name = "common",
    runner = "build_action.py",
    tool = "/opt/pinned/bin/rustc",
    inputs = {"lib.rs": "lib.rs"},
    args = [
        "--edition=2024", "--crate-name", "common", "--crate-type=rlib",
        "--remap-path-prefix={work}=/scorpio", "lib.rs", "-o", "out",
    ],
)

scorpio_action(
    name = "app",
    runner = "build_action.py",
    tool = "/opt/pinned/bin/rustc",
    inputs = {"main.rs": "main.rs", "libcommon.rlib": ":common"},
    args = [
        "--edition=2024", "--extern", "common=libcommon.rlib",
        "--remap-path-prefix={work}=/scorpio", "main.rs", "-o", "out",
    ],
)
```

In the consumer command passed to `update_worktrees.py`, use an existing
mode-0700 cache outside the projection and a different, fresh private directory
for results. For example, after the controller options:

```sh
-- /usr/bin/python3 -B /absolute/path/to/script/buck2_view.py \
  --binary /absolute/path/to/buck2 --results "$results" \
  --action-cache "$cache" --action-scope team1-project1-policy1 \
  --action-platform "$pinned_environment_digest" -- //:common //:app
```

The adapter passes the three settings through Buck2's `scorpio` config
section. With no settings the rule runs the command every time. Existing
rules run as before. This is local-only execution inside a Buck action. Buck
can report zero native cache hits even when the inner action is shared.
A normal `cargo`, `x.py` or arbitrary Buck target gains no automatic caching.
Expose a separate action for each shareable dependency. Opaque builds can
only share the declared outputs of the entire command.

## Adaptive admission

For custom `scorpio_action` rules, add `--action-policy adaptive` alongside the
three cache options. Keep the same policy for all concurrent participants.
The default `always` publishes every successful miss, which is useful when a
later parent or sibling needs guaranteed access to a fork's exact result.

Adaptive mode still checks the full key and verifies the output on every hit.
It counts consecutive cold completions per trust scope, platform, Buck target,
tool and logical input name set. After 16 misses it stops writing unrequested
one-off results into the shared cache. A private execution reports `private`
and moves the checked file to its private destination. A later request cannot
look up an unpublished result. A hit or successful shared execution with a
waiter restarts admission. The threshold is a heuristic, not a count of active
worktrees.

One action process holds a local byte-range lock while producing a cold key.
A waiter signals demand on the adjacent byte. If the producer sees demand at
the publication decision it admits the output for all waiters without running
the command again. A request that arrives after the decision can trigger a
new execution. A short lock address collision may cause extra waiting or
admission but never selects an object. Identity still requires the entire
action digest. Each scope keeps a single lock file plus one small hint file
per family. These are advisory local controls, independent of Buck2 REAPI.

A private result and [rustc incremental state](../script/README.md#private-rustc-incremental-layers)
serve different purposes. An action hit only delivers the declared output.
Private compiler state follows the workspace that actually ran the compiler.

## Contract and lifecycle

* Supply the complete logical input closure, including generated files.
  Use regular files, relative logical names and a pinned absolute executable.
  Arguments reference staged names. The executable must create a single
  independent regular file called `out`. Mode is normalized to 0644 or 0755.
  A failed command or invalid output cannot publish an entry. Validate
  application-specific invariants inside the command before returning success.
* Pin any external immutable dependencies, including the sysroot, linker,
  toolchain libraries, target CPU and build policy in the platform identity.
  Change that identity when a dependency changes. Actions must be insensitive
  to temporary paths, time, untracked files and undeclared state. The Rust
  remap flag shown above expands only its explicit `{work}` prefix. Without
  remapping, an rlib can embed a previous attempt's directory. Do not enable
  sharing for commands that need per-worker side effects to be replayed.
* The private staging directory holds copies of inputs. The local key covers
  protocol version, scope, platform, OS and user identity, executable path
  and digest, arguments, fixed environment plus declared overrides, and the
  names, executable bits and SHA-256 digests of staged inputs. The logical names
  exclude Buck's per-attempt output root. The local key is separate from
  Buck2's native action digest. No REAPI service is required.
* On a cold key, one process locks the local action directory. Waiters read
  after publication or re-elect a producer on failure. The winner installs
  verified content in a scope-local object store via a no-replace hard link,
  then renames a complete manifest into place. A hit checks the record and
  hashes the bytes copied into a fresh private file before atomic delivery.
  A consumer never gets a hard link into the cache. Corruption fails closed.
  There is no automatic eviction, distributed locking or fsync guarantee.
* `manifest.json` reports the local action key, SHA-256, elapsed seconds,
  wait seconds and status for exported rule targets. `executed` means an
  actual producer, `joined` a miss that waited for a producer, and `hit`
  an already published result. Request dependency targets too for their
  individual receipts. Read the manifests only after a successful group.
* Use trusted builders under one Linux account on a local filesystem.
  Scope separates cooperating clients and is not an authorization mechanism.
  A hostile fork under the same UID can ignore this library. Give untrusted
  jobs a separate identity and isolated storage with no access to this cache.
  Never pass secrets in Buck config, action arguments or declared environment.

## Reproduce the dependency test

Use a real compiler binary, a matching Rust checkout and an offline vendor
directory with versioned package folders. This test needs Linux namespaces,
OverlayFS, strace, Git, Python 3.11+ and Buck2. It prebuilds the three external
dependencies once. Each round changes the actual rustc_lexer library and
a separate program in every worktree. The two arms use identical rules.
Only the enabled arm passes cache options. The control defaults to this
checkout with sharing off. Pass the previous checkout's script directory
to exercise the previous controller and Buck launcher.

```sh
python3 -B -m unittest discover -s script -p 'test_build_action.py'
python3 -B script/bench_buck2_actions.py \
  --buck2 "$buck2" --rustc "$stage0/bin/rustc" --rust-source "$rust" \
  --vendor "$vendor" --previous "$previous/script" --results "$fresh" \
  --workspaces 16 --rounds 3
```

Each trial counts successful compiler execs, runs every private program,
checks the revision and slot marker, and compares library hashes. Timing
covers the synchronized worker phase, including tracing and output checks.
The sample projects the relevant Rust crate into temporary Git trees.
It does not time a full bootstrap or a distributed build.

## Ordered Rust edit batches

For a stable compiler plan with one changing common library and private
entry points, see [Rust crate sessions](rustc-sessions.md). One local
Buck2 action can process a series of edits and reuse the library while
compiling independent executables in private output directories.
