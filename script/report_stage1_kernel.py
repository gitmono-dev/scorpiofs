#!/usr/bin/env python3
"""Fail closed on incomplete or mismatched image/LayerFS replays.

The cold and pre-existing-base estimates are reported separately. All raw
timing and device counters remain paired within the predeclared block.
"""

import argparse
import json
from pathlib import Path

from bench_stage1_kernel_plan import plan
from report_stage1_public import (
    COMMIT,
    DIGEST,
    LAT,
    check,
    costs,
    data,
    read_case,
    sha,
    write_csv,
)
from report_stage1_storage import checksums, pressure_metrics

ENCODER = "2dca5e1f5abd82ade166d3ab58cf1d1179d70d0903d5916d7136ea51919e55f2"


def validate_image(v, expected, warm):
    cold = v["cold"]
    image = cold["image"]
    check(cold["reused"] is False and image["snapshot_id"] == expected, "wrong image import")
    for key in ("key", "bootstrap_sha256", "blob_sha256"):
        check(DIGEST.fullmatch(image[key]), "bad image digest")
    for key in ("files", "directories", "logical_bytes", "image_bytes"):
        check(type(image[key]) is int and image[key] > 0, "invalid image totals")
    check(("hit" in v) == warm and ("source_hit" in v) == warm, "wrong reopen state")
    for record in [cold, v["hit"]] if warm else [cold]:
        check(
            all(
                type(record[k]) is int and record[k] >= 0
                for k in ("resolve_ms", "wait_ms", "materialize_ms")
            ),
            "invalid export costs",
        )
    src = v["source"]
    freq = src["freq"]
    check(
        sum(freq.values()) == src["unique_objects"] > 0
        and sum(int(k) * n for k, n in freq.items())
        == src["object_items"]
        >= src["objects"]
        > 0,
        "invalid MST/2 counts",
    )
    if warm:
        check(v["hit"]["image"] == image and v["hit"]["reused"] is True, "different image")
        check(
            all(
                src[k] == v["source_hit"][k]
                for k in (
                    "chunk",
                    "objects",
                    "object_items",
                    "content_bytes",
                    "meta",
                    "raw",
                    "unique_bytes",
                    "freq",
                )
            ),
            "unexpected warm traffic",
        )
    return image


def sealed(root):
    storage = checksums(root)
    seal = root / "kernel.sha256"
    manifest = {}
    for line in seal.read_text(encoding="utf-8").splitlines():
        digest, sep, key = line.partition("  ")
        check(sep and DIGEST.fullmatch(digest) and key not in manifest, "bad image seal")
        manifest[key] = digest
    check(manifest["pressure.sha256"] == storage, "changed baseline")
    for key in [
        "freeze.sha256",
        "repair.sha256",
        "layer-pin.json",
        "image-pin.json",
        "kernel-plan.json",
        "image-probe.json",
    ]:
        check(manifest[key] == sha(root / key), "image plan seal drift")
    pin = data(root / "image-pin.json")
    lean = data(root / "lean-pin.json")
    check(
        COMMIT.fullmatch(pin["commit"])
        and DIGEST.fullmatch(pin["source_files_sha256"])
        and pin["predecessor"] == lean["scorpio"] != pin["scorpio"]
        and pin["nydus"] == ENCODER
        and pin["snapshot_source"] == lean["snapshot_source"]
        and all(
            manifest["image-v1/" + k] == pin[k] for k in ("scorpio", "snapshot_source", "nydus")
        ),
        "unexpected image client or encoder",
    )
    baseline = data(root / "scv1.layout.json")["mst_ready"]["snapshot"]
    probe = data(root / "image-probe.json")
    check(
        probe["overlap"] is True
        and probe["damaged_rejected"] is True
        and probe["scope_rejected"] is True
        and probe["credential_isolation"] is True
        and probe["forks"]
        == dict(isolation=True, switched=data(root / "commits.json")[1], unmounted=True)
        and probe["contended"]["reused"] is True
        and probe["contended"]["image"] == probe["cold"]["image"]
        and DIGEST.fullmatch(probe["sha256_tree"])
        and min(probe["executable"], probe["long_paths"], probe["links"]) > 0,
        "missing concurrency or content check",
    )
    return sha(seal), baseline, validate_image(probe, baseline, True)


