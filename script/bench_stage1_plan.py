"""Generate the predeclared Buck2 / stage1 crossover protocol."""

import sys
from pathlib import Path
import json


def case(
    label,
    arm="buck2",
    live=2048,
    cache="disabled",
    wave="novel",
    fmt="split",
    phase="off",
    trace="no",
    links=None,
    layout="steady",
):
    if arm == "cargo":
        fmt = "none"
    if links is None:
        links = "exact" if cache != "disabled" else "off"
    return [label, arm, str(live), cache, wave, fmt, phase, trace, links, layout]


def trial(tag, index):
    name = tag + str(index)
    scope = "cohort" + str(index)
    if tag in ("git", "lfs", "ovl", "lwb", "scv", "sfu"):
        kind = {
            "git": "git",
            "lfs": "layerfs",
            "ovl": "overlay",
            "lwb": "layerwb",
            "scv": "scorpio",
            "sfu": "full",
        }[tag]
        return case(name, cache="fastseed", phase="drain", layout=kind)
    if tag == "prior":
        return case(name, "cargo", 0)
    if tag == "live":
        return case(name, "cargo")
    if tag == "direct":
        return case(name, fmt="full")
    if tag == "split":
        return case(name)
    if tag == "priorpub":
        return case(name, "cargo", 0, wave="shift")
    if tag == "publish":
        return case(name, wave="shift", cache=scope)
    if tag == "library":
        return case(name, cache=scope, links="off")
    if tag == "hit":
        return case(name, cache=scope)
    if tag == "legacyfork":
        return case(name, "cargo", 0, wave="fork")
    if tag == "reusefork":
        return case(name, wave="fork", cache=scope)
    raise ValueError(tag)


# Four counterbalanced blocks of all controls, then two primary blocks.
# Each exact reader and divergent fork consumes its own block's publication.
BLOCKS = [
    "prior live direct split priorpub publish library hit legacyfork reusefork",
    "publish priorpub hit library reusefork legacyfork split direct live prior",
    "direct split prior live priorpub publish legacyfork reusefork hit library",
    "publish priorpub reusefork legacyfork library hit live prior split direct",
    "prior priorpub publish hit",
    "publish priorpub hit prior",
]
SOURCES = [
    "git lfs scv lwb ovl",
    "scv lfs ovl git lwb",
    "ovl lwb lfs git scv",
    "lwb git ovl scv lfs",
]


def schedule(groups):
    return [[trial(tag, i + 1) for tag in row.split()] for i, row in enumerate(groups)]


protocol = dict(
    version=1,
    bench="compiler stage1 seeded first-parent replay",
    primary="all incl startup and warm stage1, fixed hardware, paired medians (read/write bytes at vda after sync)",
    secondary="edits incl startup, sum of per-round wall, VM unavailable bytes, cgroup peak, per-stage source-layout writes",
    controls="same seed restored each run; publication before fresh reader; record but exclude diagnostics; no trimming",
    order=[
        "main.1",
        "horizontal.1",
        "checks",
        "main.2",
        "horizontal.2",
        "main.3",
        "horizontal.3",
        "main.4",
        "horizontal.4",
        "main.5",
        "main.6",
    ],
    worktrees=16,
    rounds=20,
    main=schedule(BLOCKS),
    horizontal=schedule(SOURCES),
    # Explicit diagnostic controls; never include these in the timing population.
    checks=[
        case("oracle1", wave="fork"),
        case("traceold1", "cargo", 0, trace="trace"),
        case("tracehit1", cache="fastseed", trace="trace"),
        case("tracefork1", cache="forktrace", wave="fork", trace="trace"),
        case("tracepub1", cache="publishtrace", wave="shift", trace="trace"),
    ],
)
if __name__ == "__main__":
    with Path(sys.argv[1] if len(sys.argv) > 1 else "protocol.json").open("x") as f:
        json.dump(protocol, f, indent=1)
