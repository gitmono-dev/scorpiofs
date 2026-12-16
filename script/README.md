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
