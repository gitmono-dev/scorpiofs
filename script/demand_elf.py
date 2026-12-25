"""Narrow ELF checks for the Linux x86-64 Rust launcher experiment.

Only ordinary, unversioned function imports are projected. Never infer a Rust
type from ELF names. The pinned compiler builds both ends of the hook.
"""

import mmap
import re
import struct
import subprocess
from contextlib import contextmanager
from pathlib import Path


SYSTEM = frozenset(
    {
        "_Unwind_Resume",
        "memcmp",
        "memmove",
        "memset",
        "memcpy",
        "bcmp",
        "strlen",
        "__tls_get_addr",
        "bzero",
    }
)
# Implicit references from the pinned C startup objects, outside the two
# compiler objects and private hook. The real DSO must not intercept them.
STARTUP = frozenset(
    {
        "_ITM_deregisterTMCloneTable",
        "_ITM_registerTMCloneTable",
        "__libc_start_main",
        "__cxa_finalize",
        "__gmon_start__",
    }
)
NAME = re.compile(r"(?:_R[A-Za-z0-9_]+|rust_eh_personality)\Z")
SONAME = re.compile(r"lib[A-Za-z0-9_.-]+\.so\Z")


def need(test, message):
    if not test:
        raise ValueError(message)


def imports(objects, env):
    """Return names before a DSO participates in symbol resolution."""
    raw = subprocess.check_output(["/usr/bin/nm", "-P", "-g", "--", *objects], env=env, text=True)
    uses, defs = set(), set()
    for line in raw.splitlines():
        if line.endswith(":") or not line.strip():
            continue
        name, kind, *_ = line.split()
        if kind == "U":
            uses.add(name)
        elif kind in ("w", "v", "i"):
            raise ValueError("weak or indirect reference outside the experiment")
        else:
            defs.add(name)
    demand = uses - defs
    unexpected = [n for n in demand if not NAME.fullmatch(n) and n not in SYSTEM]
    need(not unexpected, "unsupported external names: " + str(unexpected[:3]))
    return sorted(demand)


def interface(directory, soname, names, env):
    """Create a temporary linker input. Never install it on a runtime path."""
    need(SONAME.fullmatch(soname), "unexpected SONAME")
    names = sorted(set(names) - SYSTEM)
    need(names and all(NAME.fullmatch(n) for n in names), "invalid function demand")
    src = ".text\n" + "".join(
        f".globl {n}\n.type {n}, @function\n{n}:\nud2\n.size {n}, .-{n}\n" for n in names
    )
    obj = directory / "symbols.o"
    stub = directory / "contract.ifso"
    subprocess.run(
        ["/usr/bin/as", "-o", obj, "-"], input=src.encode("ascii"), env=env, check=True
    )
    subprocess.run(
        ["/usr/bin/ld", "-shared", "-soname", soname, "-o", stub, obj], env=env, check=True
    )
    return stub


