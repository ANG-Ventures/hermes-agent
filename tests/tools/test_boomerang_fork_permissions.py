"""t_91e37407: a boomerang fork carries the parent's tool SCHEMAS, not the parent's permissions.

A fork copies the parent's ``tools[]`` so its first request is byte-identical to the parent's
(prompt cache). On main ``apply_fork_overlay`` then rebuilt the child's EXECUTABLE set
(``valid_tool_names``) from those copied schemas, so a fork of a session that has
``delegate_task``/``clarify``/``memory``/``send_message``/``cronjob_manage`` could run them.
The executable set must stay the child's own policy-filtered leaf set; a call to a schema-only
name is refused by name, never runs, and is never repaired into another tool.

Driven through the real build path (``_build_child_agent``) and the real tool round
(``AIAgent.run_conversation``) with only the provider call and the tool dispatcher patched.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tools import delegate_tool_fork as fork
from tools.delegate_tool import _build_child_agent
from tools.delegate_tool_toolsets import DELEGATE_BLOCKED_TOOLS
from tests.tools.test_delegate_tool_fork_mode import _build, _patches, _warm_parent, _wire_agent

_DENIED = sorted(DELEGATE_BLOCKED_TOOLS)   # delegate_task, clarify, memory, send_message, cronjob_manage


def _schema(name):
    return {"type": "function", "function": {"name": name, "description": f"{name} tool",
                                             "parameters": {"type": "object", "properties": {}}}}


def _parent_with_denied_tools():
    """A warm (idle) parent whose session has every tool a child agent is denied."""
    parent = _warm_parent()
    parent.tools = list(parent.tools) + [_schema(n) for n in _DENIED]
    parent.valid_tool_names = set(parent.valid_tool_names) | set(_DENIED)
    return parent


def _assert_leaf_permissions(child):
    schema_names = {t["function"]["name"] for t in child.tools}
    assert set(_DENIED) <= schema_names                      # request bytes == the parent's (cache)
    assert not set(_DENIED) & set(child.valid_tool_names)     # execution permission == the leaf's
    assert child._fork_denied_tool_names == frozenset(_DENIED)
    for name in _DENIED:
        assert child._repair_tool_call(name) is None          # never repaired into another tool


# ── build-time permissions ─────────────────────────────────────────────────


def test_idle_fork_keeps_parent_schemas_but_leaf_permissions():
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork"
        assert [t["function"]["name"] for t in child.tools] == [t["function"]["name"] for t in parent.tools]
        assert child.valid_tool_names == {"read_file", "terminal"}
        _assert_leaf_permissions(child)
    finally:
        child.close()
        parent.close()


def test_retried_fork_and_its_summary_rebuild_keep_leaf_permissions():
    parent = _parent_with_denied_tools()
    first = _build(parent)
    retry = _build(parent)   # a second build of the same fork (delegate retry)
    try:
        for child in (first, retry):
            assert child._inherit_mode == "fork"
            _assert_leaf_permissions(child)
        # The pin-refused rebuild path builds a fresh summary child from ``_fork_rebuild_args``.
        with ExitStack() as stack:
            _patches(stack)
            stack.enter_context(patch("tools.delegate_tool._load_config", return_value={}))
            rebuilt = _build_child_agent(**retry._fork_rebuild_args)
        try:
            assert getattr(rebuilt, "_inherit_mode", None) != "fork"
            assert not set(_DENIED) & set(rebuilt.valid_tool_names)
            assert not getattr(rebuilt, "_fork_denied_tool_names", frozenset()) & set(rebuilt.valid_tool_names)
        finally:
            rebuilt.close()
    finally:
        first.close()
        retry.close()
        parent.close()


def test_overlay_reverted_and_reapplied_never_widens_permissions():
    parent = _parent_with_denied_tools()
    child = _build(parent, mode="summary")
    try:
        own_names = set(child.valid_tool_names)
        own_tools = child.tools
        assert not set(_DENIED) & own_names
        undo = fork.apply_fork_overlay(child, parent)
        assert set(child.valid_tool_names) == own_names
        assert child._fork_denied_tool_names == frozenset(_DENIED)
        fork.revert_fork_overlay(child, undo)
        assert set(child.valid_tool_names) == own_names
        assert child.tools is own_tools
        assert child._fork_denied_tool_names == frozenset()
        fork.apply_fork_overlay(child, parent)
        assert set(child.valid_tool_names) == own_names
        assert child._fork_denied_tool_names == frozenset(_DENIED)
    finally:
        child.close()
        parent.close()


# ── the tool round: refused by name, never dispatched ──────────────────────


def _tool_use(*names):
    blocks = [SimpleNamespace(type="tool_use", id=f"toolu_{i:02d}", name=n, input={}) for i, n in enumerate(names)]
    return SimpleNamespace(content=blocks, stop_reason="tool_use", stop_sequence=None,
                           model="claude-fable-5-1", usage=None)


def _text(text):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                           stop_sequence=None, model="claude-fable-5-1", usage=None)


def _run_fork_turn(child, *responses):
    replies = iter(list(responses) + [_text("done")])
    dispatched = MagicMock(return_value="{}")
    user_message, history = fork.fork_run_inputs(child, "verify the canary")
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(child, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(child, "_anthropic_messages_create", side_effect=lambda *_a, **_k: next(replies)))
        stack.enter_context(patch.object(child, "_persist_session"))
        stack.enter_context(patch.object(child, "_save_trajectory"))
        stack.enter_context(patch.object(child, "_cleanup_task_resources"))
        stack.enter_context(patch("model_tools.handle_function_call", dispatched))
        result = child.run_conversation(user_message, conversation_history=history)
    names_run = [c.args[0] for c in dispatched.call_args_list if c.args]
    rows = {m.get("tool_call_id"): str(m.get("content")) for m in result["messages"] if m.get("role") == "tool"}
    return names_run, rows


@pytest.mark.parametrize("denied", _DENIED)
def test_fork_call_to_a_denied_schema_tool_is_refused_and_never_runs(denied):
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        names_run, rows = _run_fork_turn(child, _tool_use(denied))
        assert denied not in names_run
        assert names_run == []
        content = rows["toolu_00"]
        assert f"Tool '{denied}' is not available to this forked child" in content
        assert "the call did not run" in content
        assert denied not in content.split("Available tools:", 1)[1]
    finally:
        child.close()
        parent.close()


def test_delegate_task_fork_cannot_delegate():
    """The fork of a session that delegates: its own ``delegate_task`` call is refused."""
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        with patch("tools.delegate_tool.delegate_task") as nested:
            names_run, rows = _run_fork_turn(child, _tool_use("delegate_task"))
        nested.assert_not_called()
        assert names_run == []
        assert "Tool 'delegate_task' is not available to this forked child" in rows["toolu_00"]
    finally:
        child.close()
        parent.close()


def test_parallel_batch_runs_the_leaf_tool_and_refuses_the_denied_one():
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        names_run, rows = _run_fork_turn(child, _tool_use("read_file", "cronjob_manage", "send_message"))
        assert names_run == ["read_file"]
        assert "Tool 'cronjob_manage' is not available to this forked child" in rows["toolu_01"]
        assert "Tool 'send_message' is not available to this forked child" in rows["toolu_02"]
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("misspelled", ["Cronjob_Manage", "cronjob-manage", "CronjobManage",
                                        "cronjob_manage_tool", "cronjob_manag", "delegate_tsk", "Send Message"])
def test_misspelled_denied_name_is_never_repaired_and_never_runs(misspelled):
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        assert child._repair_tool_call(misspelled) is None
        names_run, rows = _run_fork_turn(child, _tool_use(misspelled))
        assert names_run == []
        assert f"Tool '{misspelled}'" in rows["toolu_00"]
    finally:
        child.close()
        parent.close()


@pytest.mark.parametrize("denied", ["send_message", "delegate_task"])
def test_denied_name_refused_even_when_a_pin_restore_widens_valid_tool_names(denied):
    """r2 invariant: ``_fork_denied_tool_names`` wins over ``valid_tool_names``. The real pin
    restore (tools/mcp_tool_agent.py restore_agent_tool_prefix) rewrites valid_tool_names from the
    merged schemas, which on a fork are the parent's; the denied name must still never run."""
    from tools.mcp_tool_agent import restore_agent_tool_prefix, tool_pin_version
    parent = _parent_with_denied_tools()
    child = _build(parent)
    try:
        assert restore_agent_tool_prefix(child, {"tools": list(reversed(child.tools)), "version": tool_pin_version()})
        assert denied in child.valid_tool_names                  # the helper widened it
        names_run, rows = _run_fork_turn(child, _tool_use("read_file", denied))
        assert names_run == ["read_file"]
        assert f"Tool '{denied}' is not available to this forked child" in rows["toolu_01"]
        names_run, rows = _run_fork_turn(child, _tool_use(denied))   # all-invalid path too
        assert names_run == []
        assert f"Tool '{denied}' is not available to this forked child" in rows["toolu_00"]
    finally:
        child.close()
        parent.close()


