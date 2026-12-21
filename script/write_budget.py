"""Pace compressed writes across all slots in one background monitor."""
import math
import time


class WriteBudget:
    def __init__(self, mib_per_s, *, clock=time.monotonic, sleep=time.sleep):
        self.rate = mib_per_s * (1 << 20)
        if not math.isfinite(self.rate) or self.rate < 1:
            raise ValueError("write rate must be finite and at least one byte per second")
        self.chunk = int(min(65536, max(1, self.rate / 10)))
        self.clock = clock
        self.sleep = sleep
        self.deadline = clock()
        self.written = 0
        self.wait = 0.0

    def write(self, target, data):
        buf = memoryview(data)
        for pos in range(0, len(buf), self.chunk):
            piece = buf[pos:pos+self.chunk]
            now = self.clock()
            while now < self.deadline:
                self.sleep(self.deadline - now)
                after = self.clock()
                self.wait += after - now
                now = after
            # No accumulated credit after a long idle period.
            self.deadline = now + len(piece) / self.rate
            if target.write(piece) != len(piece):
                raise OSError("short archive write")
            self.written += len(piece)
        return len(buf)


class ArchiveWriter:
    """Coalesce tiny gzip records before charging bounded device writes."""
    def __init__(self, stream, budget):
        self.stream = stream
        self.budget = budget
        self.pending = bytearray()

    def write(self, data):
        size = len(data)
        buf = memoryview(data)
        while buf:
            take = min(len(buf), self.budget.chunk - len(self.pending))
            self.pending.extend(buf[:take])
            buf = buf[take:]
            if len(self.pending) == self.budget.chunk:
                self.flush()
        return size

    def flush(self):
        if self.pending:
            self.budget.write(self.stream, self.pending)
            self.pending.clear()
        self.stream.flush()
