#!/usr/bin/env python3
"""Time read-only verification of one trusted Linux build base."""
import argparse
import json
import re
import statistics
import time
from pathlib import Path

from build_view import seal


def measure(root, artifact, expected, rounds):
    """Check every sample against an independent, previously recorded seal."""
    if not re.fullmatch("[0-9a-f]{64}", expected) or not 3 <= rounds <= 25:
        raise ValueError("expected a SHA-256 seal and 3 to 25 rounds")
    orders = [(1, 4, 8, 2), (2, 8, 4, 1), (8, 1, 2, 4), (4, 2, 1, 8)]
    samples = []
    for number in range(rounds):
        for jobs in orders[number % len(orders)]:
            started = time.monotonic()
            actual = seal(root, artifact, jobs)
            elapsed = time.monotonic() - started
            if actual != expected:
                raise ValueError("build output differs from the recorded seal")
            samples.append(dict(rep=number + 1, jobs=jobs, elapsed=elapsed, digest=actual))
    medians = {j: statistics.median(s["elapsed"] for s in samples if s["jobs"] == j)
               for j in (1, 2, 4, 8)}
    # Prefer fewer workers for near ties. A calibration is advice only.
    selected = min(j for j, cost in medians.items() if cost <= min(medians.values()) * 1.03)
    return dict(rows=samples, cost=medians, selected=selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path,
                        help="private generation/base directory on a trusted local filesystem")
    parser.add_argument("--artifact", required=True, help="same relative path as in build_view.py")
    parser.add_argument("--expected-seal", required=True, help="base_sha256 from the successful build")
    parser.add_argument("--rounds", type=int, default=3, choices=range(3, 26))
    args = parser.parse_args()
    print(json.dumps(measure(args.base, args.artifact, args.expected_seal, args.rounds)))


if __name__ == "__main__":
    main()
