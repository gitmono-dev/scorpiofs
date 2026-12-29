"""Local-only Buck2 execution for a trusted, opt-in cohort.

Grouping removes interpreter launches. Separate counts report real compiler
analyses, codegen invocations and links, including the unspecialized lane.
"""

import base64
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import time

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_action as ac
from demand_elf import need
import rustc_boundary as rb
from rustc_layout import bind
from rustc_typed import choose, diagnose, MAX_COUNT, sketch


def plans(paths):
    items = [rb.read(p) for p in paths]
    need(0 < len(items) <= MAX_COUNT, "invalid batch size")
    seen = set()
    for item in items:
        rb.private_plan(item)
        need(item["member"] not in seen and type(item["member"]) is str, "ambiguous member")
        seen.add(item["member"])
        need(
            all(
                item[k] == items[0][k]
                for k in (
                    "scope",
                    "platform",
                    "env",
                    "compile",
                    "mode",
                    "family_policy",
                    "cache",
                    "clean",
                )
            ),
            "mixed scope, tool or environment",
        )
        need(
            item["family_policy"] in ("adaptive", "proof", "exact", "cells")
            and item["mode"] == ("audit" if item["family_policy"] == "proof" else "project"),
            "invalid mode",
        )
    return items


def parallel(callback, groups):
    with ThreadPoolExecutor(max_workers=min(16, len(groups))) as pool:
        return list(pool.map(callback, groups))


def groups(tags, proof):
    bins = defaultdict(list)
    for i, t in enumerate(tags):
        bins[i if proof or not t else t].append(i)
    return list(bins.values())


def prepare(work, settings, out, requests):
    items = plans(requests)
    policy = rb.read(settings)
    cfg = items[0]
    mode = cfg["family_policy"]
    started = time.monotonic_ns()
    raw, analyses = {}, 0
    proof = mode == "proof"
    hints = [sketch(v["body"]) for v in items] if mode != "exact" else []
    past = set(policy["sketches"])
    recurrent = {i for i, h in enumerate(hints) if h and h in past}
    promising = 4 * len(recurrent) >= len(items)
    if proof or (mode != "exact" and (policy["analyze"] or (policy["wake"] and promising))):
        raw, analyses = diagnose(cfg["compile"], cfg["env"], [i["body"] for i in items], work)
    selected = dict(raw) if proof else choose(raw, set(policy["known"]))
    # Known sketches can elect to compile a fresh basis, always under the
    # actual typed signature, even on a false positive. Exact AC checks follow.
    selected.update({i: raw[i] for i in recurrent if i in raw})
    screening = time.monotonic_ns() - started
    tags = [selected[i].signature if i in selected else None for i in range(len(items))]
    batches = groups(tags, proof)

    def compile_one(batch):
        i = batch[0]
        plan = items[i]
        folder = work / str(i)
        folder.mkdir()
        obj = folder / "compile.o"
        start = time.monotonic_ns()
        if i in selected:
            answer = rb.compile_code(
                dict(plan, member=["family", tags[i]]), folder, obj, selected[i].source
            )
        else:
            answer = rb.private(plan, folder, obj)
        return batch, answer, time.monotonic_ns() - start, obj.read_bytes()

    outputs = parallel(compile_one, batches)
    entries = [None] * len(items)
    objects = {}
    times = []
    observed = []
    avoided = 0
    for batch, result, elapsed, data in outputs:
        digest = rb.sha(data)
        objects[digest] = base64.b64encode(data).decode()
        if result["status"] == "executed":
            times.append(elapsed)
        if tags[batch[0]]:
            avoided += len(batch) - int(result["status"] == "executed")
        for i in batch:
            entries[i] = dict(
                member=items[i]["member"],
                request=rb.input_digest(items[i]),
                object=digest,
                signature=tags[i],
                payload=selected[i].data.hex() if i in selected else None,
            )
        observed.append([batch, result["status"], digest, result["key"]])
    out.write_bytes(ac.encode(dict(records=entries, objects=objects)))
    return dict(
        analysis=analyses,
        analysis_ns=screening,
        typed=len(raw),
        translated=sorted(selected),
        promising=promising,
        sketches=sorted(set(hints) - {None}),
        members=len(items),
        admitted=len(selected),
        families=sorted(set(tags) - {None}),
        seen=sorted({x.signature for x in raw.values()}),
        batches=observed,
        compiles=len(times),
        avoided=avoided,
        compile_ns=times,
        words=sum(x.words for x in selected.values()),
        strings=sum(x.strings for x in selected.values()),
        policy=policy,
    )


