"""Guest and process counters for the secondary, instrumented layout comparison.

Snapshots are taken only at the same five sync barriers as the block-device
samples. File-refault events count pages and can repeat. They are neither
unique cache misses nor bytes transferred by a specific process.
"""

import os
from pathlib import Path

from stage1_checkout import check

COUNTERS = (
    "workingset_refault_file",
    "workingset_activate_file",
    "pgmajfault",
    "pgscan_file",
    "pgsteal_file",
    "pgscan_direct",
    "pswpin",
    "pswpout",
)
LEVELS = ("nr_file_pages", "nr_anon_pages", "nr_shmem")
IO = ("rchar", "wchar", "read_bytes", "write_bytes", "cancelled_write_bytes")
STEPS = ("begin", "import", "worktrees", "commands", "persist")


def select(path, names):
    values = {}
    for line in path.read_text().splitlines():
        name, value = line.split()
        key = name.removesuffix(":")
        if key in names:
            check(key not in values, "duplicate counter")
            values[key] = int(value)
    check(set(values) == set(names), "missing kernel counters")
    return values


def diff(before, after):
    check(set(before) == set(after), "counter key mismatch")
    values = {k: after[k] - x for k, x in before.items()}
    check(min(values.values()) >= 0, "counter reset")
    return values


class Pressure:
    def __init__(self, vmstat=Path("/proc/vmstat")):
        self.vmstat = vmstat
        self.page_size = os.sysconf("SC_PAGE_SIZE")
        self.marks = {}

    def capture(self, name, services):
        check(name == STEPS[len(self.marks)], "out-of-order pressure sample")
        state = select(self.vmstat, COUNTERS + LEVELS)
        # The CLI may start and stop a daemon on import. Only the long-lived
        # service identified after all 16 mounts is compared during commands.
        daemons = {}
        if name in ("worktrees", "commands", "persist"):
            for kind, path in services.items():
                check(path.is_dir() and path.name.isdigit(), "missing service")
                # A separately launched FUSE daemon can be visible to the
                # caller yet deny procfs I/O. Preserve device/vmstat samples
                # and label that service unavailable. Do not elevate access.
                try:
                    io = select(path / "io", IO)
                except PermissionError:
                    io = None
                daemons[kind] = dict(pid=int(path.name), io=io)
        self.marks[name] = dict(
            counters={k: state[k] for k in COUNTERS},
            pages={k: state[k] for k in LEVELS},
            services=daemons,
        )

    def finish(self):
        check(tuple(self.marks) == STEPS, "incomplete pressure samples")
        intervals = {}
        for earlier, later in [*zip(STEPS, STEPS[1:]), ("begin", "persist")]:
            first, last = self.marks[earlier], self.marks[later]
            services = {}
            if earlier in ("worktrees", "commands"):
                check(first["services"].keys() == last["services"].keys(), "changed services")
                for name, old in first["services"].items():
                    new = last["services"][name]
                    check(old["pid"] == new["pid"], "changed service")
                    services[name] = (
                        diff(old["io"], new["io"])
                        if old["io"] is not None and new["io"] is not None
                        else None
                    )
            key = "total" if earlier == "begin" and later == "persist" else later
            intervals[key] = dict(
                guest=diff(first["counters"], last["counters"]),
                services=services,
            )
        return dict(
            page_size=self.page_size,
            levels={name: v["pages"] for name, v in self.marks.items()},
            phases=intervals,
        )
