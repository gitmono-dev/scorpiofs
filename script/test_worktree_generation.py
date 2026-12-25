"""Fast local invariants. No mounts, root, daemon or network needed."""

from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import random
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stage1_catalog import DRIVER, captures, invalidated
from stage_hot_view import blob_id
from worktree_delta import (
    FIRST_VIEW,
    File,
    Update,
    changes,
    git,
    install,
    sha,
    stage_history,
    text,
    update_index,
    view_id,
)
from worktree_generation import accumulate, fold, indices, plan, verify
from worktree_layers import Conflict, _decode


def commit(repo, label):
    git(repo, "add", "-A")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        label,
    )
    return text(repo, "rev-parse", "HEAD")


def setup(repo, algo="sha1"):
    subprocess.run(["git", "init", "-q", "--object-format=" + algo, repo], check=True)
    (repo / "lib.rs").write_bytes(b"old\none\ntwo\nthree\nfour\n")
    (repo / "gone.rs").write_bytes(b"old source\n")
    (repo / "run").write_bytes(b"#!/bin/sh\n")
    first = commit(repo, "old")
    (repo / "lib.rs").write_bytes(b"new\none\ntwo\nthree\nfour\n")
    (repo / "gone.rs").rename(repo / "moved.rs")
    (repo / "run").chmod(0o755)
    (repo / "extra.rs").write_bytes((repo / "lib.rs").read_bytes())
    second = commit(repo, "new")
    git(repo, "checkout", "--quiet", "--detach", first)
    return first, second


def receipt(repo, a, b, dest):
    dest.mkdir(mode=0o700)
    _, edits, _ = changes(repo, a, b)
    files = []
    objects = {}

    def entry(name, item, new):
        if not item:
            return None
        mode, oid = item
        data = git(repo, "cat-file", "blob", oid)
        digest = sha(data)
        kind = "regular" if mode == 0o644 else "executable"
        if new:
            path = dest / digest[7:]
            if digest not in objects:
                path.write_bytes(data)
                path.chmod(0o400)
                objects[digest] = len(data)
        return dict(content_digest=digest, rel_path=name, size=len(data), fs_kind=kind)

    for path, (x, y) in edits.items():
        files.append(dict(path=path, before=entry(path, x, False), after=entry(path, y, True)))
    data = dict(
        schema="scorpio-mst2-delta-v1",
        scope="/project",
        base=sha(b"a"),
        target=sha(b"b"),
        from_view=FIRST_VIEW,
        to_view=view_id(b),
        files=files,
        objects=len(objects),
        content_bytes=sum(objects.values()),
        added_dirs=[],
        removed_dirs=[],
        proof={},
        proof_us=1,
    )
    out = dest / "manifest.json"
    out.write_text(json.dumps(data))
    out.chmod(0o400)
    return data


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "src"
        self.dest = self.root / "receipt"
        self.a, self.b = setup(self.repo)
        self.data = receipt(self.repo, self.a, self.b, self.dest)

    def read(self):
        return Update.open(
            self.dest, self.repo, self.a, self.b, FIRST_VIEW, sha(b"a"), sha(b"b")
        )

    def test_detached_index_and_exact_private_reverse(self):
        update = self.read()
        self.assertEqual(len(update.files), 5)
        self.assertEqual(update.proof["objects"], 3)
        install(self.repo, update.files)
        verify(self.repo, update, {})
        (self.repo / "private").write_bytes(b"local")
        update_index(self.repo, update)
        self.assertEqual(text(self.repo, "write-tree"), update.tree)
        self.assertEqual(text(self.repo, "rev-parse", "HEAD"), self.b)
        self.assertEqual(text(self.repo, "diff", "--name-only"), "")
        update_index(self.repo, update, reverse=True)
        self.assertEqual(text(self.repo, "rev-parse", "HEAD"), self.a)
        self.assertEqual((self.repo / "private").read_bytes(), b"local")

    def test_missing_or_staged_entry_cannot_be_publish_authority(self):
        update = self.read()
        (self.repo / "staged").write_bytes(b"held")
        git(self.repo, "add", "staged")
        before = text(self.repo, "write-tree")
        with self.assertRaises(ValueError):
            update_index(self.repo, update)
        self.assertEqual(text(self.repo, "write-tree"), before)
        self.assertEqual(text(self.repo, "rev-parse", "HEAD"), self.a)
        p = self.dest / "manifest.json"
        p.chmod(0o600)
        p.write_text(json.dumps(dict(self.data, files=self.data["files"][:-1])))
        p.chmod(0o400)
        with self.assertRaises(ValueError):
            self.read()

    def test_cannot_install_from_a_changed_body_or_wrong_view(self):
        update = self.read()
        with self.assertRaises(ValueError):
            Update.open(
                self.dest, self.repo, self.a, self.b, FIRST_VIEW, sha(b"stale"), sha(b"b")
            )
        f = update.files["lib.rs"][1]
        f.source.chmod(0o600)
        f.source.write_bytes(b"tampered")
        f.source.chmod(0o400)
        with self.assertRaises(ValueError):
            f.read()
        with self.assertRaises(ValueError):
            self.read()

    def test_strace_pid_matching_cannot_turn_missing_or_failed_exec_into_a_hit(self):
        trace = self.root / "trace"
        lines = [
            '891 execve("/compiler", ["/compiler", "--crate-name", "A", "--out-dir", "a"], [] <unfinished ...>\n',
            '920 execve("/compiler", ["/compiler", "--crate-name", "B", "--out-dir", "b"], [] <unfinished ...>\n',
            "920 <... execve resumed>) = 0\n",
            "891 <... execve resumed>) = 0\n",
        ]
        trace.write_text("".join(lines))
        entries = captures(trace, "/compiler", {"A", "B"})
        self.assertEqual(entries["A"][0][-1], "a")
        for last in ["", "893 <... execve resumed>) = 0\n", "891 <... execve resumed>) = -1\n"]:
            trace.write_text("".join(lines[:-1] + [last]))
            with self.assertRaises(ValueError):
                captures(trace, "/compiler", {"A", "B"})

    def test_sha256_git_id_is_not_a_transport_digest(self):
        src = self.root / "repo256"
        a, b = setup(src, "sha256")
        receipt(src, a, b, self.root / "batch")
        update = Update.open(self.root / "batch", src, a, b, FIRST_VIEW, sha(b"a"), sha(b"b"))
        obj = update.files["lib.rs"][1]
        self.assertEqual(len(obj.oid), 64)
        self.assertNotEqual(obj.oid, obj.content[7:])
        stage_history(src, [a, b], self.root / "series")
        self.assertEqual(json.loads((self.root / "series").read_bytes())[0][0], view_id(b))
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            changes(src, b, a)

    def test_sixteen_private_nonoverlapping_edits_and_a_late_conflict(self):
        update = self.read()
        slots = []
        regs = []
        for i in range(16):
            upper = self.root / str(i)
            upper.mkdir()
            reg = f"gitdir: isolated/{i}\n".encode()
            (upper / ".git").write_bytes(reg)
            (upper / "lib.rs").write_bytes(
                (self.repo / "lib.rs").read_bytes() + str(i).encode()
            )
            (upper / "gone.rs").write_bytes(b"personal file")
            slots.append(upper)
            regs.append(reg)
        result = plan(self.repo, update, slots, regs)
        for i, (_, patchset, count) in enumerate(result):
            self.assertEqual(count, 2)
            self.assertEqual(
                _decode(patchset["lib.rs"])[1],
                b"new\none\ntwo\nthree\nfour\n" + str(i).encode(),
            )
            self.assertEqual(_decode(patchset["moved.rs"])[1], b"personal file")
        (slots[-1] / "lib.rs").write_bytes(b"conflicting\none\ntwo\nthree\nfour\n")
        with self.assertRaises(Conflict):
            plan(self.repo, update, slots, regs)
        self.assertTrue((slots[-1] / "lib.rs").read_bytes().startswith(b"conflicting"))
        (slots[-1] / ".git").write_bytes(regs[0])
        with self.assertRaises(ValueError):
            plan(self.repo, update, slots, regs)

    def test_partial_index_failure_is_reversed(self):
        update = self.read()
        state = {}

        def ref(path, delta, reverse=False):
            if path == 11:
                raise RuntimeError("one bad index")
            state[path] = delta.previous if reverse else delta.revision

        with patch("worktree_generation.update_index", ref):
            with self.assertRaises(RuntimeError), ExitStack() as stack:
                indices(range(16), update, stack)
        self.assertGreater(len(state), 0)
        self.assertEqual(set(state.values()), {self.a})


