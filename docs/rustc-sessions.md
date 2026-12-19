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
   count without rereading the whole library. A dependency edit invalidates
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
  a failed batch. There is no automatic eviction. Keep libraries until the
  last dependent archive has been exported. Quiesce clients before cleaning
  up. The protocol does not depend on REAPI or a shared writable buck-out.

## Buck2 integration

Place `scorpio_action.bzl`, `rustc_batch.py`, `crate_session.py` and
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
