## Run with elevated privileges

Add the following runner configuration to `.cargo/config.toml` if the local
FUSE setup requires root privileges:

```toml
[target.x86_64-unknown-linux-gnu]
runner = 'sudo -E'
```

## Ubuntu dependencies

```bash
sudo apt update
sudo apt install build-essential pkg-config libfuse3-dev libssl-dev
```

## Required `allow_other` support for unprivileged Linux runs

On Linux, ScorpioFS requests the `allow_other` mount option for its FUSE
mounts. Before
running it as a non-root user, uncomment or add this exact line in
`/etc/fuse.conf`:

```text
user_allow_other
```

This setting permits FUSE filesystems to use the `allow_other` mount option.
The interactive installer can enable it with `--enable-user-allow-other`.

## macOS

macOS does **not** need `libfuse3-dev` or `/etc/fuse.conf`. Install macFUSE,
run the sibling mega2 eval compose file, and follow [macos.md](macos.md).
ScorpioFS does not request `allow_other` on macOS.

## Managed workspace metadata

During full hydration each managed workspace can keep its canonical metadata
pages in one private `retention/pages.pack`. The writer packs multiple pages
when their combined length fits both 8 MiB and the per-pass deletion budget.
Single-page and larger snapshots keep the loose layout. The shared scope
cache is still a source of hints only.

`CACHE_USE.json` and `metadata.json` each select `owner_pack_v1` through
`page_layout`. Each record lists the page IDs and lengths in ascending ID
order. The file holds the concatenated canonical bytes in that order. The
writer publishes it atomically before recording retention and checks it again
before committing the pin. Reopen and collection reconstruct and verify the
canonical graph. A missing or corrupt pack cannot fall back to old loose
files. Retention alone never certifies file contents.

Records without `page_layout` still use individual page files. A newer
daemon can open those records and may pack the pages on the next full
hydration. Older daemons reject the new field. To roll back, use a separate
store path and preserve the existing store, including any private edits.

Run the focused checks with `cargo test --locked --lib owner_pack`.
