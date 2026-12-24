"""dispatch() surfaces model-supplied arguments the tool schema does not declare.

2026-09-09: delegate_task was called with `model={...}` (no such parameter); the arg was
dropped by `args.get(...)`, the children ran on the capped config default and 429'd, and
nothing said why. Default behaviour: log a WARNING naming the unknown keys and the accepted
set (handlers like execute_code legitimately inspect stray keys to give a better error, and
hook tests inject probe keys, so a blanket reject breaks them). Tools that opt in with
`refuse_undeclared_args=True` (delegate_task) fail the call loudly instead.
"""
import logging

from tools.registry import ToolRegistry


def _reg(strict=False, schema_extra=None):
    reg = ToolRegistry()
    schema = {"name": "probe", "parameters": {"type": "object", "properties": {"goal": {"type": "string"}}}}
    if schema_extra is not None:
        schema["parameters"]["additionalProperties"] = schema_extra
    seen = {}
    reg.register(name="probe", toolset="t", schema=schema, refuse_undeclared_args=strict,
                 handler=lambda args, **kw: seen.update(args) or "ok")
    return reg, seen


def test_unknown_arg_is_logged_and_still_dispatched_by_default(caplog):
    reg, seen = _reg()
    with caplog.at_level(logging.WARNING, logger="tools.registry"):
        out = reg.dispatch("probe", {"goal": "x", "model": {"provider": "claude-apr"}})
    assert out == "ok"
    assert seen["model"] == {"provider": "claude-apr"}  # handler still saw it
    assert any("['model']" in r.getMessage() and "'goal'" in r.getMessage() for r in caplog.records)


def test_strict_tool_rejects_unknown_arg_and_names_accepted_set():
    reg, seen = _reg(strict=True)
    out = reg.dispatch("probe", {"goal": "x", "model": {"provider": "claude-apr"}})
    assert "unknown argument(s) ['model']" in str(out)
    assert "'goal'" in str(out)
    assert seen == {}  # handler never ran


def test_strict_args_alone_does_not_refuse_an_undeclared_arg():
    """Upstream sets strict_args on every SDK plugin tool; there it means stricter coercion only."""
    reg = ToolRegistry()
    reg.register(name="probe", toolset="t", strict_args=True, handler=lambda args, **kw: "ran",
                 schema={"name": "probe", "parameters": {"type": "object", "properties": {"goal": {"type": "string"}}}})
    assert reg.dispatch("probe", {"extra": 1}) == "ran"


def test_known_args_dispatch_normally_even_when_strict():
    reg, seen = _reg(strict=True)
    assert reg.dispatch("probe", {"goal": "x"}) == "ok"
    assert seen == {"goal": "x"}


def test_additional_properties_true_opts_out_of_both():
    reg, seen = _reg(strict=True, schema_extra=True)
    assert reg.dispatch("probe", {"goal": "x", "anything": 1}) == "ok"
    assert seen["anything"] == 1


def test_delegate_task_is_registered_strict():
    import tools.delegate_task_tool  # noqa: F401 — registers the tool
    from tools.registry import registry
    assert registry.get_entry("delegate_task").refuse_undeclared_args is True


def test_delegate_task_legacy_single_goal_shape_is_not_rejected():
    """The schema omits goal/context/role on purpose (legacy shape); strict mode must
    still accept them — only a genuinely unknown key is rejected."""
    import tools.delegate_task_tool  # noqa: F401
    from tools.registry import registry
    entry = registry.get_entry("delegate_task")
    props = set(entry.schema["parameters"]["properties"]) | set(entry.compat_args)
    for k in ("goal", "context", "role", "tasks", "background", "skills"):
        assert k in props, k
    assert {"model", "provider", "allow_flagship_reason"} <= props
    assert "unknown_route_option" not in props
    rejected = registry.dispatch("delegate_task", {"goal": "x", "unknown_route_option": True})
    assert "unknown argument(s) ['unknown_route_option']" in str(rejected)