def test_repair_never_lands_a_denied_name_on_an_allowed_neighbour():
    """Kills the surviving F59 mutant M3 (every denied check in repair_tool_call removed):
    without them, ``Send_Message`` fuzzy-matches the ALLOWED ``send_messages``."""
    from agent.agent_runtime_helpers import repair_tool_call
    agent = SimpleNamespace(valid_tool_names={"read_file", "send_messages"},
                            _fork_denied_tool_names=frozenset({"send_message"}))
    assert repair_tool_call(agent, "Send_Message") is None


def test_repair_outside_a_fork_is_unchanged():
    """No denied set (a plain agent): case/fuzzy repair still lands on the valid tool."""
    agent = SimpleNamespace(valid_tool_names={"read_file", "terminal"})
    from agent.agent_runtime_helpers import repair_tool_call
    assert repair_tool_call(agent, "Read_File") == "read_file"
    assert repair_tool_call(agent, "termnal") == "terminal"


# ── source contract: the executable set comes from the child's policy, not copied schemas ──


def _func_ast(fn):
    return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]


def _writes_valid_tool_names(node):
    for n in ast.walk(node):
        targets = []
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
        for t in targets:
            for sub in ast.walk(t):
                if isinstance(sub, ast.Attribute) and sub.attr == "valid_tool_names":
                    yield n
        if (isinstance(n, ast.Call) and getattr(n.func, "id", None) == "setattr" and len(n.args) >= 2
                and isinstance(n.args[1], ast.Constant) and n.args[1].value == "valid_tool_names"):
            yield n
        if isinstance(n, ast.Attribute) and n.attr == "valid_tool_names" and isinstance(n.ctx, ast.Del):
            yield n