def validate_run(item, seal, snapshot, original):
    def validate(root, info, kind, receipt):
        cfg = info["config"]
        pin = data(root / (item["binary"] + "-pin.json"))
        check(pin.items() <= cfg["pin"].items() and receipt["kernel"] == seal, "wrong client")
        reuse = item["reuse"]
        check(
            cfg["refresh_workers"] == 4
            and cfg["reuse_base"] is reuse
            and ("base_preparation" in info) == reuse
            and info["memory"]["samples"] > 0,
            "wrong base or pressure sampling",
        )
        if reuse:
            check(costs(info, "base_preparation")["seconds"] > 0, "warm preparation missing")
        if kind == "erofs":
            im = validate_image(cfg["erofs"], snapshot, reuse)
            check(
                all(im[k] == original[k] for k in ("files", "directories", "logical_bytes")),
                "source inventory mismatch",
            )
            check(
                info["bytes"]["seed"] == 0
                and info["bytes"]["store"] > 0
                and info["bytes"]["upper"] > 0,
                "unaccounted image bytes",
            )
        else:
            check(kind == "layerfs" and "erofs" not in cfg, "wrong baseline")

    return validate


def collect(root, partial=False):
    seal, snapshot, image = sealed(root)
    policy = plan()
    check(data(root / "kernel-plan.json") == policy, "not the scheduled crossover")
    history = data(root / "commits.json")
    check(
        history == data(Path(__file__).with_name("fixtures") / "stage1-chain.json"),
        "other history",
    )
    version = sha(root / "freeze.sha256")
    bootstrap = sha(root / "bootstrap.sha256")
    baseline = next(c for c in data(root / "protocol.json")["horizontal"][0] if c[0] == "scv1")
    ref = read_case(root, baseline, history, version, bootstrap)[0]
    rows, points, tags = [], [], []
    for group in policy["groups"]:
        for item in group:
            args = item["case"]
            tag = args[0]
            if partial and not (root / "receipts" / (tag + ".done.json")).is_file():
                continue
            check(tag not in tags, "duplicate trial")
            tags.append(tag)
            row, edits, _ = read_case(
                root,
                args,
                history,
                version,
                bootstrap,
                storage_validator=validate_run(item, seal, snapshot, image),
            )
            check(
                row["identity"] == ref["identity"]
                and row["restored"] == 224
                and row["public"] == 0
                and row["leaf"] == 320,
                "wrong workload",
            )
            info = data(root / (tag + ".layout.json"))
            row.update(client=item["binary"], reuse_base=int(item["reuse"]))
            row.update(pressure_metrics(info, args[-1]))
            for key in LAT:
                row["excluded_base_" + key] = info.get("base_preparation", {}).get(key, 0)
            native = info["config"].get("erofs", {})
            for key in ("logical_bytes", "image_bytes", "files", "directories"):
                row["snapshot_" + key] = native.get("cold", {}).get("image", {}).get(key, "")
            for key in (
                "objects",
                "object_items",
                "chunk",
                "content_bytes",
                "meta",
                "unique_objects",
            ):
                row["initial_" + key] = native.get("source", {}).get(key, "")
            for phase in ("cold", "hit"):
                for key in ("resolve_ms", "wait_ms", "materialize_ms"):
                    row[phase + "_" + key] = native.get(phase, {}).get(key, "")
            rows.append(row)
            points.extend(edits)
    if not partial:
        check(
            data(root / "kernel-all.json")
            == dict(seal=seal, plan=sha(root / "kernel-plan.json"), results=tags),
            "missing kernel experiment",
        )
    return rows, points


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--partial", action="store_true")
    a = ap.parse_args()
    rows, points = collect(a.root, a.partial)
    check(rows, "no results")
    a.out.mkdir()
    write_csv(a.out / "kernel.csv", rows)
    write_csv(a.out / "kernel-rounds.csv", points)
    print(json.dumps(dict(trials=len(rows), rounds=len(points), complete=not a.partial)))
