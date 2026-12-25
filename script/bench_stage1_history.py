"""Offline rustc history projection for the stage1 session benchmark.

Input contains the latest file events at the pinned upstream anchor, plus
complete original Git blobs. No network, checkout or timestamps at runtime.
"""
import hashlib
import json
from pathlib import Path
import re

MAIN = "compiler/rustc/src/main.rs"
DRIVER = "compiler/rustc_driver/src/lib.rs"


def oid(text):
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def history(path):
    raw = json.loads(Path(path).read_bytes())
    blobs = raw["blobs"]
    if not all(oid(text) == name for name, text in blobs.items()):
        raise ValueError("Git blob mismatch")
    events = raw["events"]
    if (len(events) != 20 or len({e["id"] for e in events}) != len(events)
            or events != sorted(events, key=lambda e: (e["ts"], e["id"]))):
        raise ValueError("expected 20 ordered, distinct upstream commits")
    state = {"driver": raw["startDriver"], "main": raw.get("startMain")}
    rows = []
    for event in events:
        key = event["k"]
        if (key not in ("main", "driver") or event["path"] != (MAIN if key == "main" else DRIVER)
                or not re.fullmatch("[0-9a-f]{40}", event["id"])):
            raise ValueError("unexpected path or commit")
        state[key] = event["blob"]
        if not all(state.get(k) in blobs for k in ("driver", "main")):
            raise ValueError("missing snapshot")
        rows.append(dict(state, commit=event["id"], path=event["path"]))
    return blobs, rows


def edit(blobs, row, index):
    # Match the host compiler ABI and removed pre-2024 SIGPIPE attributes.
    main = blobs[row["main"]].replace("#![feature(unix_sigpipe)]", "")
    main = main.replace('#[unix_sigpipe = "sig_dfl"]', "")
    if "#![feature(rustc_private)]" not in main:
        main = "#![feature(rustc_private)]\n" + main
    main = main.replace("fn main() {", "fn main() -> std::process::ExitCode {")
    entry = "    rustc_driver::main()"
    if main.count(entry) != 1:
        raise ValueError("unknown rustc main")
    prefix = f'fork-{index:02}-' + row["main"]
    msg = ('    if std::env::var_os("SCORPIO_RUSTC_TRIAL").is_some() { '
           'eprintln!("' + prefix + '-{}", rustc_driver::scorpio_revision()); }\n')
    driver = blobs[row["driver"]]
    driver += ('\n#[inline(never)] pub fn scorpio_revision() -> &\'static str { "'
               + row["driver"] + '" }\n')
    return dict(common={DRIVER: driver}, leaf=main.replace(entry, msg + entry),
                check=dict(args=["--version"], env=dict(SCORPIO_RUSTC_TRIAL="1"),
                           stdout_prefix="rustc 1.98.1",
                           stderr=prefix + "-" + row["driver"] + "\n"))


def make_batch(blobs, rows, index, phase, cadence):
    if index not in range(16) or phase not in range(4) or cadence not in (1, 5):
        raise ValueError("expected 16 forks, 4 phases and cadence 1 or 5")
    edits = []
    for i, row in enumerate(rows[5 * phase:5 * phase + 5], 1):
        entry = edit(blobs, row, index)
        edits.append(entry)
        if i % cadence == 0:
            edits.append(entry)
    return edits


def capture(repo, anchor):
    """Select the most recent 20 file events in a full local Rust repository."""
    from datetime import datetime, timezone
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])

    anchor = git("rev-parse", "--verify", "--end-of-options", anchor + "^{commit}").decode().strip()
    if (not re.fullmatch("[a-f0-9]{40}", anchor)
            or git("rev-parse", "--is-shallow-repository").strip() != b"false"):
        raise ValueError("expected complete SHA-1 history")
    candidates = []
    for key, path in (("main", MAIN), ("driver", DRIVER)):
        lines = git("log", "-40", "--format=%H %ct %P", anchor, "--", path)
        for line in lines.decode().splitlines():
            commit, stamp, *parents = line.split()
            when = datetime.fromtimestamp(int(stamp), timezone.utc)
            candidates.append(dict(id=commit, ts=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                   parent=parents[0] if parents else None, k=key, path=path))
    events = sorted(candidates, key=lambda e: (e["ts"], e["id"]))[-20:]
    if len({e["id"] for e in events}) != 20:
        raise ValueError("need 20 distinct commits without editing both paths in one commit")
    blobs = {}

    def snapshot(commit, path):
        name = git("rev-parse", "--verify", commit + ":" + path).decode().strip()
        if name not in blobs:
            text = git("cat-file", "blob", name).decode()
            if oid(text) != name:
                raise ValueError("blob identity mismatch")
            blobs[name] = text
        return name

    for event in events:
        event["blob"] = snapshot(event["id"], event["path"])
    first = events[0]["id"]
    return dict(anchor=anchor, startDriver=snapshot(first, DRIVER),
                startMain=snapshot(first, MAIN), events=events, blobs=blobs)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path, nargs="?")
    parser.add_argument("--capture", type=Path, metavar="RUST_REPO")
    parser.add_argument("--anchor", default="HEAD")
    parser.add_argument("--template", type=Path, help="trusted, local version 1 session plan")
    parser.add_argument("--phase", type=int, choices=range(4), default=0)
    parser.add_argument("--workspace", type=int, choices=range(16), default=0)
    parser.add_argument("--cadence", type=int, choices=[1, 5], default=5)
    parser.add_argument("--local-replay", action="store_true")
    args = parser.parse_args()
    if args.capture:
        if args.template or args.snapshots:
            parser.error("--capture only emits the offline snapshot bundle")
        print(json.dumps(capture(args.capture, args.anchor), separators=(",", ":")))
        return
    if not args.snapshots:
        parser.error("supply a snapshot bundle or --capture")
    blobs, rows = history(args.snapshots)
    if args.template is None:
        print(json.dumps(rows, indent=2))
        return
    plan = json.loads(args.template.read_bytes())
    recipe = plan["recipe"]
    if (plan["version"] != 1 or recipe["leaf"] != MAIN
            or not recipe.get("stage1_driver") or not recipe.get("producer_state")):
        raise ValueError("expected the fixed stage1 driver session")
    recipe["common_files"] = [DRIVER]
    plan["local_replay"] = args.local_replay
    plan["edits"] = make_batch(blobs, rows, args.workspace, args.phase, args.cadence)
    print(json.dumps(plan))


if __name__ == "__main__":
    main()
