#!/usr/bin/env python3
"""Local Buck2 consumer for update_worktrees.py. No persistent daemon or CI credentials."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--results", type=Path, required=True,
                   help="private, fresh invocation directory outside the source")
    p.add_argument("--action-cache", type=Path, help="private local cache for scorpio_action rules")
    p.add_argument("--crate-hot-keep", type=int, help="retain this many recent tmpfs library versions")
    p.add_argument("--crate-casfs", type=Path, help="dedicated CASFS hot library directory")
    p.add_argument("--crate-tmpfs", type=Path, help="private bounded tmpfs for shared Rust crates")
    p.add_argument("--action-policy", choices=("always", "adaptive"), default="always")
    p.add_argument("--action-scope", help="trusted principal, project and sharing policy")
    p.add_argument("--action-platform", help="pinned toolchain and external dependency identity")
    p.add_argument("targets", nargs="+")
    args = p.parse_args()
    if args.crate_hot_keep is not None and (
            args.crate_hot_keep < 0 or not args.crate_tmpfs or args.crate_casfs):
        p.error("--crate-hot-keep requires a nonnegative count and a plain --crate-tmpfs")
    idx = os.environ["SCORPIO_VIEW_INDEX"]
    if (not re.fullmatch("[0-9]{1,2}", idx) or not args.binary.is_absolute()
            or not all(re.fullmatch(r"//[A-Za-z0-9_./-]*:[A-Za-z0-9_.+-]+", t)
                       and ".." not in t.split("/") for t in args.targets)):
        p.error("expected numeric index, absolute buck2 path and explicit //pkg:target labels")
    results = args.results.resolve(strict=True)
    if (results.stat().st_uid != os.getuid() or results.stat().st_mode & 0o077
            or results.is_relative_to(Path.cwd())):
        p.error("expected a private result directory outside the source")
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME")
           if k in os.environ}
    options = []
    if any(v is not None for v in (args.action_cache, args.action_scope, args.action_platform)):
        cache = args.action_cache
        if (not cache or not cache.is_absolute() or cache.is_symlink() or not cache.is_dir()
                or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077
                or cache.resolve().is_relative_to(Path.cwd())
                or results.is_relative_to(cache.resolve()) or cache.resolve().is_relative_to(results)
                or not all(re.fullmatch(r"[A-Za-z0-9_.:+/-]+", v or "")
                           for v in (args.action_scope, args.action_platform, str(cache)))):
            p.error("provide a separate private action cache, scope and pinned platform")
        for k, v in (("cache", cache.resolve()), ("scope", args.action_scope),
                     ("platform", args.action_platform)):
            options += ["-c", f"scorpio.{k}={v}"]
        options += ["-c", f"scorpio.policy={args.action_policy}"]
        if args.crate_hot_keep is not None:
            options += ["-c", f"scorpio.crate_hot_keep={args.crate_hot_keep}"]
        if args.crate_casfs and not args.crate_tmpfs:
            p.error("CASFS requires --crate-tmpfs for the session mailbox")
        for setting, hot in (("crate_tmpfs", args.crate_tmpfs), ("crate_casfs", args.crate_casfs)):
            if not hot:
                continue
            if (not hot.is_absolute() or hot.resolve(strict=True) != hot
                    or not re.fullmatch(r"[A-Za-z0-9_.+/-]+", str(hot))
                    or not hot.is_dir() or hot.stat().st_uid != os.getuid()
                    or hot.stat().st_mode & 0o077 or hot.is_relative_to(Path.cwd())
                    or results.is_relative_to(hot) or hot.is_relative_to(results)):
                p.error("provide a separate private directory for shared crates")
            options += ["-c", f"scorpio.{setting}={hot}"]
    elif args.crate_tmpfs or args.crate_casfs:
        p.error("crate tmpfs requires an action cache")
    elif args.action_policy == "adaptive":
        p.error("adaptive policy requires an action cache")
    attempt = "scorpio-" + uuid.uuid4().hex
    cmd = [args.binary, "--isolation-dir", attempt, "build", "--no-buckd",
           "--console=simple", "--show-json-output", *options, "--", *args.targets]
    generated = Path("buck-out")
    # Never remove a checked-out or replayed buck-out, including a symlink.
    generated.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=results, prefix=".home-") as home:
            artifacts = json.loads(subprocess.check_output(cmd, env=dict(env, HOME=home)))
        if not artifacts or len(artifacts) != len(set(args.targets)):
            raise ValueError("expected one output for every target")
        root = (generated / attempt).resolve(strict=True)
        if not root.is_relative_to(Path.cwd()):
            raise ValueError("output root escaped the view")
        with tempfile.TemporaryDirectory(dir=results) as temp:
            dest = Path(temp) / "outputs"
            dest.mkdir()
            manifest = {}
            for i, (target, name) in enumerate(sorted(artifacts.items())):
                path = Path(name).resolve(strict=True)
                if not path.is_relative_to(root) or not path.is_file():
                    raise ValueError("expected a regular output under this isolation directory")
                copy = dest / str(i)
                shutil.copyfile(path, copy)
                with copy.open("rb") as f:
                    manifest[target] = dict(file=copy.name,
                                            sha256=hashlib.file_digest(f, "sha256").hexdigest())
                if options and path.name == "artifact":
                    # Buck2 may point the two sibling symlinks at different
                    # content-addressed directories. Resolve each independently.
                    sidecar = Path(name).with_name("scorpio-receipt.json")
                    if sidecar.exists():
                        sidecar = sidecar.resolve(strict=True)
                        if (not sidecar.is_relative_to(root) or not sidecar.is_file()
                                or sidecar.stat().st_size > 2048):
                            raise ValueError("invalid action receipt")
                        receipt = json.loads(sidecar.read_bytes())
                        if receipt["sha256"] != manifest[target]["sha256"]:
                            raise ValueError("action output does not match receipt")
                        manifest[target]["action"] = receipt
                        if path.stat().st_mode & 0o111:
                            copy.chmod(0o700)
            (dest / "manifest.json").write_text(json.dumps(dict(
                attempt=attempt, targets=manifest, worktree=int(idx))))
            dest.rename(results / idx)
    finally:
        # The output only existed in this disposable private view.
        shutil.rmtree(generated)


if __name__ == "__main__":
    main()
