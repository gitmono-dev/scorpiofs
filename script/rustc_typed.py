"""Compiler-assisted constant separation for a small, closed class of Rust hooks.

The pinned rustc supplies each integer type and
source range. No source is generalized until rustc accepts the complete
original. Admitting a shape and deciding to cache it are separate steps.
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess as sp
import tempfile

import build_action as ac
from stage1_hook import SIGNATURE, sources

# Deliberately conservative. No attributes, cross-module references, unsafe,
# compile-time expressions, include!, control-flow labels, custom traits,
# signed arithmetic, indexing, nested items, string escapes or raw syntax.
TOKEN = re.compile(
    r'\s+|"(?:[ -!#-\[\]-~])*"|[A-Za-z_][A-Za-z_0-9]*|[0-9]+(?:u32)?|'
    r"::|\.\.|!=|==|\^=|[.=;(){}?,^&!]"
)
REJECT = frozenset(
    """
    self super Self crate impl type unsafe trait macro macro_rules mod use extern fn
    enum struct match if_let const static union move ref dyn mut_ref where inout async
    await as pub let_else break loop while continue yield return_fn
""".split()
)
# A literal passed by reference may be promoted. This subset has only
# integer bit-and, no references, patterns, closures, or constant contexts.
CALLS = frozenset(
    """
    std::env::args_os std::ffi::OsStr::new Some if for
""".split()
)
METHODS = frozenset(
    """
    nth wrapping_add wrapping_sub wrapping_mul rotate_left rotate_right
    count_ones count_zeros leading_zeros trailing_zeros swap_bytes reverse_bits
""".split()
)
PRINT = re.compile(r'println!\("([a-zA-Z0-9:/ ._@~=-]{1,96})\{\}",\s*([a-zA-Z_]\w*)\);')
INT = re.compile(
    r"kind: Literal \{\s+lit: Spanned \{\s+node: Int\(\s+Pu128\(\s+(\d+),\s+\),\s+"
    r"(?:Unsuffixed|Unsigned\(\s+u32,\s+\)),\s+\),\s+span: witness\.rs:(\d+):(\d+): (\d+):(\d+) \(#0\),"
    r"\s+\},\s+neg: false,\s+\},\s+ty: u32,\s+temp_scope_id: \d+,\s+"
    r"span: witness\.rs:\2:\3: \4:\5 \(#0\),"
)
OWNER = re.compile(r"^DefId\(0:\d+ ~ witness\[\w+\]::m(\d+)::scorpio_private\):$", re.M)
MAX_COUNT = 32
MAX_BODY = 4096
MAX_BYTES = 512
CONTRACT = "typed-words-v1"
SYMBOL = "__scorpio_ro_inputs"


@dataclass(frozen=True)
class Family:
    source: str
    data: bytes
    words: int
    strings: int

    @property
    def signature(self):
        return ac.key([CONTRACT, self.source, len(self.data)])


def eligible(text):
    if (
        not text
        or len(text) > MAX_BODY
        or not text.isascii()
        or any(c in text for c in "\r\t\0")
    ):
        return False
    if "&&" in text or "if let" in text or 'r"' in text:
        return False
    no_print = PRINT.sub(" ", text)
    toks = TOKEN.findall(no_print)
    if "".join(toks) != no_print:
        return False
    words = [s for s in toks if not s.isspace()]
    depth = 0
    for i, token in enumerate(words):
        before = words[i - 1] if i else ""
        after = words[i + 1] if i + 1 < len(words) else ""
        if token in REJECT or token.startswith("__") or token in ("!", "println"):
            return False
        if token == "{":
            depth += 1
        if token == "}":
            depth -= 1
            if depth < 0:
                return False
        if token in {"let", "for"}:
            if before in {"if", "while"} or not after.isidentifier():
                return False
            name = i + 1 + (after == "mut")
            if name + 1 >= len(words) or words[name + 1] != ("=" if token == "let" else "in"):
                return False
        if token.startswith('"') and not (
            before == "(" and i > 1 and words[i - 2] == "new" and after == ")"
        ):
            return False
        if token == "&" and before != ")":
            return False
        if token == "::" and before not in {
            "std",
            "env",
            "ffi",
            "process",
            "ExitCode",
            "OsStr",
        }:
            return False
        if token == "." and after not in METHODS:
            return False
        if token == "(" and before.isidentifier():
            if before in {"if", "for", "return", "in", "Some"}:
                continue
            if i >= 2 and words[i - 2] == "." and before in METHODS:
                continue
            path = before
            pos = i - 1
            while pos >= 2 and words[pos - 1] == "::":
                path = words[pos - 2] + "::" + path
                pos -= 2
            if path not in CALLS:
                return False
    return depth == 0


def _typed(raw, spans):
    owners = list(OWNER.finditer(raw))
    if [int(m[1]) for m in owners] != list(range(len(spans))):
        return {}
    result = {}
    for i, section in enumerate(owners):
        text, first = spans[i]
        rows = text.split("\n")
        ends = owners[i + 1].start() if i + 1 < len(owners) else len(raw)
        body = raw[section.end() : ends]
        if "fn() -> std::option::Option<std::process::ExitCode>" not in body:
            continue
        edits = []
        for match in INT.finditer(body):
            val, row, lo, last, hi = map(int, match.groups())
            if row != last or not (first <= row < first + len(rows)) or not 0 <= val < 2**32:
                raise ValueError("literal is not local to this function")
            line = rows[row - first]
            token = line[lo - 1 : hi - 1]
            if token not in (str(val), str(val) + "u32") or not 1 <= lo < hi <= len(line) + 1:
                raise ValueError("unexpected compiler literal")
            offset = sum(len(s) + 1 for s in rows[: row - first])
            edits.append((offset + lo - 1, offset + hi - 1, val))
        if edits:
            result[i] = specialize(text, edits)
    return result


def specialize(text, edits):
    """Turn runtime u32 operands and one plain Display prefix into typed data."""
    if not eligible(text):
        raise ValueError("out of profile")
    fields = bytearray()
    substitutions = []
    for start, end, value in sorted(edits):
        if (
            not 0 <= start < end <= len(text)
            or not 0 <= value < 2**32
            or text[start:end] not in (str(value), str(value) + "u32")
        ):
            raise ValueError("bad typed span")
        # A byte array has alignment one. The companion object is immutable.
        base = len(fields)
        fields.extend(value.to_bytes(4, "little"))
        substitutions.append((start, end, f"__scorpio_word({base})"))
    strings = 0
    for m in PRINT.finditer(text):
        prefix, arg = m.groups()
        if not arg.isidentifier() or arg.startswith("__"):
            raise ValueError("unexpected print argument")
        start = len(fields)
        fields.extend(prefix.encode("ascii"))
        # The prefix contains no format directives or escapes.
        expr = f"::std::str::from_utf8(&__scorpio_data()[{start}..{len(fields)}]).unwrap()"
        substitutions.append((m.start(), m.end(), 'println!("{}{}",' + expr + "," + arg + ");"))
        strings += 1
    if not 0 < len(fields) <= MAX_BYTES or not edits:
        raise ValueError("excessive or missing data")
    a = 0
    parts = []
    for start, end, replacement in sorted(substitutions):
        if start < a:
            raise ValueError("overlapping compiler spans")
        parts.extend((text[a:start], replacement))
        a = end
    body = "".join(parts) + text[a:]
    private = sources("    rustc_driver::main()", body)[2]
    size = len(fields)
    helpers = f"""
