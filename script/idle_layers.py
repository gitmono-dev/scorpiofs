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
import memory_pressure
import private_layers as layers
from write_budget import WriteBudget


def sweep(root, store, seconds, *, pressure=None, max_idle=None, budget=None):
    identity = layers.store_id(root, store)
    start = time.monotonic()
    result = dict(spilled=0, archived_bytes=0, busy=0, errors=[])
    before = (budget.written, budget.wait) if budget else (0, 0)

    def refresh():
        if pressure is None:
            return seconds
        values = memory_pressure.sample(root)
        active = pressure.update(values)
        result.setdefault("initial", values)
        result.update(pressure=active, levels=values)
        return seconds if active else max_idle

    limit = refresh()
    candidates = []
    if limit is not None:
        for slot in root.iterdir():
            if not re.fullmatch("[a-f0-9]{64}", slot.name):
                continue
            try:
                private_dir(slot)
                ready = slot / "ready"
                if (ready / "tier").is_file():
                    candidates.append((ready.lstat().st_mtime_ns, slot))
            except FileNotFoundError:
                continue  # leased during discovery
            except (OSError, ValueError) as error:
                result["errors"].append([slot.name, str(error)])

    for _, slot in sorted(candidates):
        if limit is None:
            break
        ready = slot / "ready"
        try:
            with ExitStack() as stack:
                cold = store / slot.name
                layers.lock_dir(stack, cold)
                layers.lock_dir(stack, slot)
                if not ready.exists():
                    continue
                private_dir(ready)
                if ((ready / "tier").read_text() != identity
                        or time.time() - ready.stat().st_mtime < limit):
                    continue
                seal = layers.verify(ready, slot.name)
                size = layer_archive.publish(ready, cold, seal, budget=budget)
                with tempfile.TemporaryDirectory(dir=slot) as trash:
                    ready.rename(Path(trash) / "retired")
                result["spilled"] += 1
                result["archived_bytes"] += size
        except BlockingIOError:
            result["busy"] += 1
        except (OSError, ValueError) as error:
            result["errors"].append([slot.name, str(error)])
        # Re-sample after releasing the locks. Stop as soon as pressure
        # clears, even if many more idle slots were discovered above.
        limit = refresh()

    if budget:
        result.update(written_bytes=budget.written-before[0], throttle_s=budget.wait-before[1])
    return dict(result, seconds=time.monotonic() - start, timestamp=time.time())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--private-layers", required=True, type=Path)
    p.add_argument("--layer-store", required=True, type=Path)
    p.add_argument("--idle-seconds", type=float, default=900)
    p.add_argument("--poll-seconds", type=float, default=30)
    p.add_argument("--once", action="store_true")
    p.add_argument("--adaptive", action="store_true", help="spill eligible slots under pressure")
    p.add_argument("--memory-high-percent", type=float, default=85)
    p.add_argument("--memory-low-percent", type=float, default=75)
    p.add_argument("--pool-high-percent", type=float, default=80)
    p.add_argument("--pool-low-percent", type=float, default=65)
    p.add_argument("--max-idle-seconds", type=float, help="optional expiry even without pressure")
    p.add_argument("--write-mib-s", type=float, help="compressed archive write MiB/s per monitor")
    args = p.parse_args()
    if os.geteuid() == 0 or not all(math.isfinite(v) and v > 0
                                    for v in (args.idle_seconds, args.poll_seconds)):
        p.error("use positive intervals and the ordinary build user")
    if args.max_idle_seconds is not None and (
            not args.adaptive or not math.isfinite(args.max_idle_seconds)
            or args.max_idle_seconds < args.idle_seconds):
        p.error("max idle requires adaptive mode and must be at least idle seconds")
    try:
        pressure = memory_pressure.Pressure(args) if args.adaptive else None
        budget = WriteBudget(args.write_mib_s) if args.write_mib_s is not None else None
    except ValueError as e:
        p.error(str(e))
    # One budget per pool. Do not allow two monitors to multiply its limit.
    private_dir(args.private_layers)
    with ExitStack() as stack:
        layers.lock_dir(stack, args.private_layers)
        while True:
            active = pressure and pressure.active
            stats = sweep(args.private_layers, args.layer_store, args.idle_seconds,
                          pressure=pressure, max_idle=args.max_idle_seconds, budget=budget)
            if (args.once or stats["spilled"] or stats["errors"]
                    or (pressure and active != pressure.active)):
                print(json.dumps(stats), flush=True)
            if args.once:
                return int(bool(stats["errors"]))
            time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
