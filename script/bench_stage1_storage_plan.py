"""Separate, paired storage controls. Never append samples to the original crossover."""

from pathlib import Path
import json
import sys

from bench_stage1_plan import case

# Each tuple fixes the native binary, lazy hint policy and Git index concurrency.
# Only the refresh pool changes in the final two pairs. In all cases Buck2 runs
# with the same 16 private inputs and the same immutable library population.
FEATURES = {
    "svbaseline": ("repair", False, 4),
    "svasync": ("repair", True, 4),
    "svwindow": ("window", False, 4),
    "svdefer": ("window", True, 4),
    "svpacked": ("shelf", True, 4),
    "svlean": ("lean", True, 4),
    "svlayer": ("layer", False, 4),
    "svwide": ("lean", True, 16),
    "svlayerwide": ("layer", False, 16),
}

FULL = ("svlayer", "svbaseline", "svwindow", "svdefer", "svasync", "svpacked", "svlean")
PRIMARY = ("svbaseline", "svlean", "svlayer")
PARALLEL = ("svlayerwide", "svwide")
BLOCKS = [order for row in (FULL, PRIMARY, PARALLEL) for order in (row, row[::-1])]


def plan():
    groups = []
    for number, block in enumerate(BLOCKS, 1):
        cells = []
        for arm in block:
            binary, deferred, workers = FEATURES[arm]
            kind = "layerfs" if binary == "layer" else "scorpio"
            label = arm + str(number)
            args = case(label, cache="fastseed", phase="drain", layout=kind)
            flags = [
                "--kind",
                kind,
                "--label",
                label,
                "--observe-pressure",
                "--refresh-workers",
                str(workers),
            ]
            if binary != "layer":
                flags.extend(["--native-dir", binary + "-v1", "--pin", binary + "-pin.json"])
            if deferred:
                flags.append("--async-hints")
            cells.append(
                dict(case=args, binary=binary, deferred=deferred, workers=workers, flags=flags)
            )
        groups.append(cells)
    return dict(
        revision=1,
        workload="same 16-way stage1 replay, split index, 20 novel private edits per tree",
        primary="through persist+sync, vda sectors, VM memory, page reclaim, validated endpoints",
        scope="supplementary, counterbalanced, no grouping with the original data",
        groups=groups,
    )


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x") as f:
        json.dump(plan(), f, sort_keys=True, indent=1)
