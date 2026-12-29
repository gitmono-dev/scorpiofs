"""Descriptive time decomposition of the same paired replays. No refitting."""

from pathlib import Path
from statistics import median
import json
from zipfile import ZipFile


def segments(r):
    # The production script's build timer includes the whole Buck2 command.
    # Do not add post_s twice: it is part of verification for assisted modes.
    end = r["wall"]
    start, build, verify = r["checkout"], r["build"], r["verify"]
    prep = end - start - build - verify
    post = r.get("post_s", 0)
    if min(start, build, verify, prep, post, verify - post) < -1e-7:
        raise ValueError("overlapping clock segments")
    return dict(
        wall=end,
        checkout=start,
        prepare=prep,
        build=build,
        verification=verify - post,
        post=post,
    )


def stats(a, b):
    if not a or len(a) != len(b):
        raise ValueError("missing pair")
    out = dict(old=median(a), new=median(b), delta=median(y - x for x, y in zip(a, b)))
    if all(v > 0 for v in a):
        out["pct"] = median(100 * (y / x - 1) for x, y in zip(a, b))
    return out


def analyze(archive, report):
    by_run = {}
    with ZipFile(archive) as z:
        for key in report["meta"]["trial_order"]:
            rows = json.loads(z.read("runs/" + key + ".json"))["rows"]
            by_run[key] = [segments(r) for r in rows[1:]]
            if len(by_run[key]) != 20:
                raise ValueError("wrong history length")
    details = {}
    for key, case in report["comparisons"].items():
        public, private = (list(case["phases"][k]["indices"]) for k in ("public", "private"))
        if sorted(public + private) != list(range(1, 21)) or private[-1] != 20:
            raise ValueError("unexpected dependency schedule")
        groups = dict(public=public, private=private, ordinary=private[:-1], final=[20])
        details[key] = {}
        for name, ids in groups.items():
            items = dict(indices=ids)
            for field in ("wall", "checkout", "prepare", "build", "verification", "post"):
                a, b = [
                    [sum(by_run[p[side]][i - 1][field] for i in ids) for p in case["pairs"]]
                    for side in (0, 1)
                ]
                items[field] = stats(a, b)
            if (
                name in case["phases"]
                and items["wall"]["pct"] != case["phases"][name]["values"]["wall_s"]["pct"]
            ):
                raise ValueError("unexpected timing difference")
            details[key][name] = items
    return details


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 4:
        raise SystemExit("python report_stage1_time.py receipts.zip summary.json NEW_FILE")
    data = analyze(sys.argv[1], json.loads(Path(sys.argv[2]).read_bytes()))
    with Path(sys.argv[3]).open("x", encoding="utf8", newline="\n") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