def links(work, contract, input_file, driver, pairs):
    items = plans([p for p, _ in pairs])
    proof = items[0]["family_policy"] == "proof"
    need((driver is not None) == proof, "invalid reference provider")
    bundle = rb.read(input_file)
    records = bundle["records"]
    need(len(records) == len(items), "missing compiled member")
    for rec, plan in zip(records, items):
        need(
            rec["request"] == rb.input_digest(plan) and rec["member"] == plan["member"],
            "member changed between actions",
        )
    tags = [r["signature"] for r in records]
    batches = groups(tags, proof)

    def link_one(batch):
        i = batch[0]
        folder = work / str(i)
        folder.mkdir()
        rec = records[i]
        obj = folder / "compiled.o"
        data = base64.b64decode(bundle["objects"][rec["object"]], validate=True)
        need(rb.sha(data) == rec["object"], "compiler output mismatch")
        obj.write_bytes(data)
        tag = tags[i]
        if not tag:
            result = rb.link(items[i], folder, contract, obj, pairs[i][1], driver)
        elif proof:
            # The ordinary linker consumes each actual payload and the full
            # implementation separately, with no cached basis or group result.
            result = rb.link(
                items[i],
                folder,
                contract,
                obj,
                pairs[i][1],
                driver,
                literals=bytes.fromhex(rec["payload"]),
                family=tag,
            )
        else:
            base = folder / "basis.zip"
            zero = bytes(len(bytes.fromhex(rec["payload"])))
            result = rb.link(items[i], folder, contract, obj, base, literals=zero, family=tag)
            first, image = rb.unwrap(base)
            for j in batch:
                current = records[j]
                need(
                    current["object"] == rec["object"] and current["signature"] == tag,
                    "disagreeing machine code",
                )
                inputs = bytes.fromhex(current["payload"])
                need(len(inputs) == len(zero), "literal size mismatch")
                content = bind(image, inputs, expected=zero)
                digest = rb.sha(inputs)
                request = current["request"]
                key = ac.key([first["basis"], request, digest])
                leaf = dict(
                    key=key,
                    sha256=rb.sha(content),
                    status=result["status"] if j == i else "coalesced",
                )
                final = dict(
                    first,
                    member=items[j]["member"],
                    source=rb.sha(items[j]["source"].encode()),
                    request=request,
                    literal_sha=digest,
                    leaf=leaf,
                )
                rb.stable_zip(pairs[j][1], final, content)
        return [batch, result["status"], result["key"]]

    linked = parallel(link_one, batches)
    return dict(
        links=sum(status == "executed" for _, status, _ in linked),
        batches=linked,
        members=len(items),
        direct=proof,
    )


def main():
    action, *rest = sys.argv[1:]
    start = time.monotonic_ns()
    paths = list(map(Path, rest))
    with tempfile.TemporaryDirectory(
        dir=paths[-1].parent if action == "combine" else paths[1].parent
    ) as folder:
        work = Path(folder).resolve()
        if action == "screen":
            opts, out, *reqs = paths
            metrics = prepare(work, opts, out, reqs)
        elif action == "combine":
            contract, inventory, driver, *tail = paths
            pairs = list(zip(*[iter(tail)] * 2, strict=True))
            metrics = links(
                work, contract, inventory, None if driver == Path("project") else driver, pairs
            )
        else:
            raise ValueError("unsupported action")
    if Path("logs").is_dir():
        with (Path("logs") / ("family-" + str(os.getpid()))).open("x") as f:
            print(
                json.dumps(
                    dict(
                        event=action,
                        start_ns=start,
                        end_ns=time.monotonic_ns(),
                        status="executed",
                        **metrics,
                    )
                ),
                file=f,
            )


if __name__ == "__main__":
    main()
