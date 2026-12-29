"""Paired empty-cache supplement to the kernel-path experiment.

The dependency plan, the 20 commits and the 320 private inputs are unchanged.
Each trial has a new, writable, empty action cache with link caching enabled.
"""

from pathlib import Path
import json
import sys

from bench_stage1_kernel_plan import trial


def plan():
    groups = []
    index = 0
    for block, swap in enumerate((False, True, True, False), 1):
        pair = []
        for backend in ["layer", "image"] if swap else ["image", "layer"]:
            index += 1
            entry = trial(block, "ny" + backend)
            name = "np" + backend + str(block)
            entry["case"][0] = name
            entry["case"][3] = "fresh" + str(index)
            flags = entry["flags"]
            flags[flags.index("--label") + 1] = name
            pair.append(entry)
        groups.append(pair)
    return dict(version=1, groups=groups)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x") as stream:
        json.dump(plan(), stream, sort_keys=True)