def test_source_contract_apply_fork_overlay_never_assigns_valid_tool_names():
    """A later edit that reintroduces ``child.valid_tool_names = {names of child.tools}`` (or any
    write of the executable set) inside the overlay fails here."""
    offenders = [ast.unparse(n) for n in _writes_valid_tool_names(_func_ast(fork.apply_fork_overlay))]
    assert offenders == [], f"apply_fork_overlay writes the executable set: {offenders}"


def test_source_contract_undo_snapshots_the_childs_own_valid_tool_names():
    """The revert restores the child's own set: the undo value is read off the child, never derived."""
    fn = _func_ast(fork.apply_fork_overlay)
    undo = next(n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == "undo" for t in n.targets) and isinstance(n.value, ast.Dict))
    value = next(v for k, v in zip(undo.keys, undo.values)
                 if isinstance(k, ast.Constant) and k.value == "valid_tool_names")
    assert ast.unparse(value) == "getattr(child, 'valid_tool_names', None)"
    assert list(_writes_valid_tool_names(_func_ast(fork.revert_fork_overlay))) == []


def test_behavioural_pin_overlay_leaves_the_executable_set_untouched():
    own = {"read_file"}
    child = SimpleNamespace(tools=[_schema("read_file")], valid_tool_names=own)
    parent = SimpleNamespace(tools=[_schema("read_file"), _schema("delegate_task"), _schema("terminal")],
                             _cached_system_prompt="sys", _session_messages=[], session_id="p")
    with patch.object(fork, "_parent_history", return_value=[]), \
            patch.object(fork, "fork_prefix_messages", return_value=[]):
        undo = fork.apply_fork_overlay(child, parent)
        assert child.valid_tool_names is own and own == {"read_file"}
        assert child._fork_denied_tool_names == frozenset({"delegate_task", "terminal"})
        fork.revert_fork_overlay(child, undo)
        assert child.valid_tool_names is own
        assert child._fork_denied_tool_names == frozenset()


# ── execute_code: a fork's sandbox RPC grant is its leaf set; an empty one stays empty ──────
# Prism P1 ecc38fa08858 / ruling t_91e37407-sandbox-fallback: a plain child keeps main's fallback
# (empty intersection -> every sandbox tool); a fork must not widen past its leaf set.

_BY_TOOLSET = {"file_read": ["read_file", "search_files"], "delegation": ["delegate_task"],
               "code_execution": ["execute_code"]}


def _defs_by_toolset(enabled_toolsets=None, **_kw):
    sets = enabled_toolsets if enabled_toolsets is not None else list(_BY_TOOLSET)
    return [_schema(n) for ts in sets for n in _BY_TOOLSET.get(ts, [])]


