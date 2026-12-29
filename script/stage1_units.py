"""Compile a locked Cargo unit graph into scoped Buck2 Rust dependencies."""

import hashlib
import json
from pathlib import Path
import subprocess


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def resolve(units, src):
    """Identify compiler packages by source path, keeping host and target units distinct."""
    rows = units["units"]
    (root,) = units["roots"]
    if rows[root]["target"]["name"] != "rustc_driver":
        raise ValueError("expected a single rustc_driver root")
    ordered, visiting, done = [], set(), set()

    def walk(i):
        if type(i) is not int or not 0 <= i < len(rows) or i in visiting:
            raise ValueError("invalid or cyclic Cargo edge")
        if i in done:
            return
        visiting.add(i)
        row = rows[i]
        path = Path(row["target"]["src_path"])
        if not path.is_absolute():
            raise ValueError("expected an absolute unit source")
        path = path.resolve(strict=True)
        package = None
        if path.is_relative_to(src):
            rel = path.relative_to(src).parts
            if len(rel) < 3 or rel[0] not in ("compiler", "library"):
                raise ValueError("unexpected local dependency")
            package = "/".join(rel[:2])
        children = [item["index"] for item in row["dependencies"]]
        for child in children:
            walk(child)
        ordered.append((i, package, digest(row), children))
        visiting.remove(i)
        done.add(i)

    walk(root)
    return ordered


def project(order, trees, platform):
    """Each unit includes its settings, source tree and ordered dependency keys."""
    keys = {}
    nodes = []
    for i, package, flags, deps in order:
        source = trees[package] if package else "pinned-external"
        key = digest(["stage1-unit-v1", platform, flags, source, [keys[d] for d in deps]])
        keys[i] = key
        nodes.append([i, key, deps])
    return nodes


def graph_inputs(src, rev, order, profile):
    # A fixed external LLVM, vendored dependencies and sysroot are part of profile.
    def ls(*args):
        result = subprocess.check_output(["git", "ls-tree", rev, *args], cwd=src, text=True)
        return {line.split("\t", 1)[1]: line.split("\t", 1)[0] for line in result.splitlines()}

    trees = ls("compiler/", "library/proc_macro")
    packages = {p for _, p, _, _ in order if p}
    base = ls("Cargo.toml", "Cargo.lock", "src/version")
    if len(base) != 3:
        raise ValueError("incomplete source projection")
    # Unknown files and packages conservatively invalidate every unit.
    extra = {p: v for p, v in trees.items() if p not in packages}
    settings = digest([profile, base, extra])
    return project(order, {p: trees[p] for p in packages}, settings)


def hot_candidates(order, incremental, limit):
    """Choose high fan-in dependencies under a byte budget without future edits."""
    if limit <= 0:
        return []
    packages = {i: p for i, p, _, _ in order}
    fanout = {}
    for i, _, _, children in order:
        for child in children:
            if packages[child]:
                fanout.setdefault(packages[child], set()).add(i)
    candidates = []
    for pkg, parents in fanout.items():
        pkg = Path(pkg).name
        if len(parents) < 2 or not pkg.isidentifier():
            continue
        dirs = [d for d in incremental.glob(pkg + "-*") if d.is_dir() and not d.is_symlink()]
        if dirs:
            d = max(dirs, key=lambda p: p.stat().st_mtime_ns)
            size = sum(p.stat().st_size for p in d.rglob("*") if p.is_file())
            if size >= 8 * 1024**2:
                candidates.append((len(parents), size, d))
    selected = []
    for _, size, path in sorted(candidates, reverse=True):
        if size <= limit:
            selected.append(path)
            limit -= size
    return selected
