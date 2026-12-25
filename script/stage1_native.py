"""Optional local MST/2 source fixture and Linux ScorpioFS v3 client.

Use a dedicated, offline VM with FUSE available to this user. This adapter
does not edit FUSE configuration. The client and the loopback fixture must
be built beforehand and pinned by the test operator.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import subprocess
import time
from urllib.request import ProxyHandler, build_opener

from stage1_checkout import check


# Restrict the local control plane to loopback, including with a system proxy.
LOCAL = build_opener(ProxyHandler({}))


def get(url):
    # Hydration can hold the workspace lock during a very large batch.
    with LOCAL.open(url, timeout=180) as response:
        return json.load(response)


def pin(binary, expected):
    check(
        binary.resolve(strict=True) == binary
        and binary.is_file()
        and os.access(binary, os.X_OK),
        "not a local executable",
    )
    with binary.open("rb") as f:
        check(
            hashlib.file_digest(f, "sha256").hexdigest() == expected, "fixture binary mismatch"
        )


class Native:
    def __init__(self, root, base, manifest, *, full=False, async_hints=False):
        self.async_hints = async_hints
        self.cli = root / "scorpio"
        self.server = root / "snapshot_source"
        self.home = base / "mst"
        self.conf = self.home / "scorpio.toml"
        self.meta = json.loads(manifest.read_bytes())
        for binary in [self.cli, self.server]:
            pin(binary, self.meta[binary.name])
        self.env = dict(
            PATH="/usr/bin:/bin",
            LANG="C.UTF-8",
            HOME=str(self.home),
            XDG_CACHE_HOME=str(self.home / "cache"),
            NO_PROXY="127.0.0.1,localhost",
            RUST_LOG="warn",
        )
        self.service = self.source = None
        self.snapshot = None
        self.seen = set()
        self.full = full

    def start_source(self, seed, *, series=None):
        self.home.mkdir(mode=0o700)
        with (self.home / "source.log").open("x") as f:
            self.source = subprocess.Popen(
                [self.server, seed, *([series] if series is not None else [])],
                cwd=self.home,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=f,
                text=True,
            )
        self.url = self.source.stdout.readline().strip()
        check(
            re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", self.url), "MST/2 fixture unavailable"
        )
        cfg = dict(
            base_url=self.url,
            mst2_base_url=self.url,
            mst2_scope="/project",
            mst2_lower_enabled=True,
        )
        for key in (
            "workspace",
            "store_path",
            "config_file",
            "antares_upper_root",
            "antares_cl_root",
            "antares_mount_root",
            "antares_state_file",
        ):
            cfg[key] = str(self.home / key)
        self.conf.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in cfg.items()))

    def start(self, seed):
        self.start_source(seed)
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{port.getsockname()[1]}"
        self.api = "http://" + host
        options = ["--workspace-async-hints"] if self.async_hints else []
        with (self.home / "service.log").open("x") as log:
            self.service = subprocess.Popen(
                [self.cli, "--config-path", self.conf, "serve", "--http-addr", host, *options],
                cwd=self.home,
                env=self.env,
                stdout=log,
                stderr=log,
            )
        # Limit changes to the private service. fd-backed upper inodes may
        # exhaust a small interactive soft limit on a many-workspace host.
        low, high = resource.prlimit(self.service.pid, resource.RLIMIT_NOFILE)
        target = min(65536, high) if high != resource.RLIM_INFINITY else 65536
        if low < target:
            resource.prlimit(self.service.pid, resource.RLIMIT_NOFILE, (target, high))
        self.meta["nofile"] = max(low, target)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            check(self.service.poll() is None, "ScorpioFS exited on startup")
            try:
                with LOCAL.open(self.api + "/health", timeout=1) as r:
                    if r.status == 200:
                        return
            except OSError:
                time.sleep(0.05)
        raise TimeoutError("ScorpioFS did not start")

    def workspace(self):
        args = [
            self.cli,
            "--config-path",
            self.conf,
            "workspace",
            "--endpoint",
            self.api,
            "create",
            "/project",
        ]
        if self.full:
            args.append("--full")
        result = json.loads(
            subprocess.check_output(args, env=self.env, cwd=self.home, timeout=600)
        )
        path = Path(result["mountpoint"])
        check(
            path.is_mount()
            and path.resolve(strict=True) == path
            and path.is_relative_to(self.home / "store_path")
            and path not in self.seen,
            "missing or unexpected v3 mount",
        )
        self.seen.add(path)
        snapshot = result["snapshot_id"]
        if self.snapshot is None:
            self.snapshot = snapshot
        check(snapshot and snapshot == self.snapshot, "not the same public snapshot")
        if self.full:
            key = result["workspace_id"]
            check(re.fullmatch(r"[0-9a-f-]{36}", key), "invalid workspace")
            deadline = time.monotonic() + 900
            while True:
                state = get(self.api + "/v3/workspaces/" + key)
                if state["hydration_state"] == "complete":
                    check(
                        state["metadata_ready"]
                        and state["local_pin_state"] == "complete_snapshot",
                        "snapshot not fully local",
                    )
                    break
                check(
                    state["hydration_state"] != "failed" and time.monotonic() < deadline,
                    "hydration failed",
                )
                time.sleep(0.1)
        return path

    def stats(self):
        check(self.source.poll() is None and self.service.poll() is None, "service lost")
        return dict(
            source=get(self.url + "/stats"), snapshot=self.snapshot, views=len(self.seen)
        )

    def close(self):
        try:
            if self.service:
                if self.service.poll() is None:
                    self.service.send_signal(signal.SIGTERM)
                check(self.service.wait(timeout=90) == 0, "ScorpioFS shutdown failed")
        finally:
            if self.source:
                if self.source.poll() is None:
                    self.source.terminate()
                self.source.wait(timeout=30)
                self.source.stdout.close()
