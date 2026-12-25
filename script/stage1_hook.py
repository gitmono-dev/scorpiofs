"""Explicit opt-in boundary for one Linux bootstrap profile.

Use the same rustc, target and sysroot on both sides. There is no stable Rust
ABI claim. The trusted caller supplies a dependency-free, self-contained body.
"""

from textwrap import indent

SIGNATURE = "fn scorpio_private() -> Option<std::process::ExitCode>"
ENTRY = "    rustc_driver::main()"
ABI_VERSION = "private-return-v1"


def sources(clean, body):
    # Only materialize a boundary explicitly declared by the owner. Do not
    # infer independence of existing Rust from symbols, regexes or function names.
    if clean.count(ENTRY) != 1 or "scorpio_private" in clean:
        raise ValueError("not a supported stage1 launcher")
    hook = "    if let Some(status) = scorpio_private() { return status; }\n"
    full = clean.replace(ENTRY, hook + ENTRY)
    code = SIGNATURE + " {\n" + indent(body, "    ") + "\n}\n"
    bridge = clean.replace(
        ENTRY, hook.replace("scorpio_private()", "(unsafe { scorpio_private() })") + ENTRY
    )
    bridge += '\nunsafe extern "Rust" { ' + SIGNATURE + "; }\n"
    return full + "\n" + code, bridge, "#[unsafe(no_mangle)]\npub " + code


def workload(member, revision):
    """Private Rust with four different control flows, constants and runtime checks."""
    if not 0 <= member < 16 or not 0 <= revision <= 20:
        raise ValueError("unknown edit")
    tag = f"scorpio-{member:02d}-r{revision:02d}"
    variant = (member + revision) % 4
    k = (member + 1) * 503 + revision * 53
    shift = (member + revision) % 15 + 1
    count = 5 + (3 * member + revision) % 13
    snippets = [
        f"value=value.wrapping_mul({2 * k + 1}).wrapping_add(i);",
        f"value=value.rotate_left({shift}) ^ i.wrapping_mul({k});",
        f"if (value ^ i) & 1 == 0 {{ value=value.wrapping_add({k}); }} else {{ value^=i; }}",
        f"value=value.wrapping_add(i ^ {k}).rotate_right({shift});",
    ]
    body = f"""let arg=std::env::args_os().nth(1)?;
if arg != std::ffi::OsStr::new("--scorpio-workspace") {{
    return None;
}}
let mut value={k}u32;
for i in 0..{count}u32 {{
    {snippets[variant]}
}}
println!("{tag} {{}}",value);
Some(std::process::ExitCode::SUCCESS)"""
    value = k
    for i in range(count):
        mask = 2**32 - 1
        if variant == 0:
            value = (value * (2 * k + 1) + i) & mask
        elif variant == 1:
            value = ((value << shift | value >> (32 - shift)) ^ (i * k)) & mask
        elif variant == 2:
            value = (value + k) & mask if (value ^ i) & 1 == 0 else value ^ i
        else:
            value = (value + (i ^ k)) & mask
            value = (value >> shift | value << (32 - shift)) & mask
    return body, f"{tag} {value}\n"
