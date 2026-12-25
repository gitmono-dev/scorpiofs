"""Local file actions for trusted, deterministic Buck2 builds on ScorpioFS."""

def _impl(ctx):
    out = ctx.actions.declare_output("artifact")
    receipt = ctx.actions.declare_output("scorpio-receipt.json")
    cmd = cmd_args(
        "/usr/bin/python3",
        "-I",
        "-B",
        ctx.attrs.runner,
        "--tool",
        ctx.attrs.tool,
        "--output",
        out.as_output(),
        "--receipt",
        receipt.as_output(),
    )
    if ctx.attrs.cache:
        cmd.add("--cache", ctx.attrs.cache, "--scope", ctx.attrs.scope, "--platform", ctx.attrs.platform)
        if ctx.attrs.policy == "adaptive":
            cmd.add("--adaptive", "--family", str(ctx.label.raw_target()))
    for name, src in ctx.attrs.inputs.items():
        cmd.add("--input", name, src)
    for name, value in ctx.attrs.env.items():
        cmd.add("--env", name, value)
    cmd.add("--", ctx.attrs.args)
    ctx.actions.run(cmd, category = "scorpio_action", local_only = True)
    return [DefaultInfo(default_output = out, other_outputs = [receipt])]

_action = rule(
    impl = _impl,
    attrs = {
        "args": attrs.list(attrs.string()),
        "cache": attrs.string(),
        "env": attrs.dict(attrs.string(), attrs.string()),
        "inputs": attrs.dict(attrs.string(), attrs.source()),
        "platform": attrs.string(),
        "policy": attrs.string(),
        "runner": attrs.source(),
        "scope": attrs.string(),
        "tool": attrs.string(),
    },
)

def scorpio_action(name, runner, tool, inputs, args, env = {}, **kwargs):
    """Run a fixed tool on logical relative inputs. The tool must create 'out'."""
    _action(
        name = name,
        runner = runner,
        tool = tool,
        inputs = inputs,
        args = args,
        env = env,
        policy = read_root_config("scorpio", "policy", "always"),
        cache = read_root_config("scorpio", "cache", ""),
        scope = read_root_config("scorpio", "scope", ""),
        platform = read_root_config("scorpio", "platform", ""),
        **kwargs
    )


def _session_impl(ctx):
    out = ctx.actions.declare_output("session.zip")
    cmd = cmd_args(
        "/usr/bin/python3",
        "-I",
        "-B",
        ctx.attrs.runner,
        "--plan",
        ctx.attrs.plan,
        "--output",
        out.as_output(),
        "--cache",
        ctx.attrs.cache,
        "--scope",
        ctx.attrs.scope,
        "--platform",
        ctx.attrs.platform,
        "--policy",
        ctx.attrs.policy,
    )
    if ctx.attrs.crate_hot_keep:
        cmd.add("--crate-hot-keep", ctx.attrs.crate_hot_keep)
    if ctx.attrs.crate_casfs:
        cmd.add("--crate-casfs", ctx.attrs.crate_casfs)
    if ctx.attrs.crate_tmpfs:
        cmd.add("--crate-tmpfs", ctx.attrs.crate_tmpfs)
    cmd.add(cmd_args(hidden = ctx.attrs.modules))
    ctx.actions.run(cmd, category = "scorpio_rustc_session", local_only = True)
    return [DefaultInfo(default_output = out)]

_session = rule(
    impl = _session_impl,
    attrs = {
        "cache": attrs.string(),
        "crate_hot_keep": attrs.string(),
        "crate_tmpfs": attrs.string(),
        "crate_casfs": attrs.string(),
        "modules": attrs.list(attrs.source()),
        "plan": attrs.source(),
        "platform": attrs.string(),
        "policy": attrs.string(),
        "runner": attrs.source(),
        "scope": attrs.string(),
    },
)

def scorpio_rustc_session(name, plan, runner = "rustc_batch.py", modules = ["crate_session.py", "build_action.py", "crate_chunks.py"], producer_state = False, stage1_driver = False):
    """One private, ordered edit series in a verified local build view."""
    if stage1_driver and "stage1_driver.py" not in modules:
        modules = modules + ["stage1_driver.py"]
    if producer_state and "crate_state.py" not in modules:
        modules = modules + ["crate_state.py"]
    keep = read_root_config("scorpio", "crate_hot_keep", "")
    if keep and "crate_hot.py" not in modules:
        modules = modules + ["crate_hot.py"]
    _session(
        name = name,
        plan = plan,
        runner = runner,
        modules = modules,
        crate_casfs = read_root_config("scorpio", "crate_casfs", ""),
        crate_hot_keep = keep,
        crate_tmpfs = read_root_config("scorpio", "crate_tmpfs", ""),
        policy = read_root_config("scorpio", "policy", "always"),
        cache = read_root_config("scorpio", "cache", ""),
        scope = read_root_config("scorpio", "scope", ""),
        platform = read_root_config("scorpio", "platform", ""),
    )

def _workspace_impl(ctx):
    # Buck may deduplicate or symlink identical artifacts. These are immutable
    # build inputs. Extract private executables outside buck-out before use.
    out = ctx.actions.copy_file("workspace.zip", ctx.attrs.session)
    return [DefaultInfo(default_output = out)]

_workspace_result = rule(
    impl = _workspace_impl,
    attrs = {"session": attrs.source()},
)

def scorpio_rustc_group(name, members, **kwargs):
    """Opt-in fan-out for identical, trusted, read-only canonical build views.

    members maps workspace names to complete plan source paths in this
    package. Use different paths for private edits, different producer views
    or checks. Only plans explicitly shared by path share a session. All
    participants must share the same trust scope, platform and toolchain.
    """
    if not members:
        fail("expected at least one Rust workspace")
    sessions = {}
    for member in sorted(members.keys()):
        plan = members[member]
        if type(plan) != "string" or not plan or not member:
            fail("expected workspace names and plan paths")
        if plan not in sessions:
            target = name + "__session_" + str(len(sessions))
            scorpio_rustc_session(name = target, plan = plan, **kwargs)
            sessions[plan] = ":" + target
        _workspace_result(name = name + "-" + member, session = sessions[plan])