def _code_parent():
    parent = _warm_parent()
    parent.enabled_toolsets = ["file_read", "delegation", "code_execution"]
    parent.tools = _defs_by_toolset(parent.enabled_toolsets)
    parent.valid_tool_names = {t["function"]["name"] for t in parent.tools}
    return parent


def _code_child(parent, mode, toolsets):
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("model_tools.get_tool_definitions", side_effect=_defs_by_toolset))
        stack.enter_context(patch("tools.delegate_tool._load_config", return_value={}))
        child = _build_child_agent(task_index=0, goal="verify the canary", context=None, toolsets=toolsets,
                                   model=None, max_iterations=5, task_count=1, parent_agent=parent,
                                   inherit_mode=mode)
    return _wire_agent(child, model=child.model)


def _execute_code_grant(child):
    """The RPC allowlist execute_code gets for one call through the real (sequential) tool round."""
    from tools.code_execution_tool import _sandbox_tools_for
    replies = iter([_tool_use("execute_code"), _text("done")])
    dispatched = MagicMock(return_value="{}")
    if getattr(child, "_inherit_mode", None) == "fork":
        user_message, history = fork.fork_run_inputs(child, "verify the canary")
    else:
        user_message, history = "verify the canary", None
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch.object(child, "_create_request_anthropic_client", return_value=MagicMock()))
        stack.enter_context(patch.object(child, "_anthropic_messages_create", side_effect=lambda *_a, **_k: next(replies)))
        stack.enter_context(patch.object(child, "_persist_session"))
        stack.enter_context(patch.object(child, "_save_trajectory"))
        stack.enter_context(patch.object(child, "_cleanup_task_resources"))
        stack.enter_context(patch("model_tools.handle_function_call", dispatched))
        child.run_conversation(user_message, conversation_history=history)
    calls = [c for c in dispatched.call_args_list if c.args and c.args[0] == "execute_code"]
    assert len(calls) == 1
    return _sandbox_tools_for(calls[0].kwargs["enabled_tools"])


def test_prism_repro_fork_with_no_sandbox_tool_in_its_leaf_gets_an_empty_rpc_grant():
    from tools.code_execution_tool import SANDBOX_ALLOWED_TOOLS
    parent = _code_parent()
    child = _code_child(parent, "fork", ["code_execution"])
    try:
        assert child._inherit_mode == "fork"
        assert set(child.valid_tool_names) == {"execute_code"}
        assert _execute_code_grant(child) == frozenset()     # main: parent's set; pre-fix head: all of these
        assert "write_file" in SANDBOX_ALLOWED_TOOLS
    finally:
        child.close()
        parent.close()


def test_plain_child_with_the_same_leaf_gets_an_empty_grant_too():
    parent = _code_parent()
    child = _code_child(parent, "summary", ["code_execution"])
    try:
        assert getattr(child, "_inherit_mode", None) != "fork"
        assert _execute_code_grant(child) == frozenset()   # t_99efff1b: no fallback for anyone
    finally:
        child.close()
        parent.close()


def test_fork_with_sandbox_tools_in_its_leaf_gets_exactly_those():
    parent = _code_parent()
    child = _code_child(parent, "fork", ["code_execution", "file_read"])
    try:
        assert _execute_code_grant(child) == frozenset({"read_file", "search_files"})
    finally:
        child.close()
        parent.close()


def test_concurrent_path_carries_the_fork_marker_too():
    """``invoke_tool`` (the parallel-batch path) builds enabled_tools the same way."""
    from agent.agent_runtime_helpers import invoke_tool
    from tools.code_execution_tool import _sandbox_tools_for
    parent = _code_parent()
    child = _code_child(parent, "fork", ["code_execution"])
    try:
        with patch("model_tools.handle_function_call", return_value="{}") as dispatched:
            invoke_tool(child, "execute_code", {"code": "print(1)"}, "task-x", tool_call_id="toolu_00",
                        skip_tool_request_middleware=True, skip_tool_execution_middleware=True)
        assert _sandbox_tools_for(dispatched.call_args.kwargs["enabled_tools"]) == frozenset()
    finally:
        child.close()
        parent.close()


def test_empty_explicit_grant_refuses_every_rpc_tool_and_ships_no_stubs():
    from tools.code_execution_rpc import _refusal
    from tools.code_execution_tool import SANDBOX_ALLOWED_TOOLS, _sandbox_tools_for, generate_hermes_tools_module
    grant = _sandbox_tools_for(["execute_code"])
    assert grant == frozenset()
    for name in sorted(SANDBOX_ALLOWED_TOOLS):
        assert "is not available in execute_code" in _refusal(name, grant, [0], 50)
        assert f"def {name}(" not in generate_hermes_tools_module(list(grant))
    assert _sandbox_tools_for(None) == SANDBOX_ALLOWED_TOOLS