class Composition(unittest.TestCase):
    def obj(self, value):
        data = str(value).encode()
        return File(0o644, blob_id("sha1", data), sha(data), len(data))

    def test_fold_takes_account_of_sizes_and_boundary_mismatch(self):
        small = self.obj("small")
        large = replace(self.obj("old"), size=65 << 20)
        recent = {"hot": (None, small)}
        old = {"heavy": (None, large)}
        delta = {"hot": (small, self.obj("updated"))}
        count, folded = fold([recent, old], delta, depth=2)
        self.assertEqual(count, 1)
        self.assertEqual(folded, {"hot": (None, delta["hot"][1])})
        with self.assertRaises(ValueError):
            accumulate(recent, {"hot": (large, None)})
        self.assertEqual(fold([recent, old], {}, depth=2), (0, {}))

    def test_three_hundred_mixed_add_edit_delete_and_revert_steps(self):
        rng = random.Random(19)
        segments = []
        truth = {}
        for _ in range(300):
            name = str(rng.randrange(17))
            after = None if rng.random() < 0.28 else self.obj(rng.randrange(12))
            before = truth.pop(name, None)
            if after:
                truth[name] = after
            changeset = {name: (before, after)} if before != after else {}
            consumed, next_files = fold(segments, changeset)
            segments = ([next_files] if next_files else []) + segments[consumed:]
            self.assertLessEqual(len(segments), 6)
            replay = {}
            for segment in reversed(segments):
                replay = accumulate(replay, segment)
            self.assertEqual(replay, {k: (None, v) for k, v in truth.items()})

    def test_reverse_edges_are_generation_local_and_closed(self):
        jobs = {
            name: dict(packages=["compiler/" + name], deps=deps)
            for name, deps in (
                ("A", []),
                ("B", ["A"]),
                ("C", ["A"]),
                ("D", ["B", "C"]),
                ("E", []),
                (DRIVER, ["D"]),
            )
        }
        before = {"compiler/" + name: "v1" for name in jobs}
        after = dict(before)
        after["compiler/A"] = "v2"
        direct, affected = invalidated(jobs, ["compiler/A/src/lib.rs"], before, after)
        self.assertEqual(direct, {"A"})
        self.assertEqual(affected, {"A", "B", "C", "D"})
        self.assertEqual(invalidated(jobs, ["tests/ui.rs"], after, after), (set(), set()))
        with self.assertRaises(ValueError):
            invalidated(jobs, ["tests/ui.rs"], before, after)


if __name__ == "__main__":
    unittest.main()
