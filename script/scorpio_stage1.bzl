"""Buck2 actions for one sealed stage1 driver and isolated rustc launchers."""

_Unit = provider(fields = ["key"])

def _unit_impl(ctx):
    # Verify that the edges Buck actually resolved match the controller's
    # ordered keys. Never infer compatibility from the Cargo package name.
    actual = [d[_Unit].key for d in ctx.attrs.deps]
    if actual != ctx.attrs.pins:
        fail("Cargo dependency key mismatch")
    return [DefaultInfo(), _Unit(key = ctx.attrs.key)]

_unit = rule(impl = _unit_impl, attrs = {
    "deps": attrs.list(attrs.dep(providers = [_Unit])),
    "key": attrs.string(),
    "pins": attrs.list(attrs.string()),
})

# The analysis key in _Unit remains a provenance check. It is deliberately
# absent from a public rustc command: only the crate's own input key and
# the actual upstream metadata bytes may invalidate the compiler action.
_Public = provider(fields = ["metadata", "archive"])

def _compile_public(ctx):
    stem = ctx.attrs.stem
    archive = ctx.actions.declare_output("lib" + stem + ".rlib", has_content_based_path = False)
    metadata = ctx.actions.declare_output("lib" + stem + ".rmeta", has_content_based_path = False)
    depfile = ctx.actions.declare_output(stem + ".d", has_content_based_path = False)
    command = cmd_args("/usr/bin/python3", "-I", "-B", ctx.attrs.runner,
                       ctx.attrs.profile, ctx.attrs.source_key, ctx.attrs.plan,
                       archive.as_output(), metadata.as_output(), depfile.as_output())
    command.add([dep[_Public].metadata for dep in ctx.attrs.deps])
    command.add(cmd_args(hidden = ctx.attrs.modules))
    ctx.actions.run(command, category = "scorpio_public_rustc", identifier = ctx.attrs.crate,
                    local_only = True, weight = 3)
    return [
        DefaultInfo(default_output = archive),
        _Public(metadata = metadata, archive = archive),
    ]

_public = rule(impl = _compile_public, attrs = {
    "crate": attrs.string(),
    "deps": attrs.list(attrs.dep(providers = [_Public])),
    "modules": attrs.list(attrs.source()),
    "plan": attrs.source(),
    "profile": attrs.string(),
    "runner": attrs.source(),
    "source_key": attrs.string(),
    "stem": attrs.string(),
})

Stage1Driver = provider(fields = ["lib", "receipt", "key", "imports", "sidecars"])

def _driver_impl(ctx):
    key = ctx.attrs.root[_Unit].key
    # Opt-in for a private, disposable Buck2 isolation directory. The receipt
    # and library still flow as declared inputs and each action is local.
    if ctx.attrs.live:
        lib = ctx.actions.declare_output(ctx.attrs.library, has_content_based_path = False)
        receipt = ctx.actions.declare_output("driver.json", has_content_based_path = False)
    else:
        lib = ctx.actions.declare_output(ctx.attrs.library)
        receipt = ctx.actions.declare_output("driver.json")
    cmd = cmd_args("/usr/bin/python3", "-I", "-B", ctx.attrs.runner, "driver",
                   ctx.attrs.plan, key, lib.as_output(), receipt.as_output())
    cmd.add(cmd_args(hidden = ctx.attrs.modules))
    if ctx.attrs.link_plan != None:
        cmd.add(ctx.attrs.link_plan)
        cmd.add([unit[_Public].archive for unit in ctx.attrs.public])
        # rustc's driver reads both the rlib and its sidecar metadata for
        # transitive dependencies. The runner verifies the exact subset.
        cmd.add(cmd_args(hidden = [unit[_Public].metadata for unit in ctx.attrs.public]))
    ctx.actions.run(cmd, category = "scorpio_driver", local_only = True)
    imports = []
    if ctx.attrs.link_plan != None:
        imports = [ctx.attrs.link_plan] + [unit[_Public].archive for unit in ctx.attrs.public]
    return [DefaultInfo(default_output = lib), Stage1Driver(
        lib = lib, receipt = receipt, key = key, imports = imports,
        sidecars = [unit[_Public].metadata for unit in ctx.attrs.public],
    )]

_driver = rule(impl = _driver_impl, attrs = {
    "live": attrs.bool(default = False),
    "root": attrs.dep(providers = [_Unit]),
    "link_plan": attrs.option(attrs.source(), default = None),
    "public": attrs.list(attrs.dep(providers = [_Public]), default = []),
    "library": attrs.string(),
    "runner": attrs.source(),
    "plan": attrs.source(),
    "modules": attrs.list(attrs.source()),
})

def _leaf_impl(ctx):
    driver = ctx.attrs.driver[Stage1Driver]
    output = ctx.actions.declare_output("session.zip")
    cmd = cmd_args("/usr/bin/python3", "-I", "-B", ctx.attrs.runner, "leaf",
                   ctx.attrs.plan, driver.key, driver.lib, driver.receipt,
                   ctx.attrs.cache, ctx.attrs.scope, ctx.attrs.platform, output.as_output())
    cmd.add(cmd_args(hidden = ctx.attrs.modules))
    ctx.actions.run(cmd, category = "scorpio_rustc_main", local_only = True)
    return [DefaultInfo(default_output = output)]

_leaf = rule(impl = _leaf_impl, attrs = {
    "driver": attrs.dep(providers = [Stage1Driver]),
    "runner": attrs.source(),
    "plan": attrs.source(),
    "modules": attrs.list(attrs.source()),
    "cache": attrs.string(),
    "scope": attrs.string(),
    "platform": attrs.string(),
})

def scorpio_stage1_graph(name, units, library, members, plan = "driver.json", runner = "stage1_action.py", live = False, public = None):
    """One trusted graph per configuration. Keep all private plans separate."""
    keys = {}
    nodes = {}
    for i, key, children in units:
        if i in keys:
            fail("duplicate cargo unit")
        node = name + "__unit_" + str(i)
        _unit(name = node, key = key, deps = [nodes[d] for d in children],
              pins = [keys[d] for d in children])
        keys[i] = key
        nodes[i] = ":" + node
    modules = ["build_action.py", "crate_session.py", "crate_chunks.py", "stage1_driver.py", "stage1_action.py"]
    link_plan = None
    targets = {}
    if public != None:
        profile, crates = public
        helpers = ["stage1_units.py", "rustc_frontier.py", "stage1_object.py"]
        for crate, stem, source_key, imports in crates:
            if crate in targets:
                fail("duplicate public compiler action")
            target = name + "__public_" + crate
            _public(name = target, crate = crate, stem = stem, profile = profile,
                    source_key = source_key, plan = "commands/" + crate + ".json",
                    runner = "stage1_public.py", modules = helpers + ["build_action.py"],
                    deps = [targets[dep] for dep in imports])
            targets[crate] = ":" + target
        link_plan = "commands/rustc_driver.json"
        modules = modules + helpers + ["stage1_public.py"]
    driver = name + "__driver"
    _driver(name = driver, root = nodes[units[-1][0]], library = library, live = live,
            runner = runner, plan = plan, modules = modules, link_plan = link_plan,
            public = targets.values())
    for member, source in members.items():
        _leaf(name = name + "-" + member, driver = ":" + driver, plan = source,
              runner = runner, modules = modules,
              cache = read_root_config("scorpio", "cache", ""),
              scope = read_root_config("scorpio", "scope", ""),
              platform = read_root_config("scorpio", "platform", ""))
