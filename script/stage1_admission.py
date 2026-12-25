"""Predict admission from already completed batches. No edits from the future."""

from dataclasses import dataclass, field
from statistics import median


@dataclass
class Admission:
    known: list = field(default_factory=list)
    losses: int = 0
    pause: int = 0
    typical_ns: int = 0
    sketches: list = field(default_factory=list)
    promising: bool = False

    def decision(self):
        return dict(
            analyze=self.pause == 0,
            known=self.known[:],
            sketches=self.sketches[:],
            wake=not self.promising,
        )

    def update(self, event):
        # A miss may affect future scheduling, never the proof of eligibility.
        previous = self.promising
        self.promising = event.get("promising", False)
        for s in event.get("sketches", ()):
            if s in self.sketches:
                self.sketches.remove(s)
            self.sketches.append(s)
        self.sketches = self.sketches[-64:]
        if self.promising and not previous:
            # New phase. Allow an acquisition batch followed by a hit batch.
            self.pause = self.losses = 0
        if self.pause:
            self.pause -= 1
            return "paused"
        for family in event["seen"]:
            if family in self.known:
                self.known.remove(family)
            self.known.append(family)
        self.known = self.known[-64:]
        if event["compile_ns"]:
            sample = int(median(event["compile_ns"]))
            self.typical_ns = (3 * self.typical_ns + sample) // 4 if self.typical_ns else sample
        # Expected compiler-worker time. Wall-clock gain is measured separately.
        avoided = event["avoided"]
        if event["admitted"] and avoided * self.typical_ns > event["analysis_ns"]:
            self.losses = 0
            return "admit"
        self.losses = min(self.losses + 1, 5)
        if self.losses > 1:
            self.pause = min(8, 1 << (self.losses - 1))
        return "backoff"
