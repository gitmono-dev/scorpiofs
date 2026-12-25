"""Reconcile compiler processes against the application event stream."""

from collections import Counter
from pathlib import Path
import json
import re


def require(ok, why):
    if not ok:
        raise ValueError(why)


def expected_processes(rows):
    expected = Counter()
    for row in rows:
        if row["i"] == 0:
            continue
        expected.update(row["dirty"])
        for ev in row["events"]:
            if ev["event"] == "bridge" and ev["status"] == "executed":
                expected["rustc_main"] += 1
            if ev["event"] == "screen":
                expected["scorpio_leaf"] += ev["compiles"]
                expected["witness"] += ev["analysis"]
    return +expected


def trace_count(stream, engine):
    """Count only successful execve of the real engine, including resumed calls."""
    pending = {}
    seen = Counter()
    prefix = 'execve("' + engine + '",'
    for line in stream:
        if prefix in line:
            pid, _, _rest = line.split(None, 2)
            m = re.search(r'"--crate-name", "([a-zA-Z0-9_]+)"', line)
            if not m:
                # rustc -vV and target queries are not compiles.
                require(
                    '"-vV"' in line
                    or '"--print' in line
                    or '"-V"' in line
                    or '"--version"' in line,
                    "unknown successful compiler command",
                )
                continue
            require(pid not in pending, "unresolved compiler exec")
            if "<unfinished ...>" in line:
                pending[pid] = m[1]
                continue
            name = m[1]
        elif "<... execve resumed>" in line and (pid := line.split(None, 1)[0]) in pending:
            name = pending.pop(pid)
        else:
            continue
        require(line.rstrip().endswith("= 0"), "compiler failed to launch")
        seen[name] += 1
    require(not pending, "truncated exec trace")
    return seen


def reconcile(path, tag):
    here = Path(path)
    engine = json.loads((here / "stage.json").read_bytes())["env"]["RUSTC_REAL"]
    rows = [json.loads((here / "lab" / tag / f"{i}.json").read_bytes()) for i in range(1, 21)]
    expected = expected_processes(rows)
    with (here / (tag + ".exec")).open() as stream:
        seen = trace_count(stream, engine)
    require(
        expected == seen, f"trace mismatch: missing={expected - seen}, extra={seen - expected}"
    )
    return dict(
        count=sum(seen.values()),
        public=sum(len(r["dirty"]) for r in rows),
        restored=sum(len(r.get("public_restored", [])) for r in rows),
        names=dict(seen),
    )


if __name__ == "__main__":
    import sys

    for label in sys.argv[1:]:
        result = reconcile(".", label)
        print(label, {k: v for k, v in result.items() if k != "names"})
        with Path(label + ".counts.json").open("x") as f:
            json.dump(result, f, sort_keys=True)
