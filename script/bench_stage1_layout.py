#!/usr/bin/env python3
"""Run the sealed stage1 replay on 16 disposable, native source layouts.

The public compiler and private output directories always stay on the same
devices. Only the source checkout and its gitdir are varied. Use a dedicated
Linux VM in a private mount namespace as an ordinary user. Overlay mounts
need non-interactive sudo inside that VM. LayerFS uses its unprivileged host
mode and a new per-run SQLite Store. No project or other user data is reused.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from stage1_checkout import command, check
from stage1_native import Native

ROOT = Path.cwd()
DEVICE = Path("/sys/block/vda/stat")
PROJECT = "bench/rustc"
VERSION = "2.0.0"
SOURCE = "1a8d46c24de70d217fa95e510c85beb2575ecfc6"


def run(*args, **kwargs):
    return subprocess.check_output(list(map(str, args)), text=True, **kwargs).strip()


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def mark():
    os.sync()
    stats = list(map(int, DEVICE.read_text().split()))
    return (time.monotonic(), stats[2] * 512, stats[6] * 512, stats[0], stats[4])


def between(a, b):
    return dict(
        zip(
            ("seconds", "read", "write", "read_ops", "write_ops"),
            [y - x for x, y in zip(a, b, strict=True)],
            strict=True,
        )
    )


def du(paths):
    return (
        sum(
            int(line.split()[0])
            for line in run("/usr/bin/du", "-sx", "--block-size=1", "--", *paths).splitlines()
        )
        if paths
        else 0
    )


def pool(fn, paths, workers=4):
    with ThreadPoolExecutor(workers) as executor:
        return list(executor.map(fn, paths))


def mounted(path):
    # Path.is_mount() misses same-device bind mounts. All fixture paths
    # are restricted to characters that mountinfo prints without escapes.
    return any(
        line.split()[4] == str(path)
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    )


def mount(path):
    return run(
        "/usr/bin/findmnt", "-nf", "-o", "FSTYPE,SOURCE,OPTIONS", "--target", path
    ).split()


def mkdir(p):
    p.mkdir(mode=0o700)
    return p


def anchor(db, path, rev):
    """Export the exact tracked tree, including symlinks, excluding .git."""
    index = path.parent / "seed.index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    run("git", "--git-dir", db, "read-tree", rev, env=env)
    run("git", "--git-dir", db, "--work-tree", path, "checkout-index", "-a", env=env)
    check(
        (path / "compiler/rustc/src/main.rs").is_file() and not (path / ".git").exists(),
        "invalid exported tree",
    )
    index.unlink()


def layer_daemons(home, binary):
    if not home.is_dir():
        return
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            # The host daemon makes /proc/<pid>/exe unreadable. Its
            # ordinary public process status and per-run config path suffice
            # to sample RSS; never attach to the daemon or send it signals.
            if (
                entry.stat().st_uid != os.getuid()
                or (entry / "comm").read_text().strip() != "layerfs-daemon"
            ):
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if (
                len(argv) > 2
                and argv[0] == os.fsencode(binary)
                and argv[1] == b"--config"
                and Path(os.fsdecode(argv[2])).is_relative_to(home)
            ):
                yield entry
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


class Monitor:
    def __init__(self):
        self.stop = threading.Event()
        self.vm_peak = 0
        self.samples = 0
        self.services = {}
        self.peak_rss = {}
        self.failed = None
        self.thread = threading.Thread(target=self.observe, daemon=True)

    def observe(self):
        try:
            while not self.stop.is_set():
                mem = {
                    line.split()[0]: int(line.split()[1])
                    for line in Path("/proc/meminfo").read_text().splitlines()
                }
                self.vm_peak = max(
                    self.vm_peak, (mem["MemTotal:"] - mem["MemAvailable:"]) * 1024
                )
                for name, process in list(self.services.items()):
                    try:
                        rss = next(
                            int(row.split()[1])
                            for row in (process / "status").read_text().splitlines()
                            if row.startswith("VmRSS:")
                        )
                    except (FileNotFoundError, ProcessLookupError, StopIteration):
                        rss = 0
                    self.peak_rss[name] = max(self.peak_rss.get(name, 0), rss * 1024)
                self.samples += 1
                self.stop.wait(0.25)
        except Exception as e:
            self.failed = e

    def close(self):
        self.stop.set()
        self.thread.join()
        if self.failed:
            raise self.failed
        return dict(
            vm_used_peak=self.vm_peak,
            layerfs_rss_peak=self.peak_rss.get("layerfs", 0),
            scorpio_rss_peak=self.peak_rss.get("scorpio", 0),
            source_rss_peak=self.peak_rss.get("source", 0),
            samples=self.samples,
        )


def retire_overlay_work(path):
    """After unmount the kernel can leave one cached 0:0 whiteout.

    The work directory is owned by root with mode 000. Only unlink a
    positively identified whiteout in a fresh, private fixture. No recursive
    privileged cleanup and no changes to permissions or ownership.
    """
    base = ROOT / "lab/layout"
    original = path.parents[2] == base / "parts" and path.parts[-3] in {
        str(i) for i in range(16)
    }
    generated = (
        path.parents[3] == base / "versions"
        and re.fullmatch(r"g[0-9]{2}", path.parts[-4])
        and path.parts[-3] in {"delta", *(str(i) for i in range(16))}
    )
    check(
        path.resolve(strict=True) == path
        and (original or generated)
        and path.parts[-2:] == ("work", "work")
        and path.is_dir()
        and path.stat().st_uid == 0
        and not (path.stat().st_mode & 0o777)
        and not mounted(path)
        and mount(path)[0] == "ext4",
        "unexpected overlay work directory",
    )
    try:
        path.rmdir()
        return
    except OSError as exc:
        if exc.errno != errno.ENOTEMPTY:
            raise
    name = run(
        "sudo",
        "-n",
        "/usr/bin/find",
        path,
        "-mindepth",
        "1",
        "-maxdepth",
        "1",
        "-printf",
        "%f\\n",
    )
    check(re.fullmatch(r"#[0-9a-f]+", name), "unexpected overlay work entry")
    whiteout = path / name
    kind = run("sudo", "-n", "/usr/bin/stat", "-c", "%u %f %t:%T", whiteout)
    check(kind == "0 2000 0:0", "not the kernel's cached whiteout")
    run("sudo", "-n", "/usr/bin/unlink", whiteout)
    path.rmdir()


class Layout:
    def __init__(
        self,
        kind,
        wb,
        manifest,
        ref,
        *,
        native_dir=None,
        async_hints=False,
        refresh_workers=4,
        generations=False,
    ):
        check(not async_hints or kind == "scorpio", "async hints require a lazy v3 view")
        check(
            refresh_workers in (4, 16) and (refresh_workers == 4 or kind != "git"),
            "invalid refresh concurrency",
        )
        self.refresh_workers = refresh_workers
        self.generations = generations
        self.reader = None
        self.series = ROOT / "history.json" if generations else None
        check(
            not generations or native_dir and kind in ("erofs", "layerfs"),
            "generation replay requires a pinned source and supported layout",
        )
        if native_dir is not None:
            check(
                (generations or kind in ("scorpio", "full", "erofs"))
                and re.fullmatch("[a-z0-9-]+", native_dir),
                "invalid native client folder",
            )
        self.kind = kind
        self.wb = wb
        self.layer = kind == "layerfs"
        self.ovl = kind in ("overlay", "erofs")
        self.erofs = None
        self.mounted_source = kind != "git"
        self.native = None
        self.ref = ref
        self.db = ROOT.parent / "rust.git"
        self.base = ROOT / "lab/layout"
        self.wt = self.base / "wt"
        self.parts = self.base / "parts"
        self.home = self.base / "home"
        self.seed = self.base / "seed"
        self.registrations = self.base / "registrations"
        self.bin = ROOT / "layer-dist/bin/layerfs"
        self.daemon = ROOT / "layer-dist/bundle/linux-x86_64/layerfs-daemon"
        check(os.getuid() != 0, "run as an ordinary user")
        if self.ovl or generations or kind in ("scorpio", "full"):
            check(
                run("sudo", "-n", "readlink", "/proc/1/ns/mnt")
                != os.readlink("/proc/self/ns/mnt"),
                "private VM mount namespace required",
            )
        check(not wb or self.layer, "writeback is a LayerFS option")
        check(
            not any(
                k in os.environ
                for k in (
                    "GIT_DIR",
                    "GIT_INDEX_FILE",
                    "GIT_COMMON_DIR",
                    "GIT_WORK_TREE",
                    "GIT_CONFIG_COUNT",
                )
            ),
            "Git environment override",
        )
        for p in [ROOT, ROOT / "lab", self.db]:
            check(
                p.resolve(strict=True) == p
                and p.is_dir()
                and p.stat().st_uid == os.getuid()
                and not p.stat().st_mode & (0o002 if p == self.db else 0o022)
                and re.fullmatch(r"[a-zA-Z0-9._/-]+", str(p)),
                f"unsafe fixture directory {p}",
            )
        check(
            not os.path.lexists(self.base)
            and mount(ROOT)[0] == "ext4"
            and run("git", "--git-dir", self.db, "rev-parse", "--is-bare-repository") == "true",
            "unexpected existing layout, filesystem or repo",
        )
        self.meta = {"kind": kind, "writeback": wb, "git": run("git", "--version")}
        if self.layer:
            pin = json.loads(manifest.read_bytes())
            check(
                pin["source"] == SOURCE
                and run(self.bin, "--version") == f"layerfs {VERSION}"
                and pin["cli"] == digest(self.bin)
                and pin["daemon"] == digest(self.daemon)
                and os.access("/dev/fuse", os.R_OK | os.W_OK),
                "LayerFS pin or permissions",
            )
            self.meta["pin"] = pin
        if generations or kind in ("scorpio", "full", "erofs"):
            binary_root = ROOT / native_dir if native_dir else ROOT
            check(
                binary_root.resolve(strict=True) == binary_root
                and binary_root.stat().st_uid == os.getuid()
                and not (binary_root.stat().st_mode & 0o022),
                "unsafe binary root",
            )
            if self.layer:
                self.reader = Native(binary_root, self.base, binary_root / "pin.json")
            elif kind == "erofs":
                from stage1_erofs import Erofs

                self.erofs = Erofs(binary_root, self.base, manifest)
                self.meta.update(pin=self.erofs.reader.meta, erofs=self.erofs.meta)
                if generations:
                    self.reader = self.erofs.reader
            else:
                self.native = Native(
                    binary_root,
                    self.base,
                    manifest,
                    full=kind == "full",
                    async_hints=async_hints,
                )
                self.meta["async_hints"] = async_hints
                self.meta["pin"] = self.native.meta
        if generations:
            self.meta["generations"] = self.reader.meta
        self.meta["refresh_workers"] = refresh_workers
        self.paths = [self.wt / str(i) for i in range(16)]
        self.gitdirs = []
        self.mounted = []

    def cli(self, *args):
        env = dict(
            PATH=f"{self.bin.parent}:/usr/bin:/bin",
            LANG="C.UTF-8",
            LAYERFS_ROOT=str(self.home),
            LAYERFS_CALLER="user_benchmark",
            HOME=str(self.base / "user"),
            XDG_CACHE_HOME=str(self.base / "cache"),
        )
        return run(self.bin, *args, cwd=self.base, env=env, timeout=1200)

    def prepare(self):
        mkdir(self.base)
        for p in (self.wt, self.parts, self.registrations):
            mkdir(p)
        if not self.mounted_source:
            return
        anchor(self.db, mkdir(self.seed), self.ref)
        if self.erofs:
            self.erofs.start(self.seed, series=self.series)
            self.erofs.materialize()
            shutil.rmtree(self.seed)
        elif self.ovl:
            # Same source mount recipe as the ScorpioFS build-view controller.
            run("sudo", "-n", "/usr/bin/mount", "-in", "--bind", self.seed, self.seed)
            run("sudo", "-n", "/usr/bin/mount", "-in", "-o", "remount,bind,ro", self.seed)
            check("ro" in mount(self.seed)[2].split(","), "lower is writable")
        elif self.layer:
            if self.reader:
                self.reader.start_source(self.seed, series=self.series)
            mkdir(self.base / "user")
            self.cli("home", "init")
            store = self.cli("store", "create", "bench", "--detail")
            check(
                re.search(r"engine\s+sqlite", store)
                and re.search(r"machine\s+linux-host", store),
                "unexpected Store",
            )
            self.meta["store"] = store
            self.meta["import"] = self.cli("project", "init", PROJECT, self.seed, "--detail")
            self.meta["main"] = self.cli("branch", "get", PROJECT, "main")
            shutil.rmtree(self.seed)
        elif self.native:
            self.native.start(self.seed)
            shutil.rmtree(self.seed)

    def activate(self, reuse):
        if self.erofs:
            if reuse:
                self.erofs.materialize()
            self.erofs.activate(mkdir(self.seed), keep_source=self.generations)
        elif reuse and self.layer:
            check(
                self.cli("branch", "get", PROJECT, "main") == self.meta["main"],
                "wrong LayerFS base",
            )

        if self.generations:
            from stage1_generations import initialize

            self.meta["start"] = initialize(self.base, self.kind, self.ref, self.reader)
            if self.erofs:
                check(
                    self.erofs.image["snapshot_id"] == self.meta["start"]["snapshot"],
                    "MST/2 anchor differs from EROFS",
                )

    def mount_tree(self, p):
        name = f"wt{p.name}"
        registration = self.registrations / p.name
        if not (self.generations and self.ovl):
            (p / ".git").rename(registration)
        check(not any(p.iterdir()), "nonempty mountpoint")
        if self.ovl:
            part = mkdir(self.parts / p.name)
            upper = mkdir(part / "upper")
            work = mkdir(part / "work")
            opts = f"lowerdir={self.seed},upperdir={upper},workdir={work},userxattr,index=off"
            if self.erofs:
                opts = "nosuid,nodev," + opts
            run(
                "sudo", "-n", "/usr/bin/mount", "-in", "-t", "overlay", "overlay", "-o", opts, p
            )
        elif self.layer:
            self.cli("branch", "fork", PROJECT, name, "main")
            self.cli(
                "workspace",
                "mount",
                PROJECT,
                name,
                "--host",
                "--path",
                p,
                *(["--writeback"] if self.wb else []),
            )
        elif self.native:
            view = self.native.workspace()
            run("sudo", "-n", "/usr/bin/mount", "-in", "--bind", view, p)
        self.mounted.append(p)
        check(mounted(p), "source mount missing")
        with (p / ".git").open("xb") as f:
            f.write(registration.read_bytes())

    def populate(self):
        def add(p):
            run(
                "git",
                "--git-dir",
                self.db,
                "worktree",
                "add",
                "--quiet",
                "--detach",
                *(["--no-checkout"] if self.mounted_source else []),
                p,
                self.ref,
            )
            gitdir = Path(command(p, "rev-parse", "--absolute-git-dir"))
            check(
                gitdir.parent == self.db / "worktrees"
                and (gitdir / "gitdir").read_text().strip() == str(p / ".git"),
                "bad registration",
            )
            return gitdir

        self.gitdirs = pool(add, self.paths)
        check(len(set(self.gitdirs)) == len(self.paths), "duplicate worktree")
        if self.mounted_source:
            if self.generations:
                if self.layer:
                    self.cli("branch", "fork", PROJECT, "public", "main")
                    head = json.loads(self.cli("branch", "get", PROJECT, "public", "--json"))
                    from worktree_generation import record

                    record(
                        self.base / "layer.json", dict(commit=head["commit"], revision=self.ref)
                    )
                else:
                    # The group bind is a mount boundary even on the same device.
                    for p in self.paths:
                        (p / ".git").rename(self.registrations / p.name)
                    run("sudo", "-n", "/usr/bin/mount", "-in", "--bind", self.wt, self.wt)
            for p in self.paths:
                self.mount_tree(p)

            def index(p):
                command(p, "read-tree", self.ref)
                command(p, "update-index", "--refresh")

            pool(index, self.paths, self.refresh_workers)

        mounts = [mount(p) for p in self.paths]
        for fs, src, flags in mounts:
            check(
                "rw" in flags.split(",")
                and (
                    (self.layer and (fs, src) == ("fuse", "layerfs"))
                    or (self.native and (fs, src) == ("fuse", "scorpiofs-v3"))
                    or (self.ovl and fs == "overlay")
                    or (self.kind == "git" and fs == "ext4")
                ),
                "unexpected source mount",
            )
        self.meta["mounts"] = mounts
        self.verify(self.ref)

    def verify(self, rev):
        tree = run("git", "--git-dir", self.db, "rev-parse", rev + "^{tree}")

        def one(p):
            check(
                command(p, "rev-parse", "--show-toplevel") == str(p)
                and command(p, "rev-parse", "HEAD") == rev
                and command(p, "write-tree") == tree,
                "worktree drift",
            )
            if self.generations and rev != self.ref:
                from stage1_generations import verify_private

                verify_private(self.base, p, rev)
            else:
                command(p, "diff", "--quiet", "HEAD")

        pool(one, self.paths)
        if self.layer:
            check(
                self.cli("branch", "get", PROJECT, "main") == self.meta["main"],
                "LayerFS base branch changed",
            )

    def persist(self):
        if self.layer:
            for p in self.paths:
                self.cli("workspace", "commit", f"host:wt{p.name}", "-m", "end of fixture")

    def usage(self):
        # Never traverse a FUSE mount or count a lower sixteen times.
        extra = {}
        if self.generations:
            versions = self.base / "versions"
            extra.update(
                sealed=du(list(versions.glob("g*/delta/upper"))),
                retained=du(list(versions.glob("g*/[0-9]*/upper"))),
                changes=du(list(versions.glob("g*/receipt"))),
                transport=du([self.reader.home]) if self.layer else 0,
            )
        return dict(
            **extra,
            checkouts=du(self.paths) if self.kind == "git" else 0,
            seed=du([self.seed]) if self.kind == "overlay" else 0,
            upper=du([self.parts / p.name / "upper" for p in self.paths]) if self.ovl else 0,
            store=du([self.home])
            if self.layer
            else du([self.native.home])
            if self.native
            else du([self.erofs.home])
            if self.erofs
            else 0,
            control=du(self.gitdirs),
            auxiliary=du(
                [self.registrations]
                + [x for x in (self.base / "cache", self.base / "user") if x.exists()]
            ),
        )

    def unmount(self):
        for p in reversed(self.mounted):
            if not mounted(p):
                continue
            if self.layer:
                self.cli("workspace", "unmount", f"host:wt{p.name}", "--discard")
            elif self.ovl or self.native:
                run("sudo", "-n", "/usr/bin/umount", p)
            check(not mounted(p), "residual source mount")
        if self.generations:
            if self.layer:
                if self.reader.source is not None:
                    self.reader.close()
            else:
                from stage1_generations import detach_all

                detach_all(self.base)
        if self.native:
            self.native.close()
        if self.ovl and mounted(self.seed):
            run("sudo", "-n", "/usr/bin/umount", self.seed)
        if self.erofs:
            self.erofs.close()
        check(
            str(self.base) + "/" not in Path("/proc/self/mountinfo").read_text(),
            "nested mount after cleanup",
        )

    def retire(self):
        check(
            self.base.resolve(strict=True) == self.base
            and not mounted(self.base)
            and shutil.rmtree.avoids_symlink_attacks,
            "unsafe cleanup",
        )
        if self.layer:
            # The host daemon exits after its short idle grace period.
            deadline = time.monotonic() + 120
            while any(layer_daemons(self.home, self.daemon)):
                check(time.monotonic() < deadline, "daemon still holds the private Store")
                time.sleep(1)
        for p, gitdir in zip(self.paths, self.gitdirs, strict=True):
            check(
                (gitdir / "gitdir").read_text().strip() == str(p / ".git")
                and p.resolve(strict=True) == p
                and not mounted(p),
                "registration changed",
            )
            if self.mounted_source:
                # Only remove the empty registration left behind by our own
                # --no-checkout. All source views have already been detached.
                check(not any(p.iterdir()), "unexpected files behind source mount")
                reg = self.registrations / p.name
                check(reg.read_text().strip() == f"gitdir: {gitdir}", "changed gitdir")
                reg.rename(p / ".git")
                run("git", "--git-dir", self.db, "worktree", "remove", "--force", p)
            else:
                run("git", "--git-dir", self.db, "worktree", "remove", p)
            check(not p.exists() and not gitdir.exists(), "lingering registration")
        # OverlayFS may leave a root-owned, inaccessible work/ directory.
        if self.ovl:
            for p in self.paths:
                leftover = self.parts / p.name / "work" / "work"
                if leftover.is_dir() and not os.access(leftover, os.R_OK | os.X_OK):
                    retire_overlay_work(leftover)
            if self.generations:
                for leftover in (self.base / "versions").glob("g*/*/work/work"):
                    if leftover.is_dir() and not os.access(leftover, os.R_OK | os.X_OK):
                        retire_overlay_work(leftover)
        shutil.rmtree(self.base)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--kind",
        choices=["git", "overlay", "layerfs", "scorpio", "full", "erofs"],
        required=True,
    )
    ap.add_argument("--label", required=True)
    ap.add_argument("--writeback", action="store_true")
    ap.add_argument(
        "--reuse-base",
        action="store_true",
        help="prepare and sync a new base before timing a second invocation",
    )
    ap.add_argument("--pin", type=Path)
    ap.add_argument("--native-dir", help="pinned subdirectory holding the client and fixture")
    ap.add_argument("--async-hints", action="store_true")
    ap.add_argument(
        "--generations",
        action="store_true",
        help="advance one shared source delta at each quiescent Buck2 barrier",
    )
    ap.add_argument("--refresh-workers", choices=[4, 16], type=int, default=4)
    ap.add_argument("--observe-pressure", action="store_true")
    ap.add_argument(
        "--probe-one", action="store_true", help="one mount for provisioning diagnostics only"
    )
    ap.add_argument("--provision-only", action="store_true")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    check(__debug__ and re.fullmatch("[a-z]+[0-9]+", args.label), "invalid case")
    check(
        (args.provision_only and not args.command)
        or (not args.provision_only and args.command[:1] == ["--"] and len(args.command) > 1),
        "pass -- followed by a trusted replay command",
    )
    history = json.loads(
        Path(__file__).with_name("fixtures").joinpath("stage1-chain.json").read_bytes()
    )
    check(json.loads(Path("commits.json").read_bytes()) == history, "unexpected reference")
    record = ROOT / (args.label + ".layout.json")
    check(not os.path.lexists(record), "existing case")
    manifest = args.pin or Path(
        "scorpio-pin.json"
        if args.kind in ("scorpio", "full")
        else "image-pin.json"
        if args.kind == "erofs"
        else "layer-pin.json"
    )
    check(not args.reuse_base or args.kind in ("erofs", "layerfs"), "unsupported warm source")
    case = Layout(
        args.kind,
        args.writeback,
        manifest,
        history[0],
        native_dir=args.native_dir,
        async_hints=args.async_hints,
        refresh_workers=args.refresh_workers,
        generations=args.generations,
    )
    if case.erofs or case.layer:
        case.meta["reuse_base"] = args.reuse_base
    if args.probe_one:
        check(args.provision_only, "one view cannot run the 16-way replay")
        case.paths = case.paths[:1]
    data = dict(label=args.label, config=case.meta, provision_only=args.provision_only)
    env = {**os.environ, "SCORPIO_STAGE1_TREES": "layout/wt"}
    check("SCORPIO_STAGE1_GENERATIONS" not in env, "ambient generation override")
    if args.generations:
        env["SCORPIO_STAGE1_GENERATIONS"] = args.kind

    def log(name, start, end):
        data[name] = between(start, end)
        print(
            name,
            round(data[name]["seconds"], 3),
            data[name]["write"] // 2**20,
            "MiB",
            flush=True,
        )

    watch = Monitor()
    pressure = None
    if args.observe_pressure:
        from stage1_pressure import Pressure

        pressure = Pressure()

    def sample(name):
        value = mark()
        if pressure:
            pressure.capture(name, watch.services)
        return value

    ok = False
    try:
        if args.reuse_base:
            upfront = mark()
            case.prepare()
            start = sample("begin")
            log("base_preparation", upfront, start)
        else:
            start = sample("begin")
        watch.thread.start()
        if not args.reuse_base:
            case.prepare()
        case.activate(args.reuse_base)
        if case.native:
            watch.services = dict(
                scorpio=Path("/proc") / str(case.native.service.pid),
                source=Path("/proc") / str(case.native.source.pid),
            )
        if case.reader:
            watch.services["source"] = Path("/proc") / str(case.reader.source.pid)
        middle = sample("import")
        log("import", start, middle)
        case.populate()
        if case.layer:
            (pid,) = layer_daemons(case.home, case.daemon)
            watch.services["layerfs"] = pid
        if case.native:
            data["mst_ready"] = case.native.stats()
        ready = sample("worktrees")
        log("worktrees", middle, ready)
        log("provision", start, ready)
        if not args.provision_only:
            subprocess.run(args.command[1:], check=True, env=env)
            check((ROOT / f"lab/{args.label}/20.json").is_file(), "replay missing")
        done = sample("commands")
        log("commands", ready, done)
        case.persist()
        durable = sample("persist")
        log("persist", done, durable)
        log("total", start, durable)
        data["memory"] = watch.close()
        if pressure:
            data["pressure"] = pressure.finish()
        if case.native:
            data["mst_final"] = case.native.stats()
        if case.reader:
            from stage1_native import get

            stats = get(case.reader.url + "/stats")
            data["mst_final"] = {k: v for k, v in stats.items() if k != "views"}
        case.verify(history[0 if args.provision_only else -1])
        data["bytes"] = case.usage()
        data["complete"] = True
        ok = True
    finally:
        try:
            if watch.thread.is_alive():
                watch.close()
            with record.open("x") as f:
                json.dump(data, f, sort_keys=True)
        finally:
            case.unmount()
    if ok:
        case.retire()
        print("LAYOUT_OK", args.label, flush=True)


if __name__ == "__main__":
    main()