def test_helper_grant_never_carries_a_denied_name_after_the_raw_set_is_widened():
    """r3 (F65 #2): the code helper grant comes from ``executable_tool_names``, not the raw
    ``valid_tool_names``. A fork whose own set is {execute_code, read_file}, with write_file denied
    and then put back into the raw set (as restore_agent_tool_prefix does), grants only read_file."""
    from tools.code_execution_rpc import _refusal
    from tools.code_execution_tool import _sandbox_tools_for, dispatch_enabled_tools
    child = SimpleNamespace(valid_tool_names={"execute_code", "read_file"},
                            _fork_denied_tool_names=frozenset({"write_file", "delegate_task"}))
    child.valid_tool_names = set(child.valid_tool_names) | {"write_file", "delegate_task"}   # raw rewrite
    enabled = dispatch_enabled_tools(child)
    assert "write_file" not in enabled and "delegate_task" not in enabled
    grant = _sandbox_tools_for(enabled)
    assert grant == frozenset({"read_file"})
    assert "is not available in execute_code" in _refusal("write_file", grant, [0], 50)


def test_overlaid_fork_with_an_empty_own_set_gets_an_empty_grant_not_none():
    """r1 (Prism P2 ab3a732c805b): a fork child whose executable set is empty hands [] (nothing),
    never None (everything), to the sandbox grant. An ordinary agent with no names is unchanged."""
    from tools.code_execution_tool import _sandbox_tools_for, dispatch_enabled_tools
    child = SimpleNamespace(tools=[], valid_tool_names=set())
    parent = SimpleNamespace(tools=[_schema("execute_code"), _schema("write_file")],
                             _cached_system_prompt="sys", _session_messages=[], session_id="p")
    assert dispatch_enabled_tools(child) is None                 # ordinary agent: as on main
    with patch.object(fork, "_parent_history", return_value=[]), \
            patch.object(fork, "fork_prefix_messages", return_value=[]):
        undo = fork.apply_fork_overlay(child, parent)
        assert dispatch_enabled_tools(child) == []
        assert _sandbox_tools_for(dispatch_enabled_tools(child)) == frozenset()
        fork.revert_fork_overlay(child, undo)
    assert dispatch_enabled_tools(child) is None                 # reverted: ordinary again


def test_overlay_and_revert_leave_the_dispatch_grant_the_childs_own():
    child = SimpleNamespace(tools=[_schema("execute_code")], valid_tool_names={"execute_code"})
    parent = SimpleNamespace(tools=[_schema("execute_code"), _schema("read_file")],
                             _cached_system_prompt="sys", _session_messages=[], session_id="p")
    from tools.code_execution_tool import dispatch_enabled_tools
    assert dispatch_enabled_tools(child) == ["execute_code"]
    with patch.object(fork, "_parent_history", return_value=[]), \
            patch.object(fork, "fork_prefix_messages", return_value=[]):
        undo = fork.apply_fork_overlay(child, parent)
        assert dispatch_enabled_tools(child) == ["execute_code"]   # read_file is schema-only
        fork.revert_fork_overlay(child, undo)
        assert dispatch_enabled_tools(child) == ["execute_code"]
        fork.apply_fork_overlay(child, parent)
        assert dispatch_enabled_tools(child) == ["execute_code"]


def _calls_named(node, name):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)
            and (getattr(n.func, "id", None) == name or getattr(n.func, "attr", None) == name)]


def test_source_contract_both_dispatch_sites_build_the_grant_with_dispatch_enabled_tools():
    """Both registry dispatch sites build ``enabled_tools`` with ``dispatch_enabled_tools`` (never
    the bare valid set); the sandbox grant has no fallback to widen (t_99efff1b)."""
    from agent import agent_runtime_helpers, tool_executor
    from tools import code_execution_tool
    for fn in (agent_runtime_helpers.invoke_tool, tool_executor._resolve_sequential_dispatch):
        tree = _func_ast(fn)
        kws = [kw for n in ast.walk(tree) if isinstance(n, ast.Call) for kw in n.keywords
               if kw.arg == "enabled_tools"]
        assert kws and all(ast.unparse(kw.value) == "dispatch_enabled_tools(agent)" for kw in kws), fn.__name__
    grant = ast.unparse(_func_ast(code_execution_tool._sandbox_tools_for))
    assert " or SANDBOX_ALLOWED_TOOLS" not in grant and "enabled_tools is None" in grant
