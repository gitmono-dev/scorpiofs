"""Bind a compiler-checked byte array in an explicitly declared linker section.

Only for this trusted, pinned ELF pipeline. The input to bind() is a local
linker product of this rule. It never modifies a cache object or disk image.
"""

from pathlib import Path
import struct
import subprocess as sp

from demand_elf import need
from rustc_typed import MAX_BYTES, SYMBOL

SECTION = b".scorpio.inputs"


def companion(folder, data, env):
    """Dedicated constant data object, with no user-supplied assembly."""
    need(type(data) is bytes and 0 < len(data) <= MAX_BYTES, "unexpected input length")
    rows = [
        '.section .scorpio.inputs,"a",@progbits',
        f".globl {SYMBOL}",
        f".hidden {SYMBOL}",
        f".type {SYMBOL},@object",
        SYMBOL + ":",
        ".byte " + ",".join(str(b) for b in data),
        f".size {SYMBOL}, .-{SYMBOL}",
        '.section .note.GNU-stack,"",@progbits',
        "",
    ]
    path = Path(folder) / "inputs.o"
    sp.run(
        ["/usr/bin/as", "-o", path, "-"],
        input="\n".join(rows).encode("ascii"),
        env=env,
        check=True,
    )
    return path


def layout(image, length):
    """Require exactly one plain data section in one R-- mapping."""
    need(
        0 < length <= MAX_BYTES and len(image) >= 64 and image[:7] == b"\x7fELF\x02\x01\x01",
        "expected little-endian ELF64",
    )
    kind, arch, ver, entry, ph, sh, _, eh, ps, np, ss, ns, si = struct.unpack_from(
        "<HHIQQQIHHHHHH", image, 16
    )
    need(
        (kind, arch, ver, eh, ps, ss) == (3, 62, 1, 64, 56, 64)
        and entry
        and 0 < np < 256
        and 0 < si < ns < 4096
        and ph >= eh
        and ph + np * ps <= len(image)
        and sh >= eh
        and sh + ns * ss <= len(image),
        "unsupported link layout",
    )
    sections = [struct.unpack_from("<IIQQQQIIQQ", image, sh + i * ss) for i in range(ns)]
    _, kind, _, _, base, size, *_ = sections[si]
    need(kind == 3 and base + size <= len(image), "section names")
    names = []
    for idx, *_ in sections:
        need(idx < size, "invalid section name")
        end = image.find(b"\x00", base + idx, base + size)
        need(end >= 0, "invalid string")
        names.append(image[base + idx : end])
    need(
        names.count(SECTION) == 1 and b".note.gnu.build-id" not in names,
        "missing or ambiguous link data",
    )
    i = names.index(SECTION)
    _, kind, flags, addr, pos, n, link, info, align, entsz = sections[i]
    need(
        (kind, flags, n, link, info, align, entsz) == (1, 2, length, 0, 0, 1, 0)
        and pos >= ph + np * ps
        and pos + n <= sh
        and addr,
        "unexpected literal section",
    )
    mappings = 0
    for k in range(np):
        kind, flags, off, va, _, filesz, memsz, _ = struct.unpack_from(
            "<IIQQQQQQ", image, ph + k * ps
        )
        if off >= pos + n or off + filesz <= pos:
            continue
        need(
            kind == 1
            and flags == 4
            and off <= pos
            and off + filesz >= pos + n
            and addr == va + (pos - off)
            and memsz >= filesz,
            "nonconstant mapping",
        )
        mappings += 1
    need(mappings == 1, "unmapped constant")
    for j, (_, kind, flags, va, off, size, _, info, _, _) in enumerate(sections):
        if j == i or not size:
            continue
        need(kind == 8 or off >= pos + n or off + size <= pos, "overlapping sections")
        need(not (flags & 2) or va >= addr + n or va + size <= addr, "overlapping addresses")
        if kind in (4, 9):
            need(info != i, "relocatable constant")
    return pos


def bind(image, payload, *, expected):
    """Materialize a fresh member without ever sharing a mutable file."""
    offset = layout(image, len(payload))
    end = offset + len(payload)
    need(image[offset:end] == expected, "wrong template payload")
    return image[:offset] + payload + image[end:]
