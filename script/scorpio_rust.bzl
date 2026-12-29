"""Local Buck2 rules for Rust crates with fully declared source and rlib inputs.

For trusted, hermetic rustc invocations. Build scripts, proc macros and native
link inputs require a separate adapter. Pin the complete sysroot and linker
in the platform identifier. One crate name per dependency closure.
"""

_RustLib = provider(fields = ["crate", "closure", "tool"])

def _library_input(name):
    return "scorpio_deps/lib" + name + ".rlib"

def _compile(ctx):
    crate = ctx.attrs.crate
    if not crate or ctx.attrs.entry not in ctx.attrs.srcs:
        fail("declare the crate root in srcs")
    if not ctx.attrs.cache or not ctx.attrs.platform or not ctx.attrs.scope:
        fail("a private cache, scope and toolchain platform are required")
    args = [
        ctx.attrs.entry,
        "--crate-name", crate,
        "--crate-type", ctx.attrs.kind,
        "--edition", ctx.attrs.edition,
        "--remap-path-prefix={work}=/scorpio/" + crate,
        "-Cdebuginfo=0",
        "-o", "out",
    ]
    for feature in sorted(ctx.attrs.features):
        args.extend(["--cfg", "feature=\"" + feature + "\""])
    inputs = dict(ctx.attrs.srcs)
    for path in inputs:
        if path.startswith("scorpio_deps/"):
            fail("reserved Rust dependency directory")
    closure = {}
    direct = {}
    for target in ctx.attrs.deps:
        dep = target[_RustLib]
        if dep.tool != ctx.attrs.rustc:
            fail("incompatible rustc tools")
        if dep.crate in direct:
            fail("duplicate direct dependency " + dep.crate)
        direct[dep.crate] = True
        for name, artifact in dep.closure.items():
            if name in closure and closure[name] != artifact:
                fail("conflicting Rust artifacts for " + name)
            closure[name] = artifact
    if crate in closure:
        fail("a dependency shadows the current crate")
    if direct:
        args.extend(["-L", "dependency=scorpio_deps"])
    for name in sorted(direct.keys()):
        args.extend(["--extern", name + "=" + _library_input(name)])
    for name in sorted(closure.keys()):
        inputs[_library_input(name)] = closure[name]

    filename = "lib" + crate + ".rlib" if ctx.attrs.kind == "rlib" else crate
    out = ctx.actions.declare_output(filename)
    receipt = ctx.actions.declare_output("action.json")
    cmd = cmd_args("/usr/bin/python3", "-I", "-B", ctx.attrs.runner,
                   "--tool", ctx.attrs.rustc, "--output", out.as_output(),
                   "--receipt", receipt.as_output(), "--cache", ctx.attrs.cache,
                   "--scope", (ctx.attrs.scope + "/" + str(ctx.label.raw_target()) if ctx.attrs.kind == "bin" else ctx.attrs.scope), "--platform", ctx.attrs.platform)
    for name in sorted(inputs.keys()):
        cmd.add("--input", name, inputs[name])
    for name in sorted(ctx.attrs.env.keys()):
        cmd.add("--env", name, ctx.attrs.env[name])
    cmd.add("--", args)
    ctx.actions.run(cmd, category = "scorpio_crate", local_only = True)
    providers = [DefaultInfo(default_output = out, other_outputs = [receipt],
                             sub_targets = {"receipt": [DefaultInfo(default_output = receipt)]})]
    if ctx.attrs.kind == "rlib":
        closure[crate] = out
        providers.append(_RustLib(crate = crate, closure = closure, tool = ctx.attrs.rustc))
    return providers

_crate = rule(impl = _compile, attrs = {
    "cache": attrs.string(),
    "crate": attrs.string(),
    "deps": attrs.list(attrs.dep(providers = [_RustLib])),
    "edition": attrs.enum(["2018", "2021", "2024"]),
    "entry": attrs.string(),
    "env": attrs.dict(attrs.string(), attrs.string()),
    "features": attrs.list(attrs.string()),
    "kind": attrs.enum(["rlib", "bin"]),
    "platform": attrs.string(),
    "runner": attrs.source(),
    "rustc": attrs.string(),
    "scope": attrs.string(),
    "srcs": attrs.dict(attrs.string(), attrs.source()),
})

def scorpio_rust_crate(name, crate, srcs, rustc, entry = "src/lib.rs", kind = "rlib",
                       edition = "2024", deps = [], features = [], env = {},
                       runner = "build_action.py", **kwargs):
    """Use the same scope for immutable libraries; isolate private bins by target."""
    scope = read_root_config("scorpio", "scope", "")
    _crate(
        name = name, crate = crate, srcs = srcs, rustc = rustc, entry = entry, kind = kind,
        edition = edition, deps = deps, features = features, env = env, runner = runner,
        cache = read_root_config("scorpio", "cache", ""),
        scope = scope, platform = read_root_config("scorpio", "platform", ""),
        **kwargs
    )