unsafe extern "C" {{static {SYMBOL}: [u8; {size}];}}
fn __scorpio_data() -> &'static [u8; {size}] {{
    // SAFETY: supplied by the driver as a local read-only aligned byte array.
    unsafe {{ &{SYMBOL} }}
}}
fn __scorpio_word(n:usize) -> u32 {{
    let b=__scorpio_data();
    u32::from_le_bytes([b[n],b[n+1],b[n+2],b[n+3]])
}}
"""
    return Family(private + helpers, bytes(fields), len(edits), strings)


def diagnose(cfg, env, bodies, work):
    """Metadata and typed IR passes for eligible members of one trusted frozen scope.

    Missing witnesses mean ordinary compiler actions. Never interpret a
    rejected program as a hit. No persistent combined source or THIR dump.
    """
    picked = [(i, text) for i, text in enumerate(bodies) if eligible(text)]
    if not 1 <= len(picked) <= MAX_COUNT:
        return {}, 0
    with tempfile.TemporaryDirectory(dir=work) as folder:
        return _analyze(cfg, env, picked, Path(folder))


def _analyze(cfg, env, picked, work):
    rows = []
    spans = []
    for i, (_, text) in enumerate(picked):
        rows.extend([f"mod m{i} {{", SIGNATURE + " {"])
        spans.append((text, len(rows) + 1))
        rows.extend(text.split("\n"))
        rows.extend(["}", "}"])
    path = work / "witness.rs"
    started = 0
    try:
        with path.open("x") as f:
            f.write("\n".join(rows) + "\n")
        args = [
            cfg["rustc"],
            "--edition=2024",
            "--crate-name",
            "witness",
            "--crate-type=lib",
            "--target",
            cfg["target"],
            "--sysroot",
            cfg["sysroot"],
            "-Cdebug-assertions=off",
            "-Ztls-model=initial-exec",
            "-Adead_code",
            "-Zunpretty=thir-flat",
            path.name,
        ]
        # The diagnostic printer alone need not run borrow checking.
        # Require an ordinary metadata build, with its own dependency file,
        # before trusting source ranges. No grouped diagnostics are published.
        started += 1
        check = sp.run(
            [*args[:-2], "--emit=metadata,dep-info", path.name],
            cwd=work,
            env=env,
            capture_output=True,
        )
        if check.returncode or check.stderr:
            return {}, 1
        lines = (path.parent / "witness.d").read_text().splitlines()
        if set(lines) - {""} != {
            "witness.d: witness.rs",
            "libwitness.rmeta: witness.rs",
            "witness.rs:",
        }:
            return {}, 1
        started += 1
        run = sp.run(args, cwd=work, env=env, capture_output=True)
        if run.returncode:
            return {}, 2
        typed = _typed(run.stdout.decode("utf8"), spans)
        return {picked[k][0]: v for k, v in typed.items()}, 2
    except (ValueError, OSError):
        return {}, started


def choose(families, known, minimum=2):
    """Join observed peers or reuse a previously committed exact family."""
    freq = Counter(f.signature for f in families.values())
    return {
        i: f
        for i, f in families.items()
        if freq[f.signature] >= minimum or f.signature in known
    }


def sketch(text):
    """Lossy scheduling hint. It is never a code or link identity."""
    if not eligible(text):
        return None
    value = PRINT.sub(lambda m: f"@{len(m[1])}_{m[2]};", text)
    # These might not even be u32. An encounter can justify a paid
    # compiler probe. It cannot authorize a substitution or a cache hit.
    return ac.key(["probe-v1", re.sub(r"\b[0-9]+(u32)?\b", "#", value)])
