#!/usr/bin/env python3
"""Measure resident pages of distinct read-only libraries and a shared extent pack.

Each process maps one whole version, or maps its ordered list of spans.
This measures file-backed pages. It does not execute an ELF from a pack.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import mmap
from multiprocessing import get_context
import os
from pathlib import Path
import re
import tempfile

BLOCK = 256 << 10


def _reader(conn, path, spans, sha):
    with ExitStack() as stack, path.open("rb") as stream:
        actual = hashlib.sha256()
        for offset, size in spans:
            view = stack.enter_context(mmap.mmap(
                stream.fileno(), size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ, offset=offset))
            actual.update(view)
        if actual.hexdigest() != sha:
            raise ValueError("mapped library digest mismatch")
        conn.send(True)
        conn.recv()
        mem = dict(Rss=0, Pss=0, Private_Dirty=0, Shared_Dirty=0)
        selected = False
        with open("/proc/self/smaps") as info:
            for line in info:
                if re.match(r"[a-f0-9]+-", line):
                    selected = line.rstrip().endswith(" " + str(path))
                elif selected and (key := line.partition(":")[0]) in mem:
                    mem[key] += int(line.split()[1])
        if mem["Rss"] * 1024 < sum(size for _, size in spans):
            raise RuntimeError("insufficient memory to keep all pages resident")
        conn.send(mem)
        conn.recv()


def _measure(plans):
    ctx = get_context("fork")
    readers = []
    try:
        for args in plans:
            left, right = ctx.Pipe()
            process = ctx.Process(target=_reader, args=(right, *args))
            process.start()
            right.close()
            readers.append((process, left))
        for _, conn in readers:
            if not conn.poll(120) or conn.recv() is not True:
                raise RuntimeError("reader failed before measurement")
        for _, conn in readers:
            conn.send(True)
        samples = [conn.recv() for _, conn in readers]
        for process, conn in readers:
            conn.send(True)
            process.join(10)
            if process.exitcode != 0:
                raise RuntimeError("reader failed")
        return {k: sum(r[k] for r in samples) for k in samples[0]}
    finally:
        for process, conn in readers:
            conn.close()
            if process.is_alive():
                process.terminate()
            process.join()


def compare(files, scratch):
    page = mmap.PAGESIZE
    if BLOCK % page or not files or len(files) > 16:
        raise ValueError("expected 1 to 16 libraries and a page-aligned block size")
    direct, packed, locations, pages = [], [], {}, set()
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        pool = Path(temp).resolve() / "pool"
        with pool.open("xb") as out:
            for path in files:
                path = path.resolve(strict=True)
                logical = hashlib.sha256()
                spans = []
                with path.open("rb") as src:
                    while block := src.read(BLOCK):
                        logical.update(block)
                        for off in range(0, len(block), page):
                            pages.add(hashlib.sha256(block[off:off + page]).digest())
                        token = (len(block), hashlib.sha256(block).digest())
                        if token not in locations:
                            locations[token] = out.tell()
                            out.write(block)
                            out.write(bytes(-len(block) % page))
                        start = locations[token]
                        if spans and sum(spans[-1]) == start:
                            spans[-1][1] += len(block)
                        else:
                            spans.append([start, len(block)])
                if not spans:
                    raise ValueError("empty library")
                direct.append((path, [(0, path.stat().st_size)], logical.hexdigest()))
                packed.append((pool, spans, logical.hexdigest()))
        pool.chmod(0o400)
        return dict(block=BLOCK, page=page, unique_pages=len(pages),
                    bytes=pool.stat().st_size, spans=sum(len(p[1]) for p in packed),
                    versions=len(files), direct_kib=_measure(direct),
                    mapped_kib=_measure(packed), digests=[p[2] for p in direct])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--scratch", type=Path, required=True)
    cli.add_argument("files", type=Path, nargs="+")
    args = cli.parse_args()
    print(json.dumps(compare(args.files, args.scratch)))
