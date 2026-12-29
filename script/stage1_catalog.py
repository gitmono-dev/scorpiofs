"""Seal the Cargo-to-Buck handoff for the existing offline rustc stage1 fixture.

Only use a private exec trace captured from this seed's original, trusted
bootstrap. Numeric Cargo jobserver descriptors cannot cross into Buck.
"""

import ast
import json
import re
from pathlib import Path
import subprocess

from rustc_frontier import records, side
from stage1_units import digest
from stage1_public import digest as file_hash, require

DRIVER = "rustc_driver"


def exec_records(stream):
    """Rejoin only a matching PID's interrupted strace -f execve syscall."""
    pending = {}
    for line in stream:
        split = re.fullmatch(r"(\d+)\s+(execve\(.*) <unfinished \.\.\.>\s*", line)
        if split:
            pid, prefix = split.groups()
            require(pid not in pending, "overlapping execve for one process")
            pending[pid] = prefix
            continue
        resumed = re.fullmatch(r"(\d+)\s+<\.\.\. execve resumed>(.*)\n?", line)
        if resumed:
            pid, suffix = resumed.groups()
            require(pid in pending, "missing start of execve")
            line = pending.pop(pid) + suffix
        yield line
    require(not pending, "incomplete execve at end of trace")


def captures(trace, compiler, selection):
    plans = {}
    with trace.open() as fp:
        for line in exec_records(fp):
            if "execve(" not in line or '"--crate-name"' not in line:
                continue
            if not line.rstrip().endswith("= 0"):
                raise ValueError("incomplete or failed rustc exec")
            cmd, argv, pairs = ast.literal_eval(
                "(" + line.split("execve(", 1)[1].rsplit(")", 1)[0] + ")"
            )
            if cmd != compiler or argv[:2] != [cmd, "--crate-name"]:
                continue
            name = argv[2]
            if name not in selection:
                continue
            require(name not in plans and argv.count("--out-dir") == 1, "ambiguous public unit")
            env = dict(item.split("=", 1) for item in pairs)
            require(len(env) == len(pairs), "duplicate environment entry")
            env.pop("CARGO_MAKEFLAGS", None)
            plans[name] = argv, env
    require(set(plans) == set(selection), "incomplete stage1 capture")
    return plans


def package(path):
    parts = Path(path).parts
    require(len(parts) >= 3 and parts[0] in ("compiler", "library"), "unexpected source")
    return "/".join(parts[:2])


def validate_args(name, argv, env, stage, binary):
    kind = "dylib" if name == DRIVER else "lib"
    emits = "--emit=dep-info,link" if name == DRIVER else "--emit=dep-info,metadata,link"
    require(
        argv[0] == stage["RUSTC_REAL"] == env["RUSTC_REAL"]
        and argv[1:3] == ["--crate-name", name]
        and argv.count("--crate-type") == 1
        and argv[argv.index("--crate-type") + 1] == kind
        and [a for a in argv if a.startswith("--emit")] == [emits]
        and argv[argv.index("--out-dir") + 1] == str(binary.parent)
        and argv[argv.index("--target") + 1] == stage["CFG_COMPILER_HOST_TRIPLE"]
        and argv[argv.index("--sysroot") + 1] == stage["RUSTC_SYSROOT"]
        and "binary-dep-depinfo" in argv
        and env["PWD"] == stage["PWD"]
        and env["CARGO_CRATE_NAME"] == name
        and env["CARGO_NET_OFFLINE"] == "true"
        and env["RUSTC_STAGE"] == "0",
        "not the sealed target command",
    )
    tag = binary.stem.split("-")[-1]
    require("extra-filename=-" + tag in argv, "different crate flavor")


def ordered(dependencies, active):
    """Deterministic provider order. No consumer can see an inactive fallback."""
    todo = set(active)
    result = []
    while todo:
        ready = sorted(c for c in todo if not todo.intersection(dependencies[c]))
        if not ready:
            raise ValueError("cyclic public dependencies")
        result.extend(ready)
        todo.difference_update(ready)
    return result


