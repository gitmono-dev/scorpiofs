"""Overlap read-only compiler inventory work with a disjoint Buck2 phase.

An inotify event is only a wake-up. We always compare the candidate
observation to the finalized Cargo log, and finish synchronously on a miss.
"""

import ctypes
import json
import os
import select
import struct
import time

from stage1_window import require

CLOSE_WRITE = 0x00000008
OVERFLOW = 0x00004000
HEADER = struct.Struct("iIII")


def driver_events(chunk):
    pos = 0
    while pos + HEADER.size <= len(chunk):
        _, mask, _, length = HEADER.unpack_from(chunk, pos)
        pos += HEADER.size
        name = chunk[pos : pos + length].rstrip(b"\0")
        pos += length
        if mask & OVERFLOW or pos > len(chunk):
            return
        if mask & CLOSE_WRITE and name.isdigit():
            yield name.decode("ascii")


def metadata(path):
    try:
        with path.open("rb") as f:
            if json.loads(f.readline()) != {"runner": "driver"}:
                return None
            dirty = []
            fresh = []
            for line in f:
                obj = json.loads(line)
                if obj.get("reason") == "compiler-artifact":
                    (fresh if obj["fresh"] else dirty).append(obj["target"]["name"])
    except (KeyError, ValueError, TypeError, OSError):
        return None
    return (dirty, fresh) if "rustc_driver" in dirty + fresh else None


class Observation:
    def __init__(self, logs, index, pool):
        self.logs = logs
        self.index = index
        self.pool = pool
        self.future = None
        self.complete = None
        self.elapsed = 0

    def __enter__(self):
        lib = ctypes.CDLL(None)
        self.fd = lib.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            return self
        try:
            if lib.inotify_add_watch(self.fd, os.fsencode(self.logs), CLOSE_WRITE) < 0:
                os.close(self.fd)
                return self
            self.stop, self.close = os.pipe2(os.O_CLOEXEC)
            try:
                self.future = self.pool.submit(self._await)
            except BaseException:
                os.close(self.stop)
                os.close(self.close)
                raise
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def _await(self):
        while True:
            active, _, _ = select.select([self.stop, self.fd], [], [])
            if self.stop in active:
                return None
            for name in driver_events(os.read(self.fd, 65536)):
                row = metadata(self.logs / name)
                if row is not None:
                    begin = time.monotonic_ns()
                    early = self.index.finish(*row, True)
                    self.elapsed = time.monotonic_ns() - begin
                    return row, early

    def __exit__(self, *args):
        if self.future is None:
            return
        os.close(self.close)
        try:
            self.complete = self.future.result()
        finally:
            os.close(self.stop)
            os.close(self.fd)

    def finish(self, dirty, fresh, executed):
        if self.complete is None:
            return self.index.finish(dirty, fresh, executed)
        (seen, ok), result = self.complete
        require(
            executed and sorted(seen) == sorted(dirty) and sorted(ok) == sorted(fresh),
            "Cargo observations diverged",
        )
        return result
