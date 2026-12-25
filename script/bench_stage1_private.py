#!/usr/bin/env python3
"""Offline stage1 compiler replay. Use only in an isolated benchmark VM."""

from contextlib import ExitStack, nullcontext
import hashlib
import shutil
from stage1_units import graph_inputs, resolve
import json
import os
import re
import subprocess as sp
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path as P


def read(p):
    return json.loads(P(p).read_bytes())


def run(*a, cwd=None):
    return sp.check_output(a, cwd=cwd, text=True).strip()


def git(p, *a):
    return run("git", "-c", "core.preloadindex=false", *a, cwd=p)


def mono():
    return time.monotonic()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stats():
    b = list(map(int, P("/sys/block/vda/stat").read_text().split()))
    return [512 * b[2], 512 * b[6]]


def activity(cg):
    vals = list(map(int, P("/sys/block/vda/stat").read_text().split()))
    cpu = dict(line.split() for line in (cg / "cpu.stat").read_text().splitlines())
    return dict(
        cpu_us=int(cpu["usage_usec"]),
        user_us=int(cpu["user_usec"]),
        sys_us=int(cpu["system_usec"]),
        read_ops=vals[0],
        write_ops=vals[4],
        io_ms=vals[9],
    )


def difference(a, b):
    return {k: a[k] - b[k] for k in a}


def mem(cg):
    d = dict(i.split() for i in (cg / "memory.stat").read_text().splitlines())
    return [int((cg / "memory.peak").read_text()), int(d["anon"]), int(d["file"])]


def save(p, o):
    b = json.dumps(o, sort_keys=True).encode()
    if not p.exists() or p.read_bytes() != b:
        p.write_bytes(b)


def across(f):
    with ThreadPoolExecutor(16) as tp:
        return list(tp.map(f, range(16)))


def main():
    with ExitStack() as lifetime:
        measure(lifetime)


