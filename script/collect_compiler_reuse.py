#!/usr/bin/env python3
"""Extract a path-free, executable-free set of receipts from the verified VM lab."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


def read(p):
    return json.loads(p.read_bytes())


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def write(z, key, item):
    blob = (
        json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode()
    for word in (
        b"/home/",
        b"/tmp/",
        b"/root/",
        b"PRIVATE KEY",
        b"RUSTFLAGS=",
        b"://",
        b"ssh-",
        b"\\\\Users\\\\",
    ):
        if word in blob:
            raise ValueError(f"Unexpected path or sensitive marker in {key}")
    info = ZipInfo(key)
    info.compress_type = ZIP_DEFLATED
    z.writestr(info, blob)


def history(root):
    cfg = read(root / "stage.json")["env"]
    src = Path(cfg["PWD"])
    ids = read(root / "commits.json")

    def git(*args):
        return run("git", "-C", str(src), *args)

    assert (
        len(ids) == 21
        and ids
        == git(
            "rev-list", "--first-parent", "--max-count=21", "--reverse", ids[-1]
        ).splitlines()
    )
    result = []
    for i, rev in enumerate(ids):
        tree = git("rev-parse", rev + "^{tree}")
        parent = git("rev-parse", rev + "^1") if i else None
        assert not i or parent == ids[i - 1]
        paths = git("diff", "--name-only", parent, rev).splitlines() if i else []
        assert len(set(paths)) == len(paths)
        assert all(not p.startswith("/") and ".." not in Path(p).parts for p in paths)
        result.append(dict(i=i, commit=rev, parent=parent, tree=tree, paths=paths))
    return result


def cargo_files(w):
    chunks = []
    for p in (w / "cell/logs").iterdir():
        if not p.name.isdecimal():
            continue
        name = p.stat().st_mtime_ns
        lines = [json.loads(s) for s in p.read_text().splitlines() if s.startswith("{")]
        assert lines[0] == dict(runner="driver")
        assert all(q.get("reason") == "compiler-artifact" for q in lines[1:])
        items = [(r["target"]["name"], r["fresh"]) for r in lines[1:]]
        assert items and all(isinstance(status, bool) for _, status in items)
        chunks.append((name, items))
    if len({mtime for mtime, _ in chunks}) != len(chunks):
        raise ValueError("ambiguous order of producer logs")
    return iter(v for _, v in sorted(chunks))


def collect_arm(z, w, chain, prior):
    assert w.is_dir() and not w.is_symlink() and (w / "passed").is_file(), w.name
    cargo = cargo_files(w)
    seen = set()
    seen_logs = Counter()
    # For tagged subprocesses an independent trace of JSON actions must match.
    for p in (w / "cell/logs").iterdir():
        if not p.name.isdecimal():
            row = read(p)
            assert row.get("event") in (
                "screen",
                "combine",
                "bridge",
                "activate",
                "link",
                "hook",
            )
            seen_logs[json.dumps(row, sort_keys=True)] += 1
    rows = []
    for i, step in enumerate(chain):
        row = read(w / f"{i}.json")
        assert row["i"] == i and step["commit"] == row["commit"] and step["tree"] == row["tree"]
        assert len(step["paths"]) == row["files"] and row["revisions"] == [i] * 16
        assert len(set(row["private_inputs"])) == len(set(row["leaf"])) == 16
        assert not seen.intersection(row["private_inputs"])
        seen.update(row["private_inputs"])
        for event in row["events"]:
            seen_logs[json.dumps(event, sort_keys=True)] -= 1
        assert row["executed"] in ([], ["driver"])
        artifacts = next(cargo) if row["executed"] else []
        dirty = sorted(k for k, f in artifacts if not f)
        assert dirty == row["dirty"] and len(artifacts) == len(dirty) + row["fresh"]
        row["cargo_fresh_names"] = sorted(n for n, f in artifacts if f)
        if row.get("forecast"):
            f = row["forecast"]
            assert not set(f["confirmed"]) - set(row["cargo_fresh_names"])
            assert f["issued"] == bool(artifacts)
        for j, digest in enumerate(row["leaf"]):
            image = w / f"rustc-{i}-{j}"
            assert image.is_file() and not image.is_symlink() and image.stat().st_nlink == 1
            assert hashlib.sha256(image.read_bytes()).hexdigest() == digest
        rows.append(row)
    assert next(cargo, None) is None and not any(seen_logs.values())
    (driver,) = (w / "driver").glob("*.so")
    if rows[-1]["driver"] not in prior:
        with driver.open("rb") as f:
            checked = hashlib.file_digest(f, "sha256").hexdigest()
        assert checked == rows[-1]["driver"]
        prior[checked] = (driver.stat().st_dev, driver.stat().st_ino)
    assert (driver.stat().st_dev, driver.stat().st_ino) == prior[rows[-1]["driver"]]
    write(z, f"runs/{w.name}.json", dict(rows=rows, passed=read(w / "passed")))
    return rows


def declared_units(path, catalog):
    """Export Cargo edges for the exact active set, without machine-specific paths."""
    raw = path.read_bytes()
    units = json.loads(raw)["units"]
    nodes = catalog["nodes"]
    edges = {}
    for unit in units:
        name = unit["target"]["name"]
        if name in nodes:
            assert name not in edges
            assert "/" + nodes[name]["package"] + "/" in unit["target"]["src_path"]
            children = {units[d["index"]]["target"]["name"] for d in unit["dependencies"]}
            edges[name] = sorted(children.intersection(nodes))
    assert set(edges) == set(nodes)
    return dict(units_sha256=hashlib.sha256(raw).hexdigest(), edges=edges)


def main():
    if not __debug__:
        raise SystemExit("Assertions required")
    ap = argparse.ArgumentParser()
    ap.add_argument("file", type=Path)
    ap.add_argument("labels", nargs="+")
    arg = ap.parse_args()
    root = Path.cwd()
    assert len(set(arg.labels)) == len(arg.labels)
    assert all(re.fullmatch(r"[a-z]+[0-9]+", label) for label in arg.labels)
    chain = history(root)
    cfg = read(root / "stage.json")["env"]
    ref = run("git", "-C", root.parent / "v16", "rev-parse", "HEAD")
    code = run("git", "-C", root.parent / "scorpiofs", "write-tree")
    assert code == (root / "code.tree").read_text().strip()
    base = dict(
        revision=ref,
        code_tree=code,
        kernel=run("uname", "-r"),
        rustc_target=cfg["CFG_COMPILER_HOST_TRIPLE"],
        buck=run(root / "buck2", "--version"),
        git=run("git", "--version"),
        python=run("python3", "--version"),
        cpus=os.cpu_count(),
        units=len(read(root / "units.json")["units"]),
        trial_order=arg.labels,
        mem_kib=int(Path("/proc/meminfo").read_text().split()[1]),
        protocol_sha=hashlib.sha256((root / "protocol.txt").read_bytes()).hexdigest(),
        live_tree=(root / "live.tree").read_text().strip(),
        driver_sha=hashlib.sha256((root / "driver.sha256").read_bytes()).hexdigest(),
        repeat_sha=hashlib.sha256((root / "repeat.sha256").read_bytes()).hexdigest(),
        addendum_sha=hashlib.sha256((root / "addendum.sha256").read_bytes()).hexdigest(),
        frozen_sha=hashlib.sha256((root / "frozen.sha256").read_bytes()).hexdigest(),
    )
    prior = {}
    with ZipFile(arg.file, "x") as z:
        write(z, "fixture.json", dict(metadata=base, history=chain))
        saved = False
        for lab in arg.labels:
            w = root / "lab" / lab
            rows = collect_arm(z, w, chain, prior)
            if (w / "frontier.json").is_file():
                graph = read(w / "frontier.json")
                assert graph["signature"] == rows[1]["forecast"]["old"]
                if not saved:
                    first = graph
                    write(z, "frontier.json", graph)
                    write(z, "declared.json", declared_units(root / "units.json", first))
                    saved = True
                assert graph == first
            print(lab, len(rows), flush=True)
    with arg.file.open("rb") as f:
        print(hashlib.file_digest(f, "sha256").hexdigest(), arg.file.stat().st_size)


if __name__ == "__main__":
    main()
