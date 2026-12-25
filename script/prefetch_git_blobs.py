#!/usr/bin/env python3
"""Prefetch exact blob paths and ancestor attributes in a blobless Git clone.

Reads one repository-relative file path per line from stdin. Does not change
HEAD, the index, sparse patterns or checked-out files. For Git input only:
the MST/2 cache has a different authority and digest domain.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys


def prefetch(repo, revision, paths):
    def git(*args, data=None):
        return subprocess.run(
            ["git", "-C", repo, "--literal-pathspecs", *args],
            input=data, stdout=subprocess.PIPE, check=True,
        ).stdout

    if git("rev-parse", "--show-prefix").strip():
        raise ValueError("pass the root of a working tree")
    promisor = git("config", "--bool", "--get", "remote.origin.promisor").strip()
    clone_filter = git("config", "--get", "remote.origin.partialclonefilter").strip()
    if promisor != b"true" or clone_filter != b"blob:none":
        raise ValueError("expected origin to be a blob:none promisor remote")
    tree = git("rev-parse", "--verify", "--end-of-options", revision + "^{tree}").strip()
    selected = set()
    attrs = set()
    # Keep argv bounded even for deeply nested paths. Object IDs are read
    # verbatim from Git, including in repositories using SHA-256.
    remaining = 128 * 1024

    def add(name, group):
        nonlocal remaining
        if name not in selected and name not in attrs:
            remaining -= len(name) + 1
            if remaining < 0 or len(selected) + len(attrs) >= 4096:
                raise ValueError("oversized selection, split into smaller path batches")
        group.add(name)

    for path in paths:
        if (
            len(path) >= 128 * 1024
            or b"\0" in path
            or any(p in (b"", b".", b"..", b".git") for p in path.split(b"/"))
        ):
            raise ValueError("expected exact, nonempty repository-relative paths")
        add(path, selected)
        parent = path
        while parent:
            parent = parent.rpartition(b"/")[0]
            attribute = (parent + b"/" if parent else b"") + b".gitattributes"
            if attribute in attrs:
                break
            add(attribute, attrs)
    names = sorted(selected | attrs)
    if not selected:
        raise ValueError("empty selection")
    blobs = {}
    for record in git("ls-tree", "-z", "--full-tree", tree, "--", *names).split(b"\0"):
        if record:
            spec, name = record.split(b"\t", 1)
            _, kind, oid = spec.split()
            if kind == b"blob" and (name in selected or name in attrs):
                blobs[name] = oid
    absent = selected - blobs.keys()
    if absent:
        raise ValueError(f"not a blob in this tree: {min(absent)!r}")

    def missing():
        # cat-file can implicitly fetch a missing blob before a batch forms.
        lines = git("rev-list", "--objects", "--missing=print", "--no-object-names",
                    tree, "--", *names).splitlines()
        return {row[1:] for row in lines if row.startswith(b"?")} & set(blobs.values())

    wants = missing()
    if wants:
        git("-c", "fetch.unpackLimit=1", "-c", "fetch.negotiationAlgorithm=noop",
            "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
            "--filter=blob:none", "--stdin", "origin",
            data=b"".join(oid + b"\n" for oid in sorted(wants)))
        if missing():
            raise RuntimeError("requested blobs are still missing after fetch")
    return dict(tree=tree.decode("ascii"), paths=len(selected),
                extra_attributes=len(blobs.keys() - selected), requested_oids=len(wants))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--revision", default="HEAD")
    args = parser.parse_args()
    try:
        paths = (line.removesuffix(b"\n") for line in sys.stdin.buffer)
        print(json.dumps(prefetch(args.repo, args.revision, paths)))
    except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as error:
        sys.exit(str(error))