def measure(lifetime):
    if not __debug__:
        raise SystemExit("Keep assertions enabled for the replay verifier")
    root = P.cwd().resolve()
    if len(sys.argv) != 5:
        raise SystemExit(
            "Run from a disposable, prepared VM lab: bench_stage1_private.py {old|new} LABEL FIRST LAST"
        )
    public = os.environ.get("SCORPIO_PUBLIC", "cargo")
    if public not in ("cargo", "buck2"):
        raise ValueError("unknown public producer")
    strategy = os.environ.get("SCORPIO_BOUNDARY", "")
    assisted = strategy in ("adaptive", "proof", "exact", "cells")
    mode = ("audit" if strategy == "proof" else "project") if assisted else strategy
    assert assisted or strategy in ("", "stock", "direct", "project", "audit")
    if assisted:
        from stage1_admission import Admission

        admission = Admission()
    packed = os.environ.get("SCORPIO_PACKED_DRIVER", "no")
    if packed not in ("yes", "no") or (packed == "yes" and strategy != "project"):
        raise ValueError("only a projected link can opt into a packed driver")
    packed = packed == "yes"
    if packed:
        import stage1_packed as transport
    split = mode in ("direct", "project", "audit")
    if strategy:
        from stage1_hook import workload, sources
    stage = read("stage.json")
    env = stage["env"]
    src = P(env["PWD"])
    out = src.parent / "out"
    host = env["CFG_COMPILER_HOST_TRIPLE"]
    runtime = out / host / "stage1"
    args = read("live.json")
    (lib,) = [P(x.split("=", 1)[1]) for x in args if x.startswith("rustc_driver=")]
    (binary,) = [
        "rustc_main" + x.split("=", 1)[1] for x in args if x.startswith("extra-filename=")
    ]
    leaf = "compiler/rustc/src/main.rs"
    trees = os.environ.get("SCORPIO_STAGE1_TREES", "wt")
    if trees not in ("wt", "layout/wt"):
        raise ValueError("unknown source layout")
    wts = [root / "lab" / trees / str(i) for i in range(16)]
    history = read(P(__file__).with_name("fixtures") / "stage1-chain.json")
    assert (
        len(history) == 21
        and history
        == git(
            src, "rev-list", "--first-parent", "--reverse", "--max-count=21", history[-1]
        ).splitlines()
    )
    assert len({p.resolve(strict=True) for p in [src, *wts]}) == 17

    generations = os.environ.get("SCORPIO_STAGE1_GENERATIONS")
    if generations:
        from stage1_generations import Generations, acknowledge, verify_private

        assert trees == "layout/wt" and public == "buck2" and strategy == "adaptive"
        assert sys.argv[3:] in (["0", "0"], ["1", "20"])

    def validate_checkout(p):
        assert P(git(p, "rev-parse", "--show-toplevel")) == p and (p / ".git").is_file()
        if generations and p != src:
            # The enclosing layout has checked out and verified the full
            # anchor. Through this single-owner barrier only the recorded
            # private leaf can change. A second full namespace walk would
            # measure the verifier; audit all paths again after the batch.
            assert git(p, "rev-parse", "HEAD") == history[0]
            assert git(p, "write-tree") == git(p, "rev-parse", "HEAD^{tree}")
            if sys.argv[3] == "1":
                verify_private(p.parents[1], p, history[0], full=False)
            return
        assert not set(git(p, "ls-files", "--others").splitlines()) - {".scorpio-compiler-tree"}
        assert not (p / ".scorpio-compiler-tree").is_symlink()
        git(p, "diff", "--quiet", "HEAD")

    # Verify the entire checkout, including untracked paths. Keep concurrency
    # bounded even for FUSE source views.
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(validate_checkout, [src, *wts]))
    arm, label, a, b = sys.argv[1:]
    layout = None
    phase = os.environ.get("SCORPIO_STAGE1_PHASE_IO", "off")
    if phase not in ("off", "drain"):
        raise ValueError("unknown IO accounting mode")
    if os.environ.get("SCORPIO_STAGE1_INDEX"):
        from stage1_checkout import IndexLayout

        layout = IndexLayout([src, *wts], os.environ["SCORPIO_STAGE1_INDEX"], first=int(a) == 0)
    order = resolve(read(root / "units.json"), src)
    cg = P("/sys/fs/cgroup") / P("/proc/self/cgroup").read_text().strip().split("::")[
        -1
    ].lstrip("/")
    assert not strategy or arm == "new"
    assert arm in ("old", "new") and re.fullmatch("[a-zA-Z0-9]+", label)
    assert 0 <= int(a) <= int(b) <= 20 and label != "wt"
    repo = P(__file__).resolve().parents[1]
    work = root / "lab" / label
    cell = work / "cell"
    cache = work / "cache"
    logs = cell / "logs"
    scope = "rustc-private"
    platform = sha((root / "live.json").read_bytes() + (root / "stage.json").read_bytes())
    mainname = ".scorpio-compiler-tree"
    runtime_lib = str(runtime / "lib") + ":" + env["LD_LIBRARY_PATH"]
    recipe = dict(
        src=str(src),
        out=str(out),
        producer=[
            "/usr/bin/python3",
            "x.py",
            "build",
            "--config",
            str(out / "engine/batch.toml"),
            "--build-dir",
            str(out),
            "--stage",
            "1",
            "-j",
            "5",
            "compiler/rustc",
        ],
        library=str(lib.relative_to(out)),
        leaf=leaf,
        argv=args,
        binary=binary,
        env={
            k: env[k]
            for k in [
                "PATH",
                "HOME",
                "LANG",
                "USER",
                "CARGO_HOME",
                "LD_LIBRARY_PATH",
                "TZ",
                "CARGO_NET_OFFLINE",
            ]
        },
        leaf_env={"RUSTC_BOOTSTRAP": "1"},
        strip_debug="/usr/bin/strip",
        common_files=[mainname],
        stage1_driver=dict(stage, profile=platform, strip_debug=True),
    )
    labels = ["wt-" + str(i) for i in range(16)]

    if assisted and int(a) > 0:
        # Never fit on the next edit. Carry successful previous observations
        # across the independent Buck2 warm-up call.
        for previous in range(int(a)):
            row = read(work / f"{previous}.json")
            assert row["strategy"] == strategy and row["commit"] == history[previous]
            for event in row["events"]:
                if event["event"] == "screen":
                    admission.update(event)
    if int(a) == 0:
        work.mkdir(mode=0o700)
        cache.mkdir(mode=0o700)
        logs.mkdir(parents=True)
        for j in range(16):
            (work / "inc" / str(j)).mkdir(parents=True)
        for f in [
            "scorpio_action.bzl",
            "rustc_batch.py",
            "build_action.py",
            "crate_session.py",
            "stage1_driver.py",
            "crate_chunks.py",
        ]:
            rel = "script/" + f
            original = sp.check_output(["git", "show", "d9de427:" + rel], cwd=repo)
            assert original == (repo / rel).read_bytes()
            (cell / f).write_bytes(original)
        for f in ["stage1_action.py", "scorpio_stage1.bzl", "observe_stage1.py"]:
            if strategy == "stock":
                original = sp.check_output(["git", "show", "dbe61e4:script/" + f], cwd=repo)
                (cell / f).write_bytes(original)
            else:
                shutil.copyfile(repo / "script" / f, cell / f)
        if public == "buck2":
            for f in [
                "stage1_public.py",
                "stage1_object.py",
                "stage1_units.py",
                "rustc_frontier.py",
            ]:
                shutil.copyfile(repo / "script" / f, cell / f)
        if packed:
            shutil.copyfile(repo / "script/stage1_packed.py", cell / "stage1_packed.py")
        if assisted:
            for f in ("rustc_cohort.py", "rustc_layout.py", "rustc_typed.py"):
                shutil.copyfile(repo / "script" / f, cell / f)
        if split:
            for f in [
                "rustc_boundary.py",
                "stage1_hook.py",
                "demand_elf.py",
                "scorpio_boundary.bzl",
                "capture_rust_link.py",
            ]:
                shutil.copyfile(repo / "script" / f, cell / f)
        (cell / ".buckconfig").write_text(
            "[cells]\n  root = .\n[project]\n  ignore = logs\n[scorpio]\n  cache = "
            + str(cache)
            + "\n  scope = "
            + scope
            + "\n  platform = "
            + platform
            + "\n  policy = adaptive\n"
        )
        (cell / ".buckroot").touch()

    if packed:
        transport.attach(cache, scope, platform)
        codec_sha = sha(transport.ZSTD.resolve(strict=True).read_bytes())
    schedule = os.environ.get("SCORPIO_PRIVATE_SCHEDULE", "rolling")
    if schedule not in ("rolling", "every") or (schedule == "every" and not strategy):
        raise ValueError("unsupported private edit schedule")

    def edit(round_id, member):
        if schedule == "every":
            return round_id
        # Everyone has their own code. Roll groups of four; three full waves
        # and a short edit/undo sequence exercise differing kinds of reuse.
        last = 0
        for v in range(1, round_id + 1):
            if v in (5, 11, 16) or v % 4 == member % 4:
                last = v
            if v == 12 and member < 8:
                last = 12
            if v == 13 and member < 8:
                last = 11
        return last

    def changes(clean, i, j):
        if strategy:
            body, marker = workload(j, edit(i, j))
            return sources(clean, body)[0], marker
        marker = f"scorpio-{j:02d}-r{edit(i, j):02d}"
        old = "    rustc_driver::main()"
        assert clean.count(old) == 1
        text = (
            '    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--scorpio-workspace")) {\n        println!("'
            + marker
            + '");\n        return ExitCode::SUCCESS;\n    }\n'
        )
        return clean.replace(old, text + old), marker + "\n"

    def buildfile(units, requests=None):
        members = {str(j): labels[j] + ".json" for j in range(16)}
        if split:
            return (
                'load("//:scorpio_boundary.bzl","scorpio_boundary_group")\nscorpio_boundary_group(name="wt",units='
                + repr(units)
                + ",library="
                + repr(lib.name)
                + ',driver_runner="observe_stage1.py",members='
                + repr(members)
                + ",mode="
                + repr(mode)
                + ",cohort="
                + repr(assisted)
                + (",live=True" if live_mib else "")
                + (",public=" + repr(requests) if requests is not None else "")
                + ",packed="
                + repr(packed)
                + ")\n"
            )
        if arm == "old":
            return (
                'load("//:scorpio_action.bzl","scorpio_rustc_group")\nscorpio_rustc_group(name="wt",members='
                + repr(members)
                + ',runner="observe_stage1.py",stage1_driver=True,modules=["rustc_batch.py","build_action.py","crate_session.py","crate_chunks.py"])\n'
            )
        return (
            'load("//:scorpio_stage1.bzl","scorpio_stage1_graph")\nscorpio_stage1_graph(name="wt",units='
            + repr(units)
            + ",library="
            + repr(lib.name)
            + ',runner="observe_stage1.py",members='
            + repr(members)
            + ")\n"
        )

    def cleanup():
        sp.run(
            [root / "buck2", "--isolation-dir", isolation, "kill"],
            cwd=cell,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            timeout=30,
        )

    samples = []

    def sample():
        while True:
            samples.append(mem(cg)[1])
            time.sleep(0.1)

    threading.Thread(target=sample, daemon=True).start()
    hot = []
    index = None
    window = None
    window_mib = (
        int(os.environ.get("SCORPIO_QUERY_WINDOW_MIB", "1536")) if strategy == "adaptive" else 0
    )
    if window_mib and (int(a) not in (0, 1) or int(a) == 0 and int(b) != 0):
        raise ValueError("must split warm-up from an isolated replay")
    live_mib = int(os.environ.get("SCORPIO_LIVE_DRIVER_MIB", "0")) if int(a) > 0 else 0
    # Wave zero verifies the unmodified Cargo seed. Activation of the
    # public Buck2 graph is charged to the first measured round.
    link_mode = os.environ.get("SCORPIO_PUBLIC_LINKS", "off")
    if link_mode not in ("exact", "off") or (
        link_mode == "exact"
        and (public != "buck2" or not os.environ.get("SCORPIO_PUBLIC_CACHE"))
    ):
        raise ValueError("exact link reuse requires a scoped Buck2 cache")
    native = public == "buck2" and int(a) > 0
    graph = None
    if native and (
        strategy != "adaptive"
        or int(a) != 1
        or os.environ.get("SCORPIO_LINK_SCRATCH") != "yes"
        or read(work / "0.json")["dirty"] != ["rustc_driver"]
    ):
        raise ValueError("Buck2 public actions require a fresh, exclusive driver-only warm-up")
    isolation = "privategraph"
    live = None
    if live_mib:
        if strategy != "adaptive" or (int(a), int(b)) != (1, 20):
            raise ValueError("live driver requires an exclusive, complete adaptive batch")
        from stage1_live_driver import LiveDriver, ISOLATION
        from stage1_observation import Observation

        isolation = ISOLATION
    cohort = None
    if generations:
        assert schedule == "every"
        if int(a) > 0:
            cohort = Generations(src, wts, generations)
    for i in range(int(a), int(b) + 1):
        samples.clear()
        rev = history[i]
        if i:
            assert git(src, "rev-parse", rev + "^1") == history[i - 1]
        t = git(src, "rev-parse", rev + "^{tree}")
        changed = (
            git(src, "diff", "--name-only", history[i - 1], rev).splitlines()
            if i and not cohort
            else []
        )
        update = transition = propagation = None

        def checkout(j):
            p = wts[j]
            if cohort:
                assert (p / leaf).read_bytes() == expected[j]
                original = clean
            else:
                if i:
                    assert git(p, "rev-parse", "HEAD") == history[i - 1]
                if not generations:
                    git(p, "checkout", "-q", "--detach", rev)
                assert git(p, "rev-parse", "HEAD") == rev and git(p, "write-tree") == t
                if not generations:
                    git(p, "diff-files", "--quiet", "--ignore-submodules=all")
                original = (p / leaf).read_text()
            content, marker = changes(original, i, j)
            (p / leaf).write_text(content)
            return original, content, marker

        os.sync()
        resources = activity(cg)
        disk = stats()
        start = mono()
        if layout and not i:
            layout.initialize()
        if i == 1 and live_mib:
            live = LiveDriver(work, live_mib, os.environ.get("SCORPIO_PARENT_MNT"))
            lifetime.callback(live.close)
            lifetime.callback(cleanup)
        if i == 1 and arm == "new" and os.environ.get("SCORPIO_LINK_SCRATCH") == "yes":
            from stage1_hot import link_scratch

            link_scratch(P(env["CARGO_TARGET_DIR"]) / host / "release", lib, work)
        elif i == 1 and arm == "new" and int(os.environ.get("SCORPIO_HOT_MIB", "0")):
            from stage1_hot import stage

            inc = P(env["CARGO_TARGET_DIR"]) / host / "release/incremental"
            hot = stage(inc, order, work, int(os.environ["SCORPIO_HOT_MIB"]))
        if cohort:
            parent_source = (src / leaf).read_text()
            expected = [changes(parent_source, i - 1, j)[0].encode() for j in range(16)]
            update, transition = cohort.advance(i, history[i - 1], rev, expected)
            assert update.tree == t
            changed = update.paths
        crates = sorted({p.split("/")[1] for p in changed if p.startswith("compiler/")})
        placement = {}
        setup = None
        if assisted and i:
            from rustc_frontier import Frontier

            if index is None:
                inc = P(env["CARGO_TARGET_DIR"]) / host / "release/incremental"
                index = Frontier(
                    src,
                    lib,
                    read(root / "units.json"),
                    order,
                    inc,
                    env,
                    buck_out=cell / "buck-out" if native else None,
                )
                if native:
                    from stage1_catalog import PublicGraph

                    shared = None
                    if os.environ.get("SCORPIO_PUBLIC_CACHE"):
                        shared = (
                            P(os.environ["SCORPIO_PUBLIC_CACHE"]),
                            os.environ["SCORPIO_PUBLIC_SCOPE"],
                            os.environ["SCORPIO_PUBLIC_EPOCH"],
                        )
                    graph = PublicGraph(
                        root / "public.trace",
                        cell,
                        src,
                        lib,
                        env,
                        index,
                        platform,
                        history[0],
                        cache=shared,
                        links=link_mode == "exact",
                    )
                save(work / "frontier.json", index.summary)
                if window_mib:
                    from stage1_window import Window

                    window = Window(inc, work, window_mib, os.environ.get("SCORPIO_PARENT_MNT"))
            if live is not None:
                setup = live.start(index, changed, window)
            else:
                index.begin(changed)
                if window is not None:
                    placement = window.begin(index)
        git(src, "checkout", "-q", "--detach", rev)
        assert git(src, "write-tree") == t
        git(src, "diff-files", "--quiet", "--ignore-submodules=all")
        clean = (src / leaf).read_text()
        leaves = across(checkout)
        if setup is not None:
            placement = setup.result()
        assert len({item[1] for item in leaves}) == 16 and all(x[0] == clean for x in leaves)
        if i == 0:
            (src / "compiler/rustc_driver/src/lib.rs").touch()
        edited = mono()
        projection = git(
            src, "ls-tree", rev, "--", "compiler", "Cargo.lock", "Cargo.toml", "src/version"
        )
        (src / mainname).write_text(projection)
        nodes = graph_inputs(src, rev, order, platform) if arm == "new" else []
        if cohort:
            requests = graph.request_delta(update)
        else:
            requests = graph.request(rev, changed) if graph is not None else None
        rule = buildfile(nodes, requests)
        if not (cell / "BUCK").exists() or (cell / "BUCK").read_text() != rule:
            (cell / "BUCK").write_text(rule)
        if arm == "new":
            driver_plan = dict(
                recipe=recipe,
                cache=str(cache),
                scope=scope,
                platform=platform,
                root=nodes[-1][1],
            )
            if graph is not None:
                driver_plan["buck_public"] = graph.profile
            if packed:
                driver_plan.update(instrument=True, zstd_sha256=codec_sha)
            save(cell / "driver.json", driver_plan)
        if split:
            common = dict(
                clean=clean,
                mode=mode,
                scope=scope,
                cache=str(cache),
                platform=platform,
                instrument=True,
                env=dict(recipe["env"], **recipe["leaf_env"]),
                compile=dict(
                    rustc=args[0], sysroot=args[args.index("--sysroot") + 1], target=host
                ),
            )
            if assisted:
                common["family_policy"] = strategy
                save(cell / "admission.json", admission.decision())
            needed = [
                "libLLVM.so.22.1",
                "libstdc++.so.6",
                "libgcc_s.so.1",
                "libc.so.6",
                "ld-linux-x86-64.so.2",
            ]
            save(
                cell / "public.json",
                dict(
                    common,
                    argv=args,
                    src=str(src),
                    root=nodes[-1][1],
                    members=labels,
                    runtime_lib=runtime_lib,
                    needed=needed,
                    **(dict(zstd_sha256=codec_sha) if packed else {}),
                ),
            )
        for j, name in enumerate(labels):
            _, content, marker = leaves[j]
            check = dict(args=["--scorpio-workspace"], stdout_prefix=marker, stderr="")
            argv = [
                "incremental=" + str(work / "inc" / str(j))
                if a.startswith("incremental=")
                else a
                for a in args
            ]
            if split:
                body, _ = workload(j, edit(i, j))
                plan = dict(common, body=body, source=content, member=name, expected=marker)
                if mode == "audit":
                    plan["oracle_step"] = i
            elif arm == "old":
                plan = dict(
                    version=1,
                    recipe=dict(recipe, argv=argv),
                    local_replay=True,
                    runtime_lib=runtime_lib,
                    edits=[dict(common={mainname: projection}, leaf=content, check=check)],
                )
            else:
                plan = dict(
                    src=str(src),
                    binary=binary,
                    member=name,
                    argv=argv,
                    env=dict(recipe["env"], **recipe["leaf_env"]),
                    strip=recipe["strip_debug"],
                    source=content,
                    check=check,
                    runtime_lib=runtime_lib,
                )
            save(cell / (name + ".json"), dict(plan, workspace=str(wts[j])))
        cmd = [
            root / "buck2",
            "--isolation-dir",
            isolation,
            "build",
            "--show-full-output",
            "-j",
            "16",
            *["//:" + n for n in labels],
        ]
        if arm == "new":
            cmd.append("//:wt__driver")
        index_bytes = layout.measure() if layout else None
        if phase == "drain":
            # Deliberately add one barrier in FS experiments only. This
            # includes checkout, upper changes, graph and session setup.
            os.sync()
            prepared_io = stats()
        before = {f: f.stat().st_mtime_ns for f in logs.iterdir()}
        go = mono()
        monitor = (
            Observation(logs, index, live.pool)
            if live is not None and not native
            else nullcontext()
        )
        with monitor as watch, (work / (str(i) + ".err")).open("w") as f:
            stdout = sp.check_output(cmd, cwd=cell, text=True, stderr=f)
        built = mono()
        (work / (str(i) + ".out")).write_text(stdout)
        outputs = {
            line.split()[0].split(":")[-1]: P(line.split()[1])
            for line in stdout.splitlines()
            if len(line.split()) == 2 and "//:wt-" in line
        }
        assert set(labels) == set(outputs), stdout[-500:]
        assert all(p.resolve().is_relative_to(cell / "buck-out") for p in outputs.values())
        if arm == "new":
            (dll0,) = [
                P(line.split()[1]) for line in stdout.splitlines() if "//:wt__driver " in line
            ]

        def extract(j):
            with zipfile.ZipFile(outputs[labels[j]]) as z:
                (rec,) = json.loads(z.read("manifest.json"))
                data = z.read("bin/0")
            assert sha(data) == rec["leaf"]["sha256"]
            dep = rec["dependency"]
            if arm == "old":
                (dll,) = cache.glob("*/crates/" + dep["key"] + "/ready/" + dep["name"])
            else:
                dll = dll0
            p = work / ("rustc-" + str(i) + "-" + str(j))
            with p.open("xb") as fp:
                fp.write(data)
            p.chmod(0o700)
            e = dict(
                recipe["env"], LD_LIBRARY_PATH=str(dll.absolute().parent) + ":" + runtime_lib
            )
            return rec, p, e, dll

        if packed:
            with zipfile.ZipFile(outputs[labels[0]]) as z:
                (item,) = json.loads(z.read("manifest.json"))
                dep = item["dependency"]
            pin = transport.resident(driver_plan, dll0, dep)
        else:
            pin = nullcontext()
        with pin as raw:
            if packed:
                dll0 = raw
            ready = across(extract)

            def verify(j):
                rec, p, e, dll = ready[j]
                assert (wts[j] / leaf).read_text() == leaves[j][1]
                assert (
                    sp.check_output([p, "--scorpio-workspace"], cwd=wts[j], env=e)
                    == leaves[j][2].encode()
                )
                assert sp.check_output([p, "--version"], cwd=wts[j], env=e).startswith(
                    b"rustc 1.98.0-dev"
                )
                if not generations:
                    (wts[j] / leaf).write_text(clean)
                return rec

            receipts = across(verify)
        copies = [x[1] for x in ready]
        assert len({p.stat().st_ino for p in copies}) == 16 and all(
            p.stat().st_nlink == 1 for p in copies
        )
        assert len({r["leaf"]["sha256"] for r in receipts}) == 16
        assert len({r["dependency"]["sha256"] for r in receipts}) == 1
        validated = mono()
        items = [f for f in logs.iterdir() if before.get(f) != f.stat().st_mtime_ns]
        dirty = []
        fresh = []
        executed = []
        events = []
        for f in items:
            for line in f.read_bytes().splitlines():
                if not line.startswith(b"{"):
                    continue
                e = json.loads(line)
                if "runner" in e:
                    executed.append(e["runner"])
                if "event" in e:
                    events.append(e)
                if e.get("reason") == "compiler-artifact":
                    (fresh if e["fresh"] else dirty).append(e["target"]["name"])
        restored = set()
        if native:
            if dirty or fresh:
                raise ValueError("unexpected Cargo compiler event")
            materialized = graph.validate(events, index, "driver" in executed)
            restored = {
                e["name"]
                for e in events
                if e["event"] == "buck_public" and e["cache"] == "restored"
            }
            dirty = sorted(set(materialized) - restored)
            if cohort:
                propagation = graph.complete_delta(materialized, restored)
            if git(src, "rev-parse", "HEAD") != rev:
                raise ValueError("source changed during execution")
            git(src, "diff-files", "--quiet", "--ignore-submodules=all")
        ruling = None
        if assisted:
            screens = [e for e in events if e["event"] == "screen"]
            if len(screens) > 1:
                raise ValueError("multiple compiler screens")
            if screens:
                ruling = admission.update(screens[0])
        observation = None
        if index is not None:
            source = watch if watch is not None else index
            observation = source.finish(dirty, fresh, "driver" in executed)
            if native:
                graph.validate(events, index, "driver" in executed)
            if window is not None:
                window.end(placement, dirty, i == int(b))
        output_state = None
        if live is not None:
            output_state = live.complete(
                ready[0][3], receipts[0]["dependency"]["sha256"], i == int(b)
            )
            output_state["overlapped_ns"] = watch.elapsed if watch is not None else 0
        if layout and i == int(b):
            layout.verify()
        if generations:
            acknowledge(wts[0].parents[1], i, rev, [sha(item[1].encode()) for item in leaves])
        checked = mono() if assisted else validated
        io_parts = None
        if phase == "drain":
            pre_sync = stats()
        os.sync()
        end = mono()
        delta = difference(activity(cg), resources)
        io = [x - y for x, y in zip(stats(), disk)]
        if phase == "drain":
            points = [disk, prepared_io, pre_sync, [x + y for x, y in zip(io, disk)]]
            io_parts = {
                k: [y - x for x, y in zip(u, v)]
                for k, u, v in zip(("prepare", "run", "sync"), points, points[1:])
            }
        key = receipts[0]["dependency"]["sha256"]
        result = dict(
            schedule=schedule,
            transition=transition,
            propagation=propagation,
            index_bytes=index_bytes,
            io_parts=io_parts,
            producer="buck2" if native else "cargo",
            public_units=len(graph.active) if native else None,
            public_restored=sorted(restored),
            packed_size=dep["packed_size"] if packed else None,
            activity=delta,
            strategy=strategy,
            ruling=ruling,
            forecast=observation,
            placement=placement,
            output_state=output_state,
            post_s=checked - validated,
            events=events,
            private_inputs=[sha(leaf[1].encode()) for leaf in leaves],
            checks=[r.get("driver_check") for r in receipts],
            arm=arm,
            executed=executed,
            i=i,
            commit=rev,
            tree=t,
            crates=crates,
            files=len(changed),
            projection=sha(projection.encode()),
            wall=checked - start,
            checkout=edited - start,
            build=built - go,
            verify=checked - built,
            synced=end - start,
            mem=mem(cg),
            anon=max(samples, default=0),
            io=io,
            sessions=len(items),
            dirty=sorted(dirty),
            fresh=len(fresh),
            driver=key,
            leaf=[r["leaf"]["sha256"] for r in receipts],
            status=[r["leaf"]["status"] for r in receipts],
            actions=[r["leaf"]["key"] for r in receipts],
            revisions=[edit(i, j) for j in range(16)],
            hot=[p.name for p in hot],
            link_scratch=os.environ.get("SCORPIO_LINK_SCRATCH") == "yes",
        )
        save(work / (str(i) + ".json"), result)
        print(
            label,
            i,
            rev[:8],
            round(result["wall"], 3),
            len(items),
            len(dirty),
            [round(x / 2**20) for x in io],
            round(result["mem"][0] / 2**20),
            flush=True,
        )
    dll = ready[0][3]
    if int(b) == 20 and live is None:
        (work / "driver").mkdir()
        shutil.copyfile(dll, work / "driver" / dll.name)
    if live is not None:
        lifetime.close()
    else:
        cleanup()
    if hot:
        from stage1_hot import restore

        restore(hot, work)


if __name__ == "__main__":
    main()
