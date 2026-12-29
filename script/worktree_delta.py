"""A proved public file delta and its independent Git oracle.

Use only a disposable, detached checkout of the locked stage1 history. Git
names blobs and commits, MST/2 names authorized roots and file contents.
No digest is ever interpreted in the other domain.
"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from stage1_checkout import check
from stage_hot_view import _parts, blob_id, checked_file

MODES = {"100644": 0o644, "100755": 0o755}
KINDS = {"regular": 0o644, "executable": 0o755}
FIRST_VIEW = "sha256:" + "22" * 32  # local fixture's root namespace only
MAX_FILE = 64 << 20
HEX = re.compile(r"sha256:[0-9a-f]{64}")


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def view_id(rev):
    return sha(b"stage1-offline-view-v1\0" + rev.encode("ascii"))


def safe(name):
    parts = _parts(name)
    check(not any(p.startswith(".wh.") or "\0" in p for p in parts), "unsafe path")
    return parts


def git(repo, *args, data=None):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-c", "core.preloadindex=false", *args],
        cwd=repo,
        input=data,
        stderr=subprocess.PIPE,
    )


def text(repo, *args):
    return git(repo, *args).decode().strip()


def changes(repo, previous, revision):
    algo = text(repo, "rev-parse", "--show-object-format")
    check(algo in ("sha1", "sha256"), "invalid Git object format")
    width = hashlib.new(algo).digest_size * 2
    check(
        all(re.fullmatch("[a-f0-9]{%d}" % width, r) for r in (previous, revision)), "not OIDs"
    )
    check(text(repo, "rev-parse", revision + "^1") == previous, "not consecutive commits")
    raw = git(
        repo,
        "diff-tree",
        "-r",
        "--no-commit-id",
        "--no-renames",
        "--no-abbrev",
        "--raw",
        "-z",
        previous,
        revision,
    )
    fields = raw.split(b"\0")
    check(fields.pop() == b"" and len(fields) % 2 == 0, "malformed Git delta")
    result, gitlinks = {}, {}
    for header, path in zip(fields[::2], fields[1::2], strict=True):
        m, n, a, b, change = header.decode().split()
        name = path.decode()
        safe(name)
        check(
            m.startswith(":") and change in ("A", "D", "M") and name not in result,
            "unsupported Git edit",
        )
        if m == ":160000" and n == "160000" and change == "M":
            # A pinned toolchain does not hydrate or compile submodules. The
            # outer Git tree still has to advance and verify its gitlink.
            gitlinks[name] = (a, b)
            continue

        def entry(mode, digest):
            if mode == "000000":
                check(digest == "0" * width, "invalid absence")
                return None
            check(
                mode in MODES and len(digest) == width,
                "only ordinary Git file changes supported",
            )
            return MODES[mode], digest

        result[name] = entry(m[1:], a), entry(n, b)
    return algo, result, gitlinks


def stage_history(repo, history, dest):
    """Offline fixture input only. No future changes enter a compiler request."""
    data = []
    for a, b in zip(history, history[1:]):
        algo, links, _ = changes(repo, a, b)
        edits = []
        for key, (_, after) in links.items():
            if after is None:
                edits.append(("/" + key, "000000", ""))
                continue
            mode, oid = after
            body = git(repo, "cat-file", "blob", oid)
            check(len(body) <= 1 << 20 and blob_id(algo, body) == oid, "invalid fixture object")
            edits.append(("/" + key, f"100{mode:o}", body.hex()))
        data.append((view_id(b), edits))
    with dest.open("x") as f:
        json.dump(data, f)


@dataclass(frozen=True)
class File:
    mode: int
    oid: str
    content: str
    size: int
    source: Path | None = None

    def read(self):
        check(self.source is not None, "missing payload")
        info, body = checked_file(self.source.parent, self.source.name, MAX_FILE)
        check(
            info.st_nlink == 1
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o277
            and len(body) == self.size
            and sha(body) == self.content,
            "unsealed public object",
        )
        return body


@dataclass(frozen=True)
class Update:
    previous: str
    revision: str
    tree: str
    base: str
    target: str
    files: dict
    gitlinks: dict
    proof: dict

    @property
    def paths(self):
        return sorted(self.files.keys() | self.gitlinks.keys())

    @classmethod
    def open(
        cls, folder, repo, a, b, old_view, base, target, *, scope="/project", new_view=None
    ):
        algo, expected, gitlinks = changes(repo, a, b)
        check(folder.resolve(strict=True) == folder, "unexpected receipt path")
        st, raw = checked_file(folder, "manifest.json", 16 << 20)
        check(
            st.st_nlink == 1 and st.st_uid == os.getuid() and not st.st_mode & 0o277,
            "mutable manifest",
        )
        receipt = json.loads(raw)
        check(
            receipt["schema"] == "scorpio-mst2-delta-v1"
            and receipt["scope"] == scope
            and HEX.fullmatch(base)
            and HEX.fullmatch(target)
            and (receipt["base"], receipt["target"]) == (base, target)
            and (receipt["from_view"], receipt["to_view"])
            == (old_view, new_view if new_view is not None else view_id(b)),
            "wrong snapshot transition",
        )
        objects, verified = {}, {}
        for item in receipt["files"]:
            name = item["path"]
            check(name in expected and name not in verified, "uncommitted or repeated file")

            def row(value, link, new):
                if value is None or link is None:
                    check(value is None and link is None, "unproved insertion or removal")
                    return None
                digest = value["content_digest"]
                check(
                    value["rel_path"] == name
                    and KINDS.get(value["fs_kind"]) == link[0]
                    and HEX.fullmatch(digest)
                    and type(value["size"]) is int
                    and 0 <= value["size"] <= MAX_FILE,
                    "wrong type, digest or path",
                )
                f = File(*link, digest, value["size"], folder / digest[7:] if new else None)
                if new:
                    check(blob_id(algo, f.read()) == f.oid, "MST/2 differs from Git")
                    objects[digest] = f.size
                return f

            left, right = expected[name]
            verified[name] = row(item["before"], left, False), row(item["after"], right, True)
        check(
            verified.keys() == expected.keys()
            and len(objects) == receipt["objects"]
            and sum(objects.values()) == receipt["content_bytes"],
            "incomplete delta",
        )
        # Git has no standalone empty directories. Decline source transitions
        # outside this adapter's contract, including empty-only directory edits.
        for key, side in [("added_dirs", 1), ("removed_dirs", 0)]:
            for name in receipt[key]:
                safe(name)
                check(
                    any(
                        p.startswith(name + "/") and pair[side] is not None
                        for p, pair in verified.items()
                    ),
                    "directory outside Git projection",
                )
        proof = {
            **receipt["proof"],
            **{k: receipt[k] for k in ("objects", "content_bytes", "proof_us")},
        }
        return cls(
            a,
            b,
            text(repo, "rev-parse", b + "^{tree}"),
            base,
            target,
            verified,
            gitlinks,
            proof,
        )


def observed(root, name, file):
    if file is None:
        check(not os.path.lexists(root / name), "deleted path is still visible")
        return
    info, body = checked_file(root, name, MAX_FILE)
    algo = "sha1" if len(file.oid) == 40 else "sha256"
    check(
        sha(body) == file.content
        and len(body) == file.size
        and blob_id(algo, body) == file.oid
        and stat.S_IMODE(info.st_mode) == file.mode,
        f"public input drift: {name}",
    )


def install(root, files):
    """Apply once through a fresh overlay or the single public host mount."""
    for name, (before, after) in sorted(files.items()):
        parent = root
        parts = safe(name)
        for part in parts[:-1]:
            parent /= part
            parent.mkdir(exist_ok=True, mode=0o755)
            check(stat.S_ISDIR(parent.lstat().st_mode), "unexpected ancestor")
        observed(root, name, before)
        path = root / name
        if after is None:
            path.unlink()
        else:
            data = after.read()
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600),
                "wb",
            ) as f:
                f.write(data)
                os.fchmod(f.fileno(), after.mode)
        observed(root, name, after)


def update_index(root, delta, *, reverse=False):
    """Advance only tracked entries. Never let checkout overwrite a private edit."""
    a, b = (delta.revision, delta.previous) if reverse else (delta.previous, delta.revision)
    check(
        text(root, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        and text(root, "rev-parse", "HEAD") == a
        and text(root, "write-tree") == text(root, "rev-parse", a + "^{tree}"),
        "foreign, moved or staged worktree",
    )
    data = bytearray()
    for name, pair in delta.files.items():
        entry = pair[0 if reverse else 1]
        spec = f"100{entry.mode:o} {entry.oid}" if entry else f"0 {'0' * len(a)}"
        data += f"{spec}\t{name}\0".encode()
    for name, pair in delta.gitlinks.items():
        data += f"160000 {pair[0 if reverse else 1]}\t{name}\0".encode()
    git(root, "update-index", "-z", "--index-info", data=data)
    try:
        check(
            text(root, "write-tree") == text(root, "rev-parse", b + "^{tree}"),
            "wrong index tree",
        )
        git(root, "update-ref", "--no-deref", "HEAD", b, a)
    except BaseException:
        git(root, "read-tree", a)
        raise


def resolve_project(args, work, old):
    """Authorize both pins in the live service, then check against local Git.

    Never accept an offline manifest as proof of permissions. On the first
    call the installed source is checked against the selected Git inputs and
    a same-view resolve binds the operator's anchor. All later revisions must
    be first-parent successors, have the same authority, and match the exact
    requested projection. Additional unchanged inputs require a new anchor.
    """
    fields = (
        args.mst2_client,
        args.mst2_config,
        args.mst2_commit,
        args.mst2_view,
        args.mst2_snapshot,
    )
    previous = old.get("mst2") if old else None
    if not any(v is not None for v in fields):
        check(previous is None and args.source is not None, "cannot drop an MST/2 binding")
        return None, None
    check(
        all(fields)
        and args.scope.startswith("/")
        and HEX.fullmatch(args.mst2_view)
        and HEX.fullmatch(args.mst2_snapshot),
        "incomplete MST/2 pins",
    )
    check(
        (old is None and args.source is not None)
        or (old is not None and previous and args.expected and args.source is None),
        "use --source only for a new base; pin --expected for each update",
    )
    client = args.mst2_client.resolve(strict=True)
    info = client.stat()
    check(
        stat.S_ISREG(info.st_mode)
        and info.st_uid in (0, os.getuid())
        and info.st_mode & 0o111
        and not info.st_mode & 0o6022,
        "untrusted MST/2 client",
    )
    config = args.mst2_config.resolve(strict=True)
    check(config.is_file(), "missing MST/2 configuration")
    target = dict(commit=args.mst2_commit, view=args.mst2_view, snapshot=args.mst2_snapshot)
    rev = target["commit"]
    check(
        re.fullmatch("(?:[a-f0-9]{40}|[a-f0-9]{64})", rev)
        and text(args.repo, "rev-parse", rev + "^{commit}") == rev
        and text(args.repo, "rev-parse", rev + "^{tree}") == args.tree,
        "incorrect target commit",
    )
    origin = previous or target
    if previous:
        check(
            text(args.repo, "rev-parse", previous["commit"] + "^{tree}") == old["tree"],
            "incorrect anchor tree",
        )
    dest = work / "receipt"
    report = json.loads(
        subprocess.check_output(
            [
                client,
                "--config-path",
                config,
                "--log-level",
                "error",
                "delta",
                args.scope,
                "--from-view",
                origin["view"],
                "--base-snapshot",
                origin["snapshot"],
                "--view-id",
                target["view"],
                "--output",
                dest,
            ],
            timeout=600,
        )
    )
    check(
        report == json.loads((dest / "manifest.json").read_bytes())
        and report["schema"] == "scorpio-mst2-delta-v1"
        and report["scope"] == args.scope
        and report["base"] == origin["snapshot"]
        and report["target"] == target["snapshot"]
        and report["from_view"] == origin["view"]
        and report["to_view"] == target["view"]
        and re.fullmatch("[a-f0-9]{64}", report["domain"]),
        "unexpected authorized endpoints",
    )
    target["domain"] = report["domain"]
    if not previous:
        check(
            not any(
                report[k]
                for k in ("files", "added_dirs", "removed_dirs", "objects", "content_bytes")
            ),
            "an anchor cannot have a delta",
        )
        return target, None
    check(target["domain"] == previous["domain"], "authority changed; create a new anchor")
    update = Update.open(
        dest,
        args.repo,
        previous["commit"],
        rev,
        previous["view"],
        previous["snapshot"],
        target["snapshot"],
        scope=args.scope,
        new_view=target["view"],
    )
    return target, update
