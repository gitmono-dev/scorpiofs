#!/usr/bin/env python3
"""Offline acceptance for update_worktrees.py using the real scorpio delta CLI.

Pass the private directory of the locked scorpio and snapshot_source binaries.
Run as an ordinary user with private user/mount namespaces. All repositories,
loopback services and workspaces live only for this test.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from stage1_native import Native, get
from worktree_delta import FIRST_VIEW, git, stage_history, text, view_id


def serve(root, binary, pin, seed, series):
    service = Native(binary, root, pin)
    try:
        service.start_source(seed, series=series)
        return service
    except BaseException:
        service.close()
        raise


def run(root, binary):
    anchor = root / "anchor"
    repo = root / "git"
    state = root / "state"
    state.mkdir(mode=0o700)
    inputs = root / "paths"
    series = root / "series.json"
    pin = root / "checked.json"
    pin.write_text(
        json.dumps(
            {
                k: hashlib.sha256((binary / k).read_bytes()).hexdigest()
                for k in ("scorpio", "snapshot_source")
            }
        )
    )
    subprocess.run(["git", "init", "-q", repo], check=True)

    def save(label):
        git(repo, "add", "-A")
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=offline@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            label,
        )
        return text(repo, "rev-parse", "HEAD")

    lib = repo / "lib.rs"
    lib.write_text("base\none\ntwo\nthree\nfour\n")
    (repo / "keep.rs").write_text("keep\n")
    (repo / "obsolete").write_text("gone\n")
    a = save("initial")
    shutil.copytree(repo, anchor, ignore=shutil.ignore_patterns(".git"))
    lib.write_text("upstream\none\ntwo\nthree\nfour\n")
    (repo / "extra.rs").write_bytes(lib.read_bytes())
    (repo / "obsolete").unlink()
    b = save("disjoint")
    lib.write_text("upstream\none\ntwo\nthree\nconflicting\n")
    c = save("conflict")
    stage_history(repo, [a, b, c], series)
    server = serve(root, binary, pin, anchor, series)
    env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in list(env):
        if key.startswith(("SCORPIO_", "MST2_", "GIT_")):
            env.pop(key)
    try:
        ids = get(server.url + "/stats")["views"]

        def call(rev, code="", expected=None, status=0, client=server, wrong=False):
            view = FIRST_VIEW if rev == a else view_id(rev)
            args = [
                sys.executable,
                "-B",
                Path(__file__).with_name("update_worktrees.py"),
                "--repo",
                repo,
                "--tree",
                text(repo, "rev-parse", rev + "^{tree}"),
                "--state",
                state,
                "--paths",
                inputs,
                "--workspaces",
                "16",
                "--scope",
                "/project",
                "--mst2-client",
                client.cli,
                "--mst2-config",
                client.conf,
                "--mst2-commit",
                rev,
                "--mst2-view",
                view,
                "--mst2-snapshot",
                ids[FIRST_VIEW] if wrong else ids[view],
            ]
            if rev == a:
                args.extend(["--source", anchor])
            if expected:
                args.extend(["--expected", expected])
            if code:
                args.extend(
                    [
                        "--",
                        sys.executable,
                        "-B",
                        "-c",
                        "import os;from pathlib import Path; i=os.environ['SCORPIO_VIEW_INDEX'];"
                        + code,
                    ]
                )
            result = subprocess.run(args, env=env, timeout=180, capture_output=True, text=True)
            assert result.returncode == status, result.stderr[-1850:]
            if status in (0, 3):
                return json.loads(result.stdout)
            return result.stderr

        inputs.write_text("lib.rs\nkeep.rs\nobsolete\n")
        first = call(a, 'Path("lib.rs").write_text("base\\none\\ntwo\\nthree\\n"+i+"\\n")')
        assert first["private_paths"] == 16
        old = state / first["generation"] / "lower"
        marker = state / "current"
        starting = marker.read_bytes()
        inputs.write_text("lib.rs\nkeep.rs\nextra.rs\n")
        # A new endpoint is a different cache partition even with matching
        # fixture contents. Do not accept the old upper or update the pointer.
        other = root / "other"
        other.mkdir(mode=0o700)
        foreign = serve(other, binary, pin, anchor, series)
        try:
            assert "authority changed" in call(
                b, expected=first["generation"], status=1, client=foreign
            )
        finally:
            foreign.close()
        assert marker.read_bytes() == starting
        assert "unexpected authorized endpoints" in call(
            b, expected=first["generation"], status=1, wrong=True
        )
        assert marker.read_bytes() == starting
        # No new checkout is provided. Remove the exported original to prove
        # that there is no fallback read of the old source or the Git worktree.
        shutil.rmtree(anchor)
        lib.write_bytes(b"unused checkout, not committed")
        newer = call(
            b,
            'assert Path("lib.rs").read_text()=="upstream\\none\\ntwo\\nthree\\n"+i+"\\n";'
            'assert not Path("obsolete").exists() and Path("extra.rs").read_text().endswith("four\\n")',
            first["generation"],
        )
        assert newer["merged"] == 16 and newer["transition"]["proof"]["objects"] == 1
        new = state / newer["generation"] / "lower"
        assert (old / "keep.rs").samefile(new / "keep.rs")
        assert (old / "lib.rs").read_text().startswith("base\n")
        assert (new / "lib.rs").read_text().startswith("upstream\n")
        stable = marker.read_bytes()
        result = call(c, expected=newer["generation"], status=3)
        assert len(result["conflicts"]) == 16 and marker.read_bytes() == stable
        assert all(paths == ["lib.rs"] for paths in result["conflicts"].values())
        assert not list(state.glob(".pending-*")) and not list(state.glob(".work-*"))
        print(
            "MST2_UPDATE_OK",
            newer["merged"],
            "clean merges,",
            len(result["conflicts"]),
            "conflicts, one payload, two rejected pins",
        )
    finally:
        server.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bin", type=Path)
    options = parser.parse_args()
    if not __debug__ or not os.getuid():
        raise SystemExit("ordinary user and enabled assertions required")
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp).resolve(), options.bin.resolve(strict=True))
