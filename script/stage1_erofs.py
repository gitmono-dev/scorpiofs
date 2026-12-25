"""Nydus 3 native EROFS adapter for a trusted, isolated, local VM only.

The unprivileged scorpio process builds the image. Only this benchmark helper
sets up Linux loop devices and mounts. Do not use it with external, writable
or untrusted images. Native EROFS requires a complete local layer.
"""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from stage1_checkout import check
from stage1_native import Native, get, pin

DIGEST = re.compile("[a-f0-9]{64}")
ENCODER = "2dca5e1f5abd82ade166d3ab58cf1d1179d70d0903d5916d7136ea51919e55f2"
LOOP = "/usr/sbin/losetup"
COUNTERS = ("meta", "objects", "object_items", "content_bytes", "chunk")


def call(*args):
    return subprocess.check_output([str(a) for a in args], timeout=120, text=True).strip()


def images(cache, image):
    """Reject arbitrary paths, device names and writable backing files."""
    for key in ("key", "bootstrap_sha256", "blob_sha256"):
        check(DIGEST.fullmatch(image[key]), "invalid SHA-256")
    entry = cache / image["key"]
    for d in (cache, entry, entry / "blobs"):
        check(
            d.resolve(strict=True) == d
            and d.is_dir()
            and d.stat().st_uid == os.getuid()
            and d.stat().st_mode & 0o077 == 0,
            "not a private image cache",
        )
    paths = [entry / "blobs" / image["blob_sha256"], entry / "bootstrap"]
    total = 0
    for p in paths:
        s = p.lstat()
        check(
            p.resolve(strict=True) == p
            and stat.S_ISREG(s.st_mode)
            and s.st_nlink == 1
            and s.st_uid == os.getuid()
            and stat.S_IMODE(s.st_mode) == 0o400
            and s.st_size > 0,
            "not a sealed private image",
        )
        total += s.st_size
    check(total == image["image_bytes"], "changed image sizes")
    return paths


def backing(device):
    check(re.fullmatch("/dev/loop[0-9]+", device), "unexpected loop device")
    return Path("/sys/block") / Path(device).name / "loop/backing_file"


def attached(device, path):
    try:
        return backing(device).read_text().strip() == str(path)
    except FileNotFoundError:
        return False


class Devices:
    def __init__(self):
        self.dev = []

    def attach(self, path):
        check(not call("sudo", "-n", LOOP, "-j", path), "image already attached")
        device = call("sudo", "-n", LOOP, "--find", "--show", "--read-only", "--", path)
        check(attached(device, path), "wrong loop backing file")
        self.dev.append((device, path))
        check(
            (backing(device).parents[1] / "ro").read_text().strip() == "1", "loop is writable"
        )
        return device

    def release(self):
        # Detach only devices still pointing at our exact private files.
        while self.dev:
            device, path = self.dev[-1]
            check(attached(device, path), "loop changed before cleanup")
            call("sudo", "-n", LOOP, "--detach", device)
            limit = time.monotonic() + 10
            while attached(device, path) and time.monotonic() < limit:
                time.sleep(0.05)
            check(
                not attached(device, path) and not call("sudo", "-n", LOOP, "-j", path),
                "loop device still active",
            )
            self.dev.pop()


class Erofs:
    def __init__(self, root, base, manifest):
        self.reader = Native(root, base, manifest)
        self.home = self.reader.home
        self.cache = self.home / "images"
        self.tool = root / "nydus"
        check(self.reader.meta["nydus"] == ENCODER, "unexpected Nydus build")
        pin(self.tool, ENCODER)
        self.devices = Devices()
        self.meta = dict()
        self.image = None

    def start(self, seed, *, series=None):
        self.reader.start_source(seed, series=series)
        self.cache.mkdir(mode=0o700)

    def export(self, *, scope="/project", capture_errors=False):
        r = self.reader
        return json.loads(
            subprocess.check_output(
                [
                    r.cli,
                    "--config-path",
                    r.conf,
                    "--log-level",
                    "error",
                    "image",
                    scope,
                    "--cache-dir",
                    self.cache,
                    "--nydus",
                    self.tool,
                ],
                cwd=self.home,
                env=r.env,
                timeout=900,
                stderr=subprocess.PIPE if capture_errors else None,
            )
        )

    def materialize(self):
        receipt = self.export()
        source = get(self.reader.url + "/stats")
        if self.image is None:
            check(receipt["reused"] is False and source["object_items"] > 0, "missing import")
            self.image = receipt["image"]
            self.meta.update(cold=receipt, source=source)
        else:
            check(
                receipt["reused"] is True and receipt["image"] == self.image, "wrong cache hit"
            )
            check(
                all(source[name] == self.meta["source"][name] for name in COUNTERS),
                "reopened image fetched source data",
            )
            self.meta.update(hit=receipt, source_hit=source)

    def activate(self, target, *, keep_source=False):
        if not keep_source:
            self.reader.close()
        check(
            not target.is_symlink()
            and target.resolve(strict=True) == target
            and target.is_dir()
            and not any(target.iterdir())
            and not target.is_mount(),
            "unsafe lower directory",
        )
        blob, boot = images(self.cache, self.image)
        data = self.devices.attach(blob)
        meta = self.devices.attach(boot)
        call(
            "sudo",
            "-n",
            "/usr/bin/mount",
            "-in",
            "-t",
            "erofs",
            "-o",
            f"ro,nosuid,nodev,noexec,device={data}",
            meta,
            target,
        )
        fs, src, flags = call(
            "/usr/bin/findmnt", "-nf", "-o", "FSTYPE,SOURCE,OPTIONS", "--mountpoint", target
        ).split()
        check(
            fs == "erofs"
            and src == meta
            and {"ro", "nosuid", "nodev", "noexec"} <= set(flags.split(",")),
            "wrong lower mount",
        )
        self.meta.update(lower=[fs, src, flags], devices=[data, meta])

    def close(self):
        try:
            if self.reader.source and not self.reader.source.stdout.closed:
                self.reader.close()
        finally:
            self.devices.release()
