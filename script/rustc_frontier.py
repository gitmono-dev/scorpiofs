"""Read compiler-issued dependencies and codegen unit names from a sealed build.

No Cargo freshness decision is overridden. A prediction can spend memory
or select a runner. It cannot authorize a cache hit.
"""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import os
import re
import stat

from stage1_units import digest

ARTIFACT = re.compile(r"lib([a-zA-Z0-9_]+)-([0-9a-f]{16})\.(rlib|rmeta|so)\Z")
ARCHIVE = re.compile(rb"([a-zA-Z0-9_]+-[a-f0-9]{16})\.([0-9a-z]+)\.[0-9a-z]+\.rcgu\.o/\n")
MIB = 1 << 20


def identity(file):
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not an ordinary compiler output")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


@lru_cache(4096)
def side(binary):
    match = ARTIFACT.fullmatch(binary.name)
    if match is None:
        raise ValueError("unsupported library filename")
    return binary.with_name(f"{match[1]}-{match[2]}.d")


@lru_cache(8192)
def _path(raw):
    return Path(os.path.normpath(raw))


def records(dfile, src, env=None, *, buck_out=None, staged=None):
    """Only the pinned profile's single-line, unescaped binary dep-info form."""
    reader = dfile if staged is None else staged
    if identity(reader)[-1] > 4 * MIB:
        raise ValueError("unexpected dependency record")
    rows = reader.read_text().splitlines()
    if not rows or not rows[0].startswith(str(dfile) + ": "):
        raise ValueError("unhandled dep-info or environment dependency")
    for note in rows:
        if note.startswith("#"):
            match = re.fullmatch(r"# env-dep:([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?", note)
            if match is None or env is None or env.get(match[1]) != match[2]:
                raise ValueError("unverified compile-time environment")
    line = rows[0][len(str(dfile)) + 2 :]
    if not line or any(s in line for s in ("\\", "#", "$", "\t", ":")):
        raise ValueError("noncanonical dep-info")
    sources = set()
    externs = set()
    for raw in line.split(" "):
        if not raw:
            raise ValueError("empty dependency")
        p = _path(raw)
        if p.is_absolute():
            if p.is_relative_to(src):
                p = p.relative_to(src)
            elif p.suffix in (".rlib", ".rmeta", ".so") and (
                p.is_relative_to(src.parent / "out")
                or (buck_out is not None and p.is_relative_to(buck_out))
            ):
                externs.add(p)
                continue
            else:
                raise ValueError("unbound producer input")
        if ".." in p.parts or p.parts[:1] not in (("compiler",), ("library",)):
            raise ValueError("out of source projection")
        sources.add(str(p))
    if not sources or not externs:
        raise ValueError("missing binary dependencies")
    return sources, externs


def codegen_units(rlib):
    """GNU ar's long-name table identifies the active rustc session."""
    size = identity(rlib)[-1]
    with rlib.open("rb") as f:
        if f.read(8) != b"!<arch>\n":
            return set()
        for _ in range(4):
            head = f.read(60)
            if len(head) != 60 or head[58:] != b"\x60\n" or not head[48:58].strip().isdigit():
                return set()
            n = int(head[48:58])
            if f.tell() + n > size:
                return set()
            if head[:16].rstrip() == b"//":
                if n > MIB:
                    return set()
                names = f.read(n)
                return {
                    stem.decode() + ".o"
                    for key, stem in ARCHIVE.findall(names)
                    if key.decode() == rlib.stem[3:]
                }
            f.seek(n + (n & 1), 1)
    return set()


@dataclass
class Session:
    path: Path
    files: dict
    query: int
    size: int
    generation: str


def session(inc, crate, binary):
    if not crate.isidentifier():
        return None
    units = codegen_units(binary)
    if not units:
        return None
    choices = []
    for d in inc.glob(crate + "-*"):
        if d.is_symlink() or not d.is_dir():
            continue
        versions = []
        for path in d.glob("s-*"):
            q = path / "query-cache.bin"
            if path.is_symlink() or not path.is_dir() or not q.is_file():
                continue
            names = {p.name: p for p in path.glob("*.o")}
            if set(names) != units:
                continue
            snapshots = {k: identity(v) for k, v in names.items()}
            databases = [
                identity(path / k)
                for k in ("query-cache.bin", "dep-graph.bin", "work-products.bin")
            ]
            query_bytes = sum(s[-1] for s in databases)
            total = query_bytes + sum(s[-1] for s in snapshots.values())
            versions.append(
                (databases[0][3], Session(d, snapshots, query_bytes, total, path.name))
            )
        if versions:
            choices.append(max(versions, key=lambda x: x[0])[1])
    # Two toolchains with the same codegen names are not interchangeable.
    return choices[0] if len(choices) == 1 else None


@dataclass
class Evidence:
    files: set
    children: set
    binary: Path
    stamp: tuple
    package: str
    dynamic: bool


