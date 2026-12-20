#!/usr/bin/env python3
"""Foreground idle monitor. Use one supervised process per trusted pool."""
import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

from build_policy import private_dir
import layer_archive
import private_layers as layers


def sweep(root, store, seconds):
    identity = layers.store_id(root, store)
    start = time.monotonic()
    result = dict(spilled=0, archived_bytes=0, busy=0, errors=[])
    for slot in sorted(root.iterdir()):
        if not re.fullmatch("[a-f0-9]{64}", slot.name):
            continue
        try:
            private_dir(slot)
            ready = slot / "ready"
            if not (ready / "tier").is_file():
                continue
            with ExitStack() as stack:
                cold = store / slot.name
                layers.lock_dir(stack, cold)
                layers.lock_dir(stack, slot)
                if not ready.exists():
                    continue
                private_dir(ready)
                if ((ready / "tier").read_text() != identity
                        or time.time() - ready.stat().st_mtime < seconds):
                    continue
                seal = layers.verify(ready, slot.name)
                size = layer_archive.publish(ready, cold, seal)
                with tempfile.TemporaryDirectory(dir=slot) as trash:
                    ready.rename(Path(trash) / "retired")
                result["spilled"] += 1
                result["archived_bytes"] += size
        except BlockingIOError:
            result["busy"] += 1
        except (OSError, ValueError) as error:
            result["errors"].append([slot.name, str(error)])
    return dict(result, seconds=time.monotonic() - start, timestamp=time.time())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--private-layers", required=True, type=Path)
    p.add_argument("--layer-store", required=True, type=Path)
    p.add_argument("--idle-seconds", type=float, default=900)
    p.add_argument("--poll-seconds", type=float, default=30)
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    if os.geteuid() == 0 or not all(math.isfinite(v) and v > 0
                                    for v in (args.idle_seconds, args.poll_seconds)):
        p.error("use positive intervals and the ordinary build user")
    while True:
        stats = sweep(args.private_layers, args.layer_store, args.idle_seconds)
        if args.once or stats["spilled"] or stats["errors"]:
            print(json.dumps(stats), flush=True)
        if args.once:
            return int(bool(stats["errors"]))
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