class Provider:
    """Look up a small union of demands via DT_GNU_HASH, without loading code."""

    def __init__(self, data):
        self.data = data
        need(data[:7] == b"\x7fELF\x02\x01\x01" and len(data) >= 64, "expected ELF64 LE")
        kind, arch, version, _, ph, _, _, _, entsize, count = struct.unpack_from(
            "<HHIQQQIHHH", data, 16
        )
        need(
            (kind, arch, version, entsize) == (3, 62, 1, 56) and 0 < count < 4096,
            "expected a Linux x86-64 shared object",
        )
        self.maps = []
        dynamic = []
        for i in range(count):
            t, flags, offset, va, _, size, *_ = struct.unpack_from(
                "<IIQQQQQQ", data, ph + entsize * i
            )
            if t in (1, 2):
                need(offset + size <= len(data), "invalid segment")
            if t == 1:
                self.maps.append((va, size, offset, flags))
            if t == 2:
                dynamic.append((offset, size))
        ((offset, size),) = dynamic
        tags = {}
        requires = []
        for i in range(offset, offset + size, 16):
            tag, val = struct.unpack_from("<QQ", data, i)
            if tag == 0:
                break
            if tag == 1:
                requires.append(val)
            if tag in (4, 5, 6, 10, 11, 14, 0x6FFFFEF5, 0x6FFFFFF0):
                need(tag not in tags, "duplicate dynamic tag")
                tags[tag] = val
            need(
                tag not in (16, 0x7FFFFFFD, 0x7FFFFFFF, 0x6FFFFFFC),
                "unsupported symbol version definition or forwarding",
            )
        else:
            raise ValueError("unterminated dynamic table")
        need(
            all(t in tags for t in (5, 6, 10, 14, 0x6FFFFEF5)) and tags.get(11) == 24,
            "incomplete dynamic table",
        )
        self.strings = self.ptr(tags[5], tags[10])
        self.end = self.strings + tags[10]
        self.soname = self.string(tags[14])
        self.requires = tuple(self.string(n) for n in requires)
        self.sym = tags[6]
        self.vers = tags.get(0x6FFFFFF0)
        self.gnu = tags[0x6FFFFEF5]
        n, start, bloom, _ = struct.unpack_from("<IIII", data, self.ptr(self.gnu, 16))
        need(n and bloom and start, "invalid GNU hash header")
        self.buckets = self.gnu + 16 + 8 * bloom
        self.n = n
        self.start = start
        self.chains = self.buckets + 4 * n
        self.ptr(self.buckets, 4 * n)

    def ptr(self, addr, length, mask=4):
        for base, size, offset, flags in self.maps:
            if addr >= base and addr + length <= base + size and flags & mask == mask:
                return offset + addr - base
        raise ValueError("unmapped dynamic input")

    def string(self, off):
        start = self.strings + off
        need(self.strings <= start < self.end, "invalid string index")
        end = self.data.find(b"\0", start, self.end)
        need(end >= start, "missing string terminator")
        return self.data[start:end].decode("ascii")

    def u32(self, addr):
        return struct.unpack_from("<I", self.data, self.ptr(addr, 4))[0]

    def contains_function(self, name):
        # GNU ELF symbol lookup: bucket and contiguous chain, ending at bit 0.
        h = 5381
        for c in name.encode("ascii"):
            h = (33 * h + c) & 0xFFFFFFFF
        idx = self.u32(self.buckets + 4 * (h % self.n))
        if not idx:
            return False
        need(idx >= self.start, "bad bucket")
        for _ in range(65536):
            v = self.u32(self.chains + 4 * (idx - self.start))
            if v >> 1 == h >> 1:
                start = self.ptr(self.sym + 24 * idx, 24)
                off, info, other, section, address, _ = struct.unpack_from(
                    "<IBBHQQ", self.data, start
                )
                if section and self.string(off) == name:
                    need(
                        info == 0x12 and other == 0 and section < 0xFF00,
                        "expected global default function: " + name,
                    )
                    if self.vers is not None:
                        value = struct.unpack_from(
                            "<H", self.data, self.ptr(self.vers + idx * 2, 2)
                        )[0]
                        need(value == 1, "unsupported versioned function: " + name)
                    self.ptr(address, 1, 5)
                    return True
            if v & 1:
                return False
            idx += 1
        raise ValueError("bad symbol chain")

    def check(self, soname, names):
        need(self.soname == soname and SONAME.fullmatch(soname), "wrong runtime library")
        for name in STARTUP:
            need(not self.contains_function(name), "unexpected startup binding: " + name)
        for name in sorted(set(names)):
            need(name in SYSTEM or NAME.fullmatch(name), "unsupported external")
            need(
                self.contains_function(name) == (name not in SYSTEM),
                "changed dynamic binding: " + name,
            )


@contextmanager
def provider(path):
    with Path(path).open("rb") as fp, mmap.mmap(fp.fileno(), 0, access=mmap.ACCESS_READ) as data:
        try:
            item = Provider(data)
        except struct.error as error:
            raise ValueError("malformed ELF input") from error
        yield item