def recipes(trace, src, lib, stage, data, platform):
    ordinary = {c: v for c, v in data.items() if not v.dynamic}
    require(ordinary and DRIVER not in ordinary, "invalid active units")
    frozen = {v.binary.parent: c for c, v in ordinary.items()}
    require(len(frozen) == len(ordinary), "overlapping unit outputs")
    entries = {c: v.binary for c, v in ordinary.items()}
    entries[DRIVER] = lib
    plans = captures(trace, stage["RUSTC_REAL"], entries)
    profile = digest(
        ["stage1-public-v1", platform, file_hash(trace), file_hash(Path(stage["RUSTC_REAL"]))]
    )
    jobs = {}
    for c, path in entries.items():
        argv, env = plans[c]
        validate_args(c, argv, env, stage, path)
        files, imports = records(side(path), src, env)
        require(
            str((src / argv[4]).resolve().relative_to(src)) in files,
            "source root differs from capture",
        )
        packages = sorted({package(p) for p in files})
        deps = {
            frozen[p]
            for arg in argv
            if arg.startswith("dependency=")
            and (p := Path(arg[11:])) in frozen
            and frozen[p] != c
        }
        expected = set(ordinary) if c == DRIVER else ordinary[c].children & set(ordinary)
        require(deps == expected, "search paths do not match resolved units")
        suffix = ".rlib" if c == DRIVER else ".rmeta"
        require(
            all(entries[k].with_suffix(suffix) in imports for k in deps),
            "missing compiler-issued dependency",
        )
        jobs[c] = dict(
            name=c,
            original=str(path),
            argv=argv,
            env=env,
            packages=packages,
            profile=profile,
            deps=sorted(deps),
            external=sorted(map(str, imports)),
            dependencies=[str(entries[k]) for k in sorted(deps)],
        )
    return profile, jobs


def trees(src, rev):
    result = {}
    data = subprocess.check_output(
        ["git", "ls-tree", "-z", rev, "--", "compiler/", "library/proc_macro"],
        cwd=src,
    )
    for line in data.decode().split("\0"):
        if line:
            obj, path = line.split("\t", 1)
            result[path] = obj
    return result


def select(jobs, changed, base, current, active):
    """Only promote the changed cone, retaining already-promoted bindings.

    The sealed fixture does not re-resolve dependencies or build scripts.
    Reject those changes before Buck can consume any previous outputs.
    """
    packages = {p for c, j in jobs.items() if c != DRIVER for p in j["packages"]}
    frozen = {p: value for p, value in base.items() if p not in packages}
    require(
        frozen == {p: value for p, value in current.items() if p not in packages},
        "new/removed package or change to a special unit",
    )
    require(all(p in current for p in packages), "removed Rust package")
    require(
        not any(
            f in ("Cargo.lock", "Cargo.toml", "src/version")
            or (
                f.startswith(("compiler/", "library/proc_macro/"))
                and f.endswith(("/Cargo.toml", "/build.rs"))
            )
            for f in changed
        ),
        "configuration or generated inputs require a new capture",
    )
    deps = {c: set(j["deps"]) for c, j in jobs.items() if c != DRIVER}
    for c in ordered(deps, deps):
        if active.intersection(deps[c]) or any(
            base[p] != current[p] for p in jobs[c]["packages"]
        ):
            active.add(c)
    result = []
    for c in ordered(deps, active):
        job = jobs[c]
        key = digest([[p, current[p]] for p in job["packages"]])
        stem = Path(job["original"]).stem.removeprefix("lib")
        result.append((c, stem, key, sorted(active.intersection(deps[c]))))
    return result


