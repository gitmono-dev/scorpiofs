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

Stage1Driver = provider(fields = ["lib", "receipt", "key"])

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
    ctx.actions.run(cmd, category = "scorpio_driver", local_only = True)
    return [DefaultInfo(default_output = lib), Stage1Driver(lib = lib, receipt = receipt, key = key)]

_driver = rule(impl = _driver_impl, attrs = {
    "live": attrs.bool(default = False),
    "root": attrs.dep(providers = [_Unit]),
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

def scorpio_stage1_graph(name, units, library, members, plan = "driver.json", runner = "stage1_action.py", live = False):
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
    driver = name + "__driver"
    _driver(name = driver, root = nodes[units[-1][0]], library = library, live = live,
            runner = runner, plan = plan, modules = modules)
    for member, source in members.items():
        _leaf(name = name + "-" + member, driver = ":" + driver, plan = source,
              runner = runner, modules = modules,
              cache = read_root_config("scorpio", "cache", ""),
              scope = read_root_config("scorpio", "scope", ""),
              platform = read_root_config("scorpio", "platform", ""))
