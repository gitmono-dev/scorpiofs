"""Memory signals for one Linux build pool. No system settings are changed."""
import os
from pathlib import Path


def host_used():
    fields = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, value = line.split(":", 1)
        if name in ("MemTotal", "MemAvailable"):
            fields[name] = int(value.split()[0])
    return 100 * (1 - fields["MemAvailable"] / fields["MemTotal"])


def group_used(root=Path("/sys/fs/cgroup"), membership=Path("/proc/self/cgroup")):
    """Respect finite high/max limits at every visible cgroup v2 ancestor."""
    path = next((x[3:] for x in membership.read_text().splitlines() if x.startswith("0::")), None)
    if path is None or ".." in Path(path).parts:
        return None
    here = root / path.lstrip("/")
    used = None
    while True:
        limits = []
        for key in ("memory.high", "memory.max"):
            try:
                value = (here / key).read_text().strip()
            except FileNotFoundError:
                continue
            if value != "max":
                limits.append(int(value))
        if limits:
            current = int((here / "memory.current").read_text())
            # Inactive file cache is generally reclaimable. tmpfs belongs to
            # shmem and is charged even when a build is not running.
            fields = dict(row.split() for row in (here / "memory.stat").read_text().splitlines())
            reclaim = int(fields.get("inactive_file", 0))
            pct = 100 * max(0, current - reclaim) / max(1, min(limits))
            used = max(used or 0, pct)
        if here == root:
            return used
        here = here.parent


def sample(root):
    fs = os.statvfs(root)
    pool = 100 * (fs.f_blocks - fs.f_bavail) / fs.f_blocks if fs.f_blocks else None
    return dict(host=host_used(), cgroup=group_used(), pool=pool)


class Pressure:
    def __init__(self, args):
        self.active = False
        self.memory = args.memory_low_percent, args.memory_high_percent
        self.pool = args.pool_low_percent, args.pool_high_percent
        for lo, hi in (self.memory, self.pool):
            if not 0 < lo < hi <= 100:
                raise ValueError("expected 0 < low < high <= 100")

    def update(self, values):
        # Keep draining until *all* measured resources are at/below low.
        def tripped(name, value):
            low, high = self.pool if name == "pool" else self.memory
            return value > low if self.active else value >= high

        self.active = any(tripped(k, v) for k, v in values.items() if v is not None)
        return self.active
