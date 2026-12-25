"""Optional factorization for an explicit Rust launcher hook in a frozen VM.

The driver and private object actions can proceed independently. Only the
activation action produces files intended for consumption. Group members must
belong to the same trusted coordinator and cache scope.
"""

load("//:scorpio_stage1.bzl","Stage1Driver","scorpio_stage1_graph")

_Group = provider(fields = ["files"])

def _factor(ctx):
    driver = ctx.attrs.driver[Stage1Driver]
    plan = ctx.attrs.plan
    def invoke(role, source, args, ident, extra = []):
        runner = ctx.attrs.runner
        if role in ("screen", "combine"):
            runner = ctx.attrs.cohort
            extra = extra + [ctx.attrs.runner]
        if ctx.attrs.packer and role in ("bridge", "activate"):
            runner = ctx.attrs.packer
            extra = extra + [ctx.attrs.runner]
        cmd = cmd_args("/usr/bin/python3","-I","-B",runner,role,source)
        cmd.add(args)
        cmd.add(cmd_args(hidden = ctx.attrs.modules + extra))
        ctx.actions.run(cmd,category = "scorpio_" + role, identifier = ident,local_only = True)
    bridge = ctx.actions.declare_output("bridge.json")
    invoke("bridge", plan, [driver.lib, driver.receipt] + driver.imports + [bridge.as_output()],
           "public", driver.sidecars)
    verify = [driver.lib,driver.receipt,bridge]
    files = {}
    bundles = []
    if ctx.attrs.cohort:
        inventory = ctx.actions.declare_output("inventory.json")
        invoke("screen", ctx.attrs.policy, [inventory.as_output()] + ctx.attrs.members.values(), "private")
    for member, request in ctx.attrs.members.items():
        result = ctx.actions.declare_output(member + "/unbound.zip")
        ready = ctx.actions.declare_output(member + "/verified.zip")
        if ctx.attrs.cohort:
            bundles.extend([request, result.as_output()])
        else:
            obj = ctx.actions.declare_output(member + "/private.o")
            invoke("hook",request,[obj.as_output()],member,
                   [driver.lib] if ctx.attrs.mode == "audit" else [])
            invoke("link",request,[bridge,obj,result.as_output()] +
                   ([] if ctx.attrs.mode == "project" else [driver.lib]),member)
        verify.extend([request,result,ready.as_output()])
        files[member] = ready
    if ctx.attrs.cohort:
        impl = driver.lib if ctx.attrs.mode == "audit" else "project"
        invoke("combine", bridge, [inventory, impl] + bundles, "private")
    invoke("activate",plan,verify,"cohort")
    return [DefaultInfo(default_outputs = files.values()),_Group(files = files)]

_boundary = rule(impl = _factor, attrs = {
    "driver": attrs.dep(providers = [Stage1Driver]),
    "members": attrs.dict(attrs.string(),attrs.source()),
    "mode": attrs.enum(["direct","project","audit"]),
    "modules": attrs.list(attrs.source()),
    "runner": attrs.source(),
    "cohort": attrs.option(attrs.source(), default = None),
    "policy": attrs.option(attrs.source(), default = None),
    "packer": attrs.option(attrs.source(), default = None),
    "plan": attrs.source(),
})

def _member_impl(ctx):
    return [DefaultInfo(default_output = ctx.attrs.group[_Group].files[ctx.attrs.member])]

_member = rule(impl = _member_impl, attrs = {
    "group": attrs.dep(providers = [_Group]),
    "member": attrs.string(),
})

def scorpio_boundary_group(name,units,library,members,mode = "project",driver_runner = "stage1_action.py", packed = False, cohort = False, live = False, public = None):
    if live and (not cohort or mode != "project"):
        fail("live output needs an exclusive projected cohort")
    if cohort and (packed or mode == "direct"):
        fail("invalid compiler-assisted configuration")
    packer = "stage1_packed.py" if packed else None
    if packed:
        if mode != "project":
            fail("packed transport requires a projected link")
        library = library + ".zst"
        driver_runner = packer
    scorpio_stage1_graph(name = name, units = units, library = library,
                         members = {},runner = driver_runner, live = live, public = public)
    group = name + "__boundary"
    _boundary(name = group, driver = ":" + name + "__driver", members = members,
              mode = mode, runner = "rustc_boundary.py", packer = packer, plan = "public.json",
              cohort = "rustc_cohort.py" if cohort else None, policy = "admission.json" if cohort else None,
              modules = (["stage1_public.py", "rustc_frontier.py", "stage1_units.py"] if public != None else []) + (["rustc_layout.py","rustc_typed.py"] if cohort else []) + ["build_action.py","demand_elf.py","stage1_hook.py","stage1_driver.py",
                         "stage1_action.py","crate_session.py","crate_chunks.py","capture_rust_link.py"])
    for member in members:
        _member(name = name + "-" + member, group = ":" + group, member = member)