def inspect(src, lib, units, order, env, memo, buck_out=None):
    """Anchor all sidecars in the active driver, never pick the newest *.d."""
    _, externs = records(side(lib), src, env, buck_out=buck_out)
    bins = defaultdict(set)
    for file in externs:
        match = ARTIFACT.fullmatch(file.name)
        if match:
            bins[match[1]].add(side(file))
    result = {}
    denied = {}
    declared = defaultdict(set)
    rows = units["units"]
    names = {i: rows[i]["target"]["name"] for i, p, _, _ in order if p}
    for i, p, _, deps in order:
        if p:
            declared[names[i]].update(names[d] for d in deps if d in names)
    resolved = {}
    edges = {}
    for i, p, _, deps in order:
        if not p:
            continue
        row = rows[i]["target"]
        name = row["name"]
        if row["kind"] == ["custom-build"]:
            denied[f"{p}:{i}"] = "custom-build"
            continue
        if row["kind"] == ["dylib"] and name == "rustc_driver":
            denied[name] = "always-verify-driver"
            continue
        if name in result or name in denied:
            result.pop(name, None)
            denied[name] = "ambiguous"
            continue
        try:
            if len(bins[name]) != 1:
                raise ValueError("no unique active dependency")
            (dep,) = bins[name]
            tag = identity(dep)
            if dep not in memo or memo[dep][0] != tag:
                memo[dep] = (tag, records(dep, src, env, buck_out=buck_out))
            sources, used = memo[dep][1]
            if str(_path(row["src_path"]).relative_to(src)) not in sources:
                raise ValueError("different source root")
            dynamic = row["kind"] != ["lib"] or any(
                rows[d]["target"]["kind"] == ["custom-build"] for d in deps
            )
            linked = dep.with_name(
                "lib" + dep.stem + (".so" if row["kind"] == ["proc-macro"] else ".rlib")
            )
            if linked not in externs:
                raise ValueError("no active binary")
            checks = [dep, linked]
            if linked.suffix == ".rlib":
                checks.append(linked.with_suffix(".rmeta"))
            stamp = tuple(identity(f) for f in checks)
            result[name] = Evidence(sources, set(), linked, stamp, p, dynamic)
            resolved[dep] = name
            edges[name] = used
        except (OSError, ValueError) as err:
            denied[name] = type(err).__name__
    bindings = {
        file: resolved[side(file)]
        for file in externs
        if ARTIFACT.fullmatch(file.name) and side(file) in resolved
    }
    for name, item in result.items():
        item.children = {bindings[f] for f in edges[name] if f in bindings}
        item.children.update(declared[name].intersection(result))
    return result, denied


def predict(data, changed):
    """Use positive file and binary edges. Missing negative evidence is not a hit."""
    paths = set(changed)
    direct = {name for name, item in data.items() if paths.intersection(item.files)}
    extra = {
        name
        for name, item in data.items()
        if any(p.startswith(item.package + "/") for p in paths)
    }
    if any(
        p in {"Cargo.lock", "Cargo.toml", "src/version"}
        or (
            p.startswith(("compiler/", "library/proc_macro/"))
            and p.endswith(("/Cargo.toml", "/build.rs"))
        )
        or (
            p.startswith(("compiler/", "library/proc_macro/"))
            and not any(p.startswith(t.package + "/") for t in data.values())
        )
        for p in paths
    ):
        extra.update(data)
    flagged = direct | extra
    while True:
        grew = {name for name, item in data.items() if flagged.intersection(item.children)}
        if grew.issubset(flagged):
            return direct, flagged
        flagged |= grew


def catalog(data, denied):
    nodes = {
        name: dict(
            sources=sorted(row.files),
            children=sorted(row.children),
            special=row.dynamic,
            package=row.package,
        )
        for name, row in sorted(data.items())
    }
    return dict(nodes=nodes, denied=denied, signature=digest(nodes))


class Frontier:
    def __init__(self, src, lib, units, order, inc, env, *, buck_out=None):
        self.args = (src, lib, units, order, dict(env), {}, buck_out)
        self.inc = inc
        self._refresh()

    def _refresh(self):
        try:
            self.data, self.denied = inspect(*self.args)
        except (OSError, ValueError):
            self.data, self.denied = {}, {"driver": "unavailable"}
        self.summary = catalog(self.data, self.denied)

    def current(self, ns):
        out = {}
        for name in sorted(ns):
            item = self.data[name]
            if item.dynamic:
                continue
            try:
                slot = session(self.inc, name, item.binary)
                if slot is not None:
                    out[name] = slot
            except (OSError, ValueError):
                pass
        return out

    def begin(self, changed):
        self.direct, self.flagged = predict(self.data, changed)
        self.before = self.current(self.flagged)
        return self.before

    def finish(self, dirty, fresh, executed):
        prior = self.data
        initial = self.summary["signature"]
        actual = set(dirty) & set(prior)
        if executed:
            self._refresh()
        post = self.current(actual & set(self.data))
        cgu = {}
        for name, now in post.items():
            old = self.before.get(name)
            if old is None:
                continue
            # Hard linking a green CGU can change ctime but not mtime or size.
            reused = sum(
                1
                for k, s in now.files.items()
                if k in old.files and s[:2] + s[3:] == old.files[k][:2] + old.files[k][3:]
            )
            cgu[name] = [reused, len(now.files), now.query]
        expected = {n for n, d in prior.items() if n not in self.flagged and not d.dynamic}
        checked = {
            n
            for n in expected
            if n in self.data
            and n in fresh
            and n not in actual
            and prior[n].stamp == self.data[n].stamp
        }
        return dict(
            issued=bool(executed),
            old=initial,
            current=self.summary["signature"],
            direct=sorted(self.direct),
            projected=sorted(self.flagged),
            matched=sorted(actual),
            potential=sorted(expected),
            confirmed=sorted(checked),
            unexpected=sorted(actual - self.flagged),
            conservative=sorted(self.flagged - actual),
            cgu=cgu,
        )
