"""Per-turn web_search / subagent caps refuse only the capped tool; the turn continues.

The denial used to tell the model to "give the user your answer" and the first over-cap call ended
the turn. Now the first over-cap call is denied with a message naming the capped tool and saying the
other tools remain available; a further over-cap call to the same tool still ends the turn.
"""
import json
from unittest.mock import patch

import pytest

from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController
from tests.agent.test_tool_call_guardrail_runtime import _make_agent, _mock_response, _mock_tool_call


def _ctl(**caps):
    return ToolCallGuardrailController(ToolCallGuardrailConfig(loop_caps=LoopCapConfig(**caps)))


def test_web_search_cap_message_names_tool_and_keeps_other_tools():
    ctl = _ctl(max_web_searches=1)
    assert ctl.before_call("web_search", {"query": "a"}).action == "allow"
    d = ctl.before_call("web_search", {"query": "b"})
    assert d.code == "loop_web_search_cap"
    assert not d.allows_execution and not d.should_halt
    assert "web_search is capped for the rest of this turn" in d.message
    assert "other tools remain available" in d.message
    assert "give the user your answer" not in d.message
    assert ctl.halt_decision is None
    # Other tools are not affected by the cap.
    assert ctl.before_call("read_file", {"path": "/x"}).allows_execution
    # Once the model has seen the denial (a later batch), calling the capped tool again ends the turn.
    ctl.begin_tool_batch()
    again = ctl.before_call("web_search", {"query": "c"})
    assert again.should_halt and ctl.halt_decision is again


def test_subagent_cap_message_keeps_control_actions_and_other_tools():
    ctl = _ctl(max_subagents=1)
    assert ctl.before_call("delegate_task", {"goal": "a"}).action == "allow"
    d = ctl.before_call("delegate_task", {"goal": "b"})
    assert d.code == "loop_subagent_cap" and not d.allows_execution and not d.should_halt
    assert "Spawning subagents is capped for the rest of this turn" in d.message
    assert "other tools remain available" in d.message
    assert "answer the user" not in d.message


@pytest.mark.parametrize("configured, cap", [({}, LoopCapConfig().max_subagents), ({"max_subagents": 7}, 7)])
def test_subagent_limits_in_the_description_are_the_ones_the_guard_applies(monkeypatch, configured, cap):
    """The tool advertised its per-call limit and never the lower per-turn one (t_beec42bd)."""
    from tools.delegate_task_tool import _build_dynamic_schema_overrides

    guardrails = {"loop_caps": configured}
    for module in ("hermes_cli.config", "agent.subagents.config"):
        monkeypatch.setattr(f"{module}.load_config_readonly", lambda *a, **k: {
            "tool_loop_guardrails": guardrails, "delegation": {"max_concurrent_children": 128}})
    tasks = _build_dynamic_schema_overrides()["parameters"]["properties"]["tasks"]
    assert tasks["maxItems"] == 128 and "up to 128 per call" in tasks["description"]
    assert f"Once a turn has spawned {cap} or more, further spawns" in tasks["description"]

    ctl = ToolCallGuardrailController(ToolCallGuardrailConfig.from_mapping(guardrails))
    assert ctl.before_call("delegate_task", {"tasks": [{"goal": "g"}] * 128}).action == "allow"
    refusal = ctl.before_call("delegate_task", {"goal": "b"}).message
    assert "already spawned 128 subagents" in refusal and f"per-turn limit is {cap}" in refusal


def test_no_per_turn_limit_is_stated_when_the_cap_is_off(monkeypatch):
    from tools.delegate_task_tool import _build_dynamic_schema_overrides

    monkeypatch.setattr("agent.subagents.config.load_config_readonly", lambda *a, **k: {
        "tool_loop_guardrails": {"loop_caps": {"max_subagents": 0}}})
    assert "further spawns" not in _build_dynamic_schema_overrides()["parameters"]["properties"]["tasks"]["description"]


def test_run_conversation_continues_after_first_web_search_cap_denial():
    agent = _make_agent("web_search", "read_file", max_iterations=10,
                        config={"tool_loop_guardrails": {"loop_caps": {"max_web_searches": 1}}})
    responses = [
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1")]),
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2")]),
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call("read_file", json.dumps({"path": "/x"}), "c3")]),
        _mock_response(content="done", finish_reason="stop", tool_calls=None),
    ]
    agent.client.chat.completions.create.side_effect = responses
    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": True})) as mock_hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search then read")

    assert result["turn_exit_reason"] != "guardrail_halt"
    assert result["final_response"] == "done"
    assert [c.args[0] for c in mock_hfc.call_args_list] == ["web_search", "read_file"]
    tool_msgs = {m["tool_call_id"]: m["content"] for m in result["messages"] if m.get("role") == "tool"}
    assert "loop_web_search_cap" in tool_msgs["c2"]


def test_over_cap_calls_in_one_batch_are_denied_not_halted():
    """Prism 76f994b9135d: the repeat rule applies only after the denial was returned to the model."""
    ctl = _ctl(max_web_searches=1)
    ctl.begin_tool_batch()
    assert ctl.before_call("web_search", {"query": "q1"}).action == "allow"
    ctl.begin_tool_batch()
    assert ctl.before_call("web_search", {"query": "q2"}).action == "deny"
    assert ctl.before_call("delegate_task", {"action": "list"}).allows_execution
    third = ctl.before_call("web_search", {"query": "q3"})
    assert third.action == "deny" and not third.should_halt
    assert ctl.halt_decision is None
    ctl.begin_tool_batch()
    assert ctl.before_call("web_search", {"query": "q4"}).should_halt


def test_run_conversation_same_batch_repeat_does_not_halt():
    agent = _make_agent("web_search", "read_file", max_iterations=10,
                        config={"tool_loop_guardrails": {"loop_caps": {"max_web_searches": 1}}})
    responses = [
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1")]),
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[
            _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
            _mock_tool_call("read_file", json.dumps({"path": "/x"}), "c3"),
            _mock_tool_call("web_search", json.dumps({"query": "q3"}), "c4"),
        ]),
        _mock_response(content="done", finish_reason="stop", tool_calls=None),
    ]
    agent.client.chat.completions.create.side_effect = responses
    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": True})),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search")

    assert result["turn_exit_reason"] != "guardrail_halt"
    assert result["final_response"] == "done"
