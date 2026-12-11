"""The repeated-failure warning names the repeated call and asks for a different approach.

It used to end with "Do not switch to text-only replies; keep using tools", which pushes another
tool call over reporting a blocker. The guard and its thresholds are unchanged.
"""
import json

from agent.tool_guardrails import ToolCallGuardrailController, ToolCallGuardrailConfig


def _warn_after_three_failures(tool_name, last_args):
    ctl = ToolCallGuardrailController(ToolCallGuardrailConfig())
    for i in (1, 2):
        ctl.after_call(tool_name, {"command": f"bad-{i}"}, json.dumps({"exit_code": 1}), failed=True)
    return ctl.after_call(tool_name, last_args, json.dumps({"exit_code": 1}), failed=True)


def test_hint_names_the_repeated_call_and_drops_keep_using_tools():
    decision = _warn_after_three_failures("terminal", {"command": "make bad-3"})
    assert decision.action == "warn" and decision.code == "same_tool_failure_warning"
    msg = decision.message
    assert "keep using tools" not in msg
    assert "text-only" not in msg
    assert "make bad-3" in msg  # the latest call is named
    assert "different approach" in msg


def test_hint_args_preview_is_bounded():
    decision = _warn_after_three_failures("read_file", {"path": "x" * 5000})
    assert decision.code == "same_tool_failure_warning"
    assert len(decision.message) < 1000
