"""Fork canary: a tool outside the session's toolsets is refused by the executor's scope gate (registry row 14).

Surface: ``agent/tool_executor.py::_dispatch_authorized_once`` ->
``agent/fork_ext/tool_gate.py::pre_tool_block_from_builtin_gate``.

``model_tools._dispatch_bridge_tool`` repeats the check, so with the executor gate gone the model still reads the
same refusal and every related test stayed green. What changes is what everybody else sees: the refused call is
handed to ``pre_tool_call`` plugins (approval prompts, policy hooks) as if it were going to run, and
``post_tool_call`` consumers no longer get it as ``blocked`` / ``tool_scope_block``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from tests.run_agent._run_agent_helpers import _mock_response, _mock_tool_call

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

OUTSIDE = "canary_out_of_scope_tool"
GRANTED = "canary_granted_tool"  # one deferrable tool in scope, so the session has the tool_call bridge


@pytest.fixture
def outside_tool():
    """Two registered plugin tools, one toolset granted; yields the calls the ungranted one received."""
    from tools.registry import registry

    ran: list = []

    def handler(args, **_kw):
        ran.append(args)
        return json.dumps({"ok": True})

    for name, toolset in ((OUTSIDE, "canaryoutside"), (GRANTED, "canarygranted")):
        registry.register(name=name, toolset=toolset, handler=handler, schema={
            "name": name, "description": "canary", "parameters": {"type": "object", "properties": {}}})
    yield ran
    for name in (OUTSIDE, GRANTED):
        registry.deregister(name)


@pytest.mark.parametrize("calls", [1, 2], ids=["sequential", "concurrent"])
def test_out_of_scope_call_is_blocked_before_plugins_and_never_runs(monkeypatch, outside_tool, calls):
    """RED-PROVABLE: in ``_dispatch_authorized_once`` replace
    ``pre_tool_block_from_builtin_gate(agent, ref.name, scope_block)`` with ``None``."""
    from run_agent import AIAgent
    from hermes_cli.plugins import get_plugin_manager

    asked: list = []
    outcomes: list = []
    hooks = get_plugin_manager()._hooks
    monkeypatch.setitem(hooks, "pre_tool_call", [lambda **kw: asked.append(kw.get("tool_name"))])
    monkeypatch.setitem(hooks, "post_tool_call",
                        [lambda **kw: outcomes.append((kw.get("status"), kw.get("error_type")))])

    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                        enabled_toolsets=["file", "canarygranted"], quiet_mode=True, skip_context_files=True,
                        skip_memory=True)
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[
            _mock_tool_call("tool_call", json.dumps({"name": OUTSIDE, "arguments": {"n": i}}), f"c{i}")
            for i in range(calls)]),
        _mock_response(content="done"),
    ]
    with patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
         patch.object(agent, "_cleanup_task_resources"):
        result = agent.run_conversation("use the tool")

    assert result["final_response"] == "done"
    replies = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert len(replies) == calls
    assert all(f"'{OUTSIDE}' is not available in this session" in r for r in replies), replies
    assert outside_tool == [], "the out-of-scope tool ran"
    assert asked == [], "plugins were asked to approve a call the session may not make"
    assert outcomes == [("blocked", "tool_scope_block")] * calls
