"""Advance the sealed rustc fixture from one proved source transition.

Both arms use the same local MST/2 transport, raw Git oracle, private edits,
split indices, checks and Buck2 inputs. LayerFS runs its native host workflow.
The public producer remains a separate, always-clean source checkout.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import time

from stage1_checkout import check
from stage1_native import Native, get
from stage_hot_view import checked_file
from worktree_delta import FIRST_VIEW, Update, text, view_id
from worktree_generation import (
    SharedLower,
    detach,
    indices,
    lock,
    mkdir,
    parallel,
    record,
    verify,
)
from worktree_layers import _encode

LEAF = "compiler/rustc/src/main.rs"
PROJECT = "bench/rustc"


def read(path):
    return json.loads(path.read_bytes())


def initialize(base, kind, ref, reader):
    views = get(reader.url + "/stats")["views"]
    check(len(views) == 21 and kind in ("erofs", "layerfs"), "missing source series")
    mkdir(base / "versions")
    state = dict(kind=kind, revision=ref, snapshot=views[FIRST_VIEW], view=FIRST_VIEW, i=0)
    record(base / "active.json", state)
    record(base / "transport.json", dict(url=reader.url, binary=str(reader.cli.parent)))
    return state


def detach_all(base):
    """Detach only known, disposable mounts, including an interrupted stage."""
    from worktree_generation import mounted

    versions = base / "versions"
    detach(base / "wt")
    if not versions.exists():
        return
    for g in sorted(versions.glob("g[0-9][0-9]"), reverse=True):
        for name in ("prepared", "previous"):
            group = g / name
            if mounted(group):
                for i in range(16):
                    detach(group / str(i))
                detach(group)
        detach(g / "delta/view")
        detach(g / "delta/upper")


def leaf_hash(worktree):
    info, data = checked_file(worktree, LEAF, 1 << 20)
    check(stat.S_IMODE(info.st_mode) == 0o644, "unexpected leaf mode")
    return hashlib.sha256(data).hexdigest()


def verify_private(base, root, revision, *, full=True):
    state = read(base / "active.json")
    expected = read(base / "edits.json")
    check(
        expected["revision"] == revision == state["revision"]
        and expected["i"] == state["i"]
        and leaf_hash(root) == expected["hashes"][int(root.name)],
        "private inputs diverged",
    )
    if full:
        check(
            text(root, "diff", "--name-only", "HEAD").splitlines() == [LEAF]
            and not text(root, "ls-files", "--others"),
            "unexpected final tree",
        )


def acknowledge(base, i, revision, hashes):
    current = read(base / "active.json")
    check(
        (current["i"], current["revision"]) == (i, revision) and len(set(hashes)) == 16,
        "invalid private cohort",
    )
    record(base / "edits.json", dict(i=i, revision=revision, hashes=hashes))


def layer_cli(base, *args, data=None):
    binary = base.parents[1] / "layer-dist/bin/layerfs"
    env = dict(
        PATH=f"{binary.parent}:/usr/bin:/bin",
        LANG="C.UTF-8",
        LAYERFS_ROOT=str(base / "home"),
        LAYERFS_CALLER="user_benchmark",
        HOME=str(base / "user"),
        XDG_CACHE_HOME=str(base / "cache"),
    )
    return subprocess.check_output(
        [binary, *args], cwd=base, text=True, input=data, env=env, timeout=1200
    )


def advance_layer(base, paths, delta, expected, publish):
    """Use native merges. The host mount sees a new branch tip on commit.

    LayerFS has its own transaction per branch. Stop the *whole* cohort on
    any failure: no compiler can observe or publish a partial transition.
    """
    now = time.monotonic
    start = now()
    # A seventeenth mount would exceed the stock daemon limit. The native
    # batch API accepts the entire UTF-8 fixture (including modes and deletes).
    # The old public tip is an optimistic lock, never use --force.
    head = read(base / "layer.json")
    check(head["revision"] == delta.previous, "stale public branch")
    commit = head["commit"]
    if delta.files:
        changes = []
        for name, (_, obj) in sorted(delta.files.items()):
            if obj is None:
                changes.append(dict(op="rm", path="/" + name))
            else:
                changes.append(
                    dict(
                        op="write",
                        path="/" + name,
                        content=obj.read().decode("utf-8"),
                        mode=f"{obj.mode:04o}",
                    )
                )
        result = json.loads(
            layer_cli(
                base,
                "file",
                "apply",
                PROJECT,
                "public",
                "--expected",
                commit,
                "-m",
                delta.revision,
                "--json",
                data=json.dumps(changes, ensure_ascii=False),
            )
        )
        check(result["commit"] != commit, "no public LayerFS update")
        commit = result["commit"]
    record(base / "layer.json", dict(revision=delta.revision, commit=commit))
    sealed = now()

    def merge(p):
        branch = "wt" + p.name
        if delta.files:
            layer_cli(base, "branch", "merge", PROJECT, branch, "public")
            layer_cli(base, "workspace", "commit", "host:" + branch, "-m", delta.revision)
        verify(p, delta, expected[int(p.name)])

    # This host daemon closes excess concurrent commit connections without
    # an outcome. Bound administrative RPCs only; Buck2 still gets all 16.
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(merge, paths))
    visible = now()
    with ExitStack() as rollback:
        indices(paths, delta, rollback)
        publish()
        rollback.pop_all()
    return dict(
        seal=sealed - start,
        switch=visible - sealed,
        index=now() - visible,
        written=len(delta.files),
        rebased=len(paths),
        merged=0,
    )


class Generations:
    def __init__(self, src, paths, kind):
        self.src = src
        self.paths = paths
        self.base = base = paths[0].parents[1]
        check(
            kind in ("erofs", "layerfs")
            and base == Path.cwd() / "lab/layout"
            and paths == [base / "wt" / str(j) for j in range(16)],
            "outside a managed replay",
        )
        info = read(base / "transport.json")
        self.state = read(base / "active.json")
        binary = Path(info["binary"])
        check(
            binary.parent == Path.cwd()
            and binary.resolve(strict=True) == binary
            and re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", info["url"])
            and self.state["i"] == 0
            and self.state["kind"] == kind,
            "stale session",
        )
        self.reader = Native(binary, base, binary / "pin.json")
        self.reader.url = info["url"]
        self.lower = SharedLower(base, paths) if kind == "erofs" else None
        self.observed = set()

    def request(self, folder, revision):
        r = self.reader
        current = self.state
        new_view = view_id(revision)
        before = get(r.url + "/stats")
        dest = folder / "receipt"
        result = json.loads(
            subprocess.check_output(
                [
                    r.cli,
                    "--config-path",
                    r.conf,
                    "--log-level",
                    "error",
                    "delta",
                    "/project",
                    "--from-view",
                    current["view"],
                    "--base-snapshot",
                    current["snapshot"],
                    "--view-id",
                    new_view,
                    "--output",
                    dest,
                ],
                cwd=r.home,
                env=r.env,
                timeout=300,
            )
        )
        after = get(r.url + "/stats")
        check(
            result == read(dest / "manifest.json") and before["views"] == after["views"],
            "source or receipt changed",
        )
        update = Update.open(
            dest,
            self.src,
            current["revision"],
            revision,
            current["view"],
            current["snapshot"],
            before["views"][new_view],
        )
        counters = {
            k: after[k] - before[k]
            for k in ("meta", "object_items", "chunk", "content_bytes", "raw")
        }
        check(
            counters["content_bytes"] == update.proof["content_bytes"]
            and counters["object_items"] + counters["chunk"] == update.proof["objects"]
            and counters["raw"] == 0,
            "unexpected public data fetch",
        )
        return update, counters

    def advance(self, i, a, b, expected, *, fault=None):
        start = time.monotonic()
        base = self.base
        current = self.state
        with lock(base):
            check(
                current == read(base / "active.json")
                and current["revision"] == a
                and i == current["i"] + 1
                and 1 <= i <= 20,
                "different checkout epoch",
            )
            edits = read(base / "edits.json")
            hashes = [hashlib.sha256(data).hexdigest() for data in expected]
            check(
                len(hashes) == len(set(hashes)) == len(self.paths)
                and edits == dict(i=i - 1, revision=a, hashes=hashes)
                and parallel(leaf_hash, self.paths) == hashes,
                "missing or foreign private edit",
            )
            private = [{LEAF: _encode((0o644, data))} for data in expected]
            folder = mkdir(base / "versions" / f"g{i:02d}")
            checked = time.monotonic()
            update, counters = self.request(folder, b)
            check(
                LEAF not in update.files, "this fixture requires a stable private entry point"
            )
            requested = time.monotonic()
            state = dict(
                kind=current["kind"], i=i, revision=b, view=view_id(b), snapshot=update.target
            )

            def publish():
                if fault is not None:
                    fault()
                record(base / "active.json", state)

            if self.lower:
                steps = self.lower.advance(self.src, folder, update, private, publish)
            else:
                steps = advance_layer(base, self.paths, update, private, publish)
            self.state = state
            self.observed.update(update.paths)
            proof = dict(
                steps,
                elapsed=time.monotonic() - start,
                prepare=checked - start,
                request=requested - checked,
                mst=update.proof,
                fetched=counters,
                previous=a,
                revision=b,
                tree=update.tree,
                base=update.base,
                target=update.target,
                changed=update.paths,
                links=len(update.gitlinks),
                distinct=len(self.observed),
                prior=hashes,
            )
            record(folder / "transition.json", proof)
            return update, proof
