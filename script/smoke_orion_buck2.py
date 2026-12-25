#!/usr/bin/env python3
"""Loopback smoke using Orion2's fixture, a fixed ScorpioFS view and Orion Buck2 Agent."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler, Request

HTTP = build_opener(ProxyHandler({}))


def request(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = Request(url, body, {"Content-Type": "application/json"})
    try:
        with HTTP.open(req, timeout=90) as response:
            data = response.read()
    except HTTPError as e:
        raise RuntimeError((e.code, e.read()[:1024])) from e
    if url.endswith("/exec"):
        return [json.loads(line) for line in data.splitlines() if line.strip()]
    return json.loads(data) if data else None


@contextmanager
def service(root, name, argv):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        addr = "127.0.0.1:" + str(sock.getsockname()[1])
    url = "http://" + addr
    env = dict(HOME=str(root), PATH="/usr/bin:/bin", LANG="C.UTF-8",
               USER=os.environ["USER"], NO_PROXY="127.0.0.1,localhost")
    log = root / (name + ".log")
    with log.open("wb") as stream:
        proc = subprocess.Popen([*argv, addr], env=env, cwd=root,
                                stdout=stream, stderr=stream)
        try:
            for _ in range(200):
                if proc.poll() is not None:
                    raise RuntimeError(log.read_text(errors="replace")[-1500:])
                try:
                    with HTTP.open(url + "/health", timeout=1) as response:
                        if response.status == 200:
                            break
                except URLError:
                    time.sleep(.05)
            else:
                raise TimeoutError(name)
            yield url
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=60)


def smoke(root, args):
    repo = root / "repo"
    src = repo / "project"
    src.mkdir(parents=True)
    (src / ".buckconfig").write_text("[cells]\n  root = .\n")
    (src / ".buckroot").touch()
    (src / "BUCK").write_text('load("//:rules.bzl", "copy")\n'
        'copy(name="one", src="input.txt", expected="private-edit-1")\n'
        'copy(name="two", src="input.txt", expected="private-edit-2")\n')
    (src / "rules.bzl").write_text(
        'def _copy(ctx):\n'
        '    out = ctx.actions.declare_output("verified.txt")\n'
        '    ctx.actions.run(["/bin/sh", "-ec", '
        '"cp \\\"$1\\\" \\\"$2\\\" && test \\\"$(cat \\\"$2\\\")\\\" = \\\"$3\\\"", "check", '
        'ctx.attrs.src, out.as_output(), ctx.attrs.expected], '
        'category="copy_source", local_only=True)\n'
        '    return [DefaultInfo(default_output=out)]\n'
        'copy = rule(impl=_copy, attrs={"src": attrs.source(), "expected": attrs.string()})\n')
    (src / "input.txt").write_text("immutable-source\n")

    def git(*cmd):
        return subprocess.check_output(["git", "-C", repo, *cmd], text=True).strip()

    git("init", "-q")
    git("add", "project")
    commit = git("-c", "user.name=Local", "-c", "user.email=test@example.invalid",
                 "commit-tree", git("write-tree"), "-m", "fixture")
    view = "sha256:" + hashlib.sha256(b"mega.mst2.namespaceview\0" + commit.encode()).hexdigest()
    fixture = [args.fixture, "--root", src, "--commit-sha", commit, "--scope", "/project", "--listen"]
    state = root / "agent-state"
    state.mkdir(mode=0o700)
    agent = [args.worker, "buck2-agent", "--state-root", state, "--buck2-bin", args.buck2, "--listen"]
    with service(root, "fixture", fixture) as upstream, service(root, "agent", agent) as server:
        config = dict(base_url=upstream, mst2_base_url=upstream, mst2_scope="/project",
                      mst2_lower_enabled=True)
        for name in ("workspace", "store_path", "config_file", "antares_upper_root",
                     "antares_cl_root", "antares_mount_root", "antares_state_file"):
            config[name] = str(root / name)
        conf = root / "scorpio.toml"
        conf.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in config.items()))
        argv = [args.scorpio, "--config-path", conf, "serve", "--http-addr"]
        with service(root, "scorpio", argv) as daemon:
            base = daemon + "/v3/workspaces"
            create = dict(scope="/project", target=dict(kind="view", view_id=view),
                          delivery="full", upper_policy="private")
            ws = request(base, create)
            endpoint = base + "/" + ws["workspace_id"]
            mount = Path(ws["mountpoint"])
            try:
                for _ in range(400):
                    status = request(endpoint)
                    if status["hydration_state"] in ("failed", "complete"):
                        break
                    time.sleep(.05)
                assert status["hydration_state"] == "complete", status
                assert status["local_pin_state"] == "complete_snapshot"
                assert mount.is_mount() and ws["metadata_ready"] and ws["mount_state"] == "mounted"
                assert mount == root / "store_path/workspaces-v3" / ws["workspace_id"] / "mount"
                assert (mount / "input.txt").read_bytes() == (src / "input.txt").read_bytes()
                session = dict(worker_boot_seq=1, session_id="local-smoke", reconcile_seq=1)
                rec = request(server + "/v1/reconcile", session)
                builds = []
                for i in (1, 2):
                    text = f"private-edit-{i}\n"
                    (mount / "input.txt").write_text(text)
                    ident = f"smoke-{i}"
                    job = dict(exec_id=ident, attempt_iso=ident, cwd=str(mount), targets=["//:one" if i == 1 else "//:two"],
                               session_id=session["session_id"], agent_epoch=rec["agent_epoch"])
                    events = request(server + "/v1/exec", job)
                    if not events or events[-1]["type"] != "exit" or not events[-1]["success"]:
                        raise RuntimeError(events[-8:])
                    # The agent removes its attempt directory before emitting Exit.
                    # The Buck action checks the bytes before this cleanup.
                    assert events[-1]["cleanup_ok"] and not (mount / "buck-out" / ident).exists()
                    assert (src / "input.txt").read_text() == "immutable-source\n"
                    builds.append(dict(id=ident, exit=events[-1], output=text.strip()))
                return dict(commit=commit, view=view, snapshot=ws["snapshot_id"], builds=builds)
            finally:
                request(endpoint + "/destroy", dict(discard_dirty=True))
                assert not mount.is_mount()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("scorpio", "fixture", "worker", "buck2"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    if not __debug__ or not os.geteuid() or any(not path.is_absolute() for path in vars(a).values()):
        p.error("run as an ordinary user with checks enabled and absolute binary paths")
    with tempfile.TemporaryDirectory(prefix="orion-smoke-") as d:
        result = smoke(Path(d), a)
        assert d not in Path("/proc/self/mountinfo").read_text()
        print(json.dumps(result))