def invalidated(jobs, changed, before, current):
    """Track *this* transition separately from the monotone promoted set.

    The path proof and Git package objects must agree. Existing Buck targets
    stay bound across a revert. A candidate is not authority to skip a build:
    Buck2 still evaluates the declared source key and compiler-issued edges.
    """
    changed_packages = {
        package(path)
        for path in changed
        if path.startswith(("compiler/", "library/proc_macro/"))
    }
    changed_trees = {
        k for k in before.keys() | current.keys() if before.get(k) != current.get(k)
    }
    require(changed_packages == changed_trees, "delta disagrees with compiler trees")
    deps = {c: set(job["deps"]) for c, job in jobs.items() if c != DRIVER}
    direct = {c for c in deps if changed_packages.intersection(jobs[c]["packages"])}
    affected = direct.copy()
    for c in ordered(deps, deps):
        if affected.intersection(deps[c]):
            affected.add(c)
    return direct, affected


class PublicGraph:
    def __init__(
        self,
        trace,
        cell,
        src,
        lib,
        stage,
        index,
        platform,
        revision,
        *,
        cache=None,
        links=False,
    ):
        self.src = src
        self.profile, self.jobs = recipes(trace, src, lib, stage, index.data, platform)
        self.anchor = trees(src, revision)
        self.revision = revision
        self.current = self.anchor
        self.pending = None
        self.bindings = {}
        require(not links or cache is not None, "link cache requires a bootstrap domain")
        if cache is not None:
            from stage1_object import HEX
            from build_action import private

            root, scope, epoch = cache
            require(
                root.is_absolute()
                and root.resolve(strict=True) == private(root)
                and scope
                and HEX.fullmatch(epoch),
                "invalid shared bootstrap domain",
            )
            domain = digest(["stage1-domain-v1", scope, epoch, revision, self.anchor])
            for name, job in self.jobs.items():
                if name != DRIVER or links:
                    job.update(domain=domain, cache_root=str(root))
        self.active = set()
        self.ordinary = set(self.jobs) - {DRIVER}
        self.expected = set(index.data)
        folder = cell / "commands"
        folder.mkdir(mode=0o700)
        for name, command in self.jobs.items():
            with (folder / (name + ".json")).open("x") as f:
                json.dump(command, f, sort_keys=True)

    def request(self, revision, changed):
        units = select(self.jobs, changed, self.anchor, trees(self.src, revision), self.active)
        return self.profile, units

    def request_delta(self, update):
        """Use the exact published paths for the next Buck2 analysis."""
        require(
            self.pending is None and update.previous == self.revision, "stale Buck2 transition"
        )
        current = trees(self.src, update.revision)
        direct, affected = invalidated(self.jobs, update.paths, self.current, current)
        # Activate only the new reverse closure, retaining prior providers.
        # select also rechecks sealed inputs, package removals and generated code.
        active = set(self.active)
        units = select(self.jobs, update.paths, self.current, current, active)
        require(active == self.active | affected, "under-specified public dependencies")
        bindings = {row[0]: row for row in units}
        require(
            all(self.bindings.get(c) == bindings[c] for c in active - affected),
            "unaffected provider changed key",
        )
        self.active = active
        self.pending = (update, current, bindings, direct, affected)
        return self.profile, units

    def complete_delta(self, materialized, restored):
        update, current, bindings, direct, affected = self.pending
        ran = set(materialized) - {DRIVER}
        require(
            ran <= affected and set(restored) <= set(materialized),
            "Buck2 action outside the proved reverse closure",
        )
        self.current, self.bindings = current, bindings
        self.revision, self.pending = update.revision, None
        return dict(
            direct=sorted(direct),
            downstream=sorted(affected - direct),
            materialized=sorted(ran),
            pruned=sorted(affected - ran),
            restored=sorted(ran & set(restored)),
            compiled=sorted(ran - set(restored)),
            driver=DRIVER in materialized,
            driver_restored=DRIVER in restored,
            binding=digest([self.profile, sorted(bindings.values())]),
        )

    def validate(self, events, index, expected_driver):
        ran = [e["name"] for e in events if e["event"] == "buck_public"]
        require(
            len(ran) == len(set(ran)) and set(ran) - {DRIVER} <= self.active,
            "duplicate or unplanned public execution",
        )
        require((DRIVER in ran) == expected_driver, "missing Buck2 driver event")
        require(set(index.data) == self.expected, "lost compiler evidence")
        return sorted(ran)
