"""Balanced order for the local kernel-path experiment.

Four treatments form a Williams design. Each occurs once in every position
and every ordered pair of distinct treatments occurs once per four blocks.
The measured second invocation always has new worktrees and an existing base.
"""

import json
from pathlib import Path
import sys

from bench_stage1_plan import case


def trial(index, name):
    image = name.endswith("image")
    warm = name.startswith("nywarm")
    label = name + str(index)
    kind = "erofs" if image else "layerfs"
    flags = ["--kind", kind, "--label", label, "--observe-pressure", "--refresh-workers", "4"]
    if image:
        flags += ["--native-dir", "image-v1", "--pin", "image-pin.json"]
    if warm:
        flags.append("--reuse-base")
    return dict(
        case=case(label, cache="fastseed", phase="drain", layout=kind),
        flags=flags,
        reuse=warm,
        binary="image" if image else "layer",
    )


def plan():
    names = ["nyimage", "nylayer", "nywarmimage", "nywarmlayer"]
    # Cycle through every position again with the treatment mapping reversed.
    matrix = [[(j + i) % 4 for j in (0, 1, 3, 2)] for i in range(4)]
    matrix += [[3 - j for j in row] for row in matrix]
    return dict(
        version=1, groups=[[trial(i, names[j]) for j in row] for i, row in enumerate(matrix, 1)]
    )


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x") as dest:
        json.dump(plan(), dest, sort_keys=True)
