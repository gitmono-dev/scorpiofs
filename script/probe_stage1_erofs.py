#!/usr/bin/env python3
"""Check the real unprivileged image command and every tracked source entry.

Run inside a private VM mount namespace before timing. Writes only to a
fresh disposable directory. No FUSE configuration is read or changed.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from bench_stage1_layout import Layout, ROOT, anchor, mkdir, mounted, run
from stage1_checkout import check, command
from stage1_erofs import Erofs, COUNTERS
from stage1_native import get


def walk(folder):
    result = {}

    def visit(path):
        for p in path.iterdir():
            rel = str(p.relative_to(folder))
            s = p.lstat()
            if stat.S_ISREG(s.st_mode):
                with p.open("rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
                value = ("file", bool(s.st_mode & 0o111), s.st_size, digest)
            elif stat.S_ISLNK(s.st_mode):
                value = ("link", os.readlink(p))
            elif stat.S_ISDIR(s.st_mode):
                value = ("directory",)
                visit(p)
            else:
                raise ValueError("invalid source type")
            result[rel] = value

    visit(folder)
    return result


def identity(items):
    return hashlib.sha256(
        json.dumps(items, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def probe(root, base, manifest, db, ref):
    seed = mkdir(base / "seed")
    lower = mkdir(base / "lower")
    anchor(db, seed, ref)
    expected = walk(seed)
    target = Erofs(root, base, manifest)
    gate = threading.Barrier(2)

    def one():
        gate.wait(timeout=15)
        start = time.monotonic_ns()
        receipt = target.export()
        return start, time.monotonic_ns(), receipt

    try:
        target.start(seed)
        with ThreadPoolExecutor(max_workers=2) as pool:
            interval = [pool.submit(one) for _ in range(2)]
            times = [f.result() for f in interval]
        check(max(t[0] for t in times) < min(t[1] for t in times), "non-overlapping exports")
        cold, contended = sorted((t[2] for t in times), key=lambda v: v["reused"])
        check(
            cold["reused"] is False
            and contended["reused"] is True
            and cold["image"] == contended["image"],
            "different or duplicate image",
        )
        info = cold["image"]
        entries = {p.name for p in target.cache.iterdir()}
        check(
            entries == {info["key"], info["key"] + ".lock"}, "partial or duplicate cache entry"
        )
        shutil.rmtree(seed)
        stats = get(target.reader.url + "/stats")
        hit = target.export()
        later = get(target.reader.url + "/stats")
        check(
            hit["reused"] is True
            and info == hit["image"]
            and all(later[k] == stats[k] for k in COUNTERS),
            "warm export touched source",
        )
        target.image = info
        # A successful online resolve in the wrong scope must not reveal the
        # cached checkout. This fixture always returns the /project descriptor.
        try:
            target.export(scope="/other", capture_errors=True)
        except subprocess.CalledProcessError as exc:
            check(
                b"IntegrityError: resolve response violates its selected contract or requested view"
                in exc.stderr,
                "scope test failed for the wrong reason",
            )
        else:
            raise ValueError("wrong scope reused an image")
        check({p.name for p in target.cache.iterdir()} == entries, "unauthorized cache write")

        # The fixture accepts both identities. Even with identical exposed
        # bytes and the same epoch, a distinct credential gets a private key.
        original_config = target.reader.conf.read_text()
        with target.reader.conf.open("a") as f:
            f.write('mst2_auth_token = "public-fixture-second-identity"\n')
        other = target.export()
        target.reader.conf.write_text(original_config)
        check(
            not other["reused"]
            and other["image"]["snapshot_id"] == info["snapshot_id"]
            and other["image"]["key"] != info["key"],
            "credential domain collapsed",
        )

        # An unmounted disposable copy with a changed byte must fail closed.
        original = target.cache
        cache = mkdir(target.home / "damage")
        duplicate = cache / info["key"]
        shutil.copytree(original / info["key"], duplicate)
        boot = duplicate / "bootstrap"
        boot.chmod(0o600)
        with boot.open("r+b") as f:
            byte = f.read(1)
            f.seek(0)
            f.write(bytes([byte[0] ^ 1]))
        boot.chmod(0o400)
        target.cache = cache
        try:
            target.export(capture_errors=True)
        except subprocess.CalledProcessError as exc:
            check(
                b"does not match its sealed manifest" in exc.stderr,
                "unexpected corruption diagnostic",
            )
        else:
            raise ValueError("changed bootstrap was accepted")
        target.cache = original
        shutil.rmtree(cache)

        target.activate(lower)
        actual = walk(lower)
        differences = [
            p for p in sorted(set(actual) | set(expected)) if actual.get(p) != expected.get(p)
        ]
        check(
            not differences,
            f"image differs at {len(differences)} paths, first {differences[:3]}",
        )
        check(sum(v[0] != "directory" for v in actual.values()) == info["files"], "file count")
        return dict(
            cold=cold,
            contended=contended,
            hit=hit,
            overlap=True,
            damaged_rejected=True,
            scope_rejected=True,
            credential_isolation=True,
            source=stats,
            source_hit=later,
            sha256_tree=identity(actual),
            entries=len(actual),
            links=sum(v[0] == "link" for v in actual.values()),
            executable=sum(v[:2] == ("file", True) for v in actual.values()),
            long_paths=sum(len(os.fsencode(p)) > 100 for p in actual),
            **target.meta,
        )
    finally:
        if mounted(lower):
            run("sudo", "-n", "/usr/bin/umount", lower)
        target.close()
        check(not mounted(lower), "leftover mount")


def verify_forks(pin):
    history = json.loads((ROOT / "commits.json").read_bytes())
    case = Layout("erofs", False, Path(pin), history[0], native_dir="image-v1")
    case.paths = case.paths[:2]
    rel = "compiler/rustc/src/main.rs"
    ok = False
    try:
        case.prepare()
        case.activate(True)
        case.populate()
        base = case.seed / rel
        a, b = case.paths
        expected = base.read_bytes()
        x, y = a / rel, b / rel
        check(x.read_bytes() == expected == y.read_bytes(), "anchor")
        x.write_bytes(expected + b"\n// workspace A\n")
        check(
            x.read_bytes() != expected and y.read_bytes() == base.read_bytes() == expected,
            "write crossed views",
        )
        y.unlink()
        check(not y.exists() and x.exists() and base.exists(), "whiteout crossed views")
        for p in (a, b):
            command(p, "restore", "--source=HEAD", "--", rel)
            command(p, "checkout", "--detach", history[1])
        case.verify(history[1])
        check(base.read_bytes() == expected, "lower changed")
        info = case.usage()
        check(info["upper"] > 0 and info["seed"] == 0 and info["store"] > 0, "accounting")
        print(
            "FORK_OK", case.meta["erofs"]["lower"], case.meta["mounts"][0][0], info, flush=True
        )
        ok = True
    finally:
        case.unmount()
        if len(case.gitdirs) == len(case.paths):
            case.retire()
    check(ok and not case.base.exists(), "probe failed")
    return dict(isolation=True, switched=history[1], unmounted=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pin", type=Path, default=Path("image-pin.json"))
    ap.add_argument("--dest", type=Path, required=True)
    args = ap.parse_args()
    check(
        os.getuid() != 0
        and not args.dest.exists()
        and ROOT.resolve(strict=True) == ROOT
        and ROOT.stat().st_uid == os.getuid()
        and ROOT.stat().st_mode & 0o077 == 0
        and run("sudo", "-n", "readlink", "/proc/1/ns/mnt") != os.readlink("/proc/self/ns/mnt"),
        "private, unprivileged VM namespace required",
    )
    ref = json.loads(
        Path(__file__).with_name("fixtures").joinpath("stage1-chain.json").read_bytes()
    )[0]
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="image-probe-") as tmp:
        report = probe(ROOT / "image-v1", Path(tmp), args.pin, ROOT.parent / "rust.git", ref)
    report["forks"] = verify_forks(args.pin)
    with args.dest.open("x") as f:
        json.dump(report, f, sort_keys=True)
    print("IMAGE_PROBE_OK", report["entries"], report["sha256_tree"], flush=True)


if __name__ == "__main__":
    main()
