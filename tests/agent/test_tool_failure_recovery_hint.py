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


def test_hint_redacts_credentials_in_the_args_preview():
    secret = "sk-proj-ABCD1234567890EFGH"
    ctl = ToolCallGuardrailController(ToolCallGuardrailConfig())
    for ref in ("@e1", "@e2"):
        ctl.after_call("browser_type", {"ref": ref, "text": secret}, json.dumps({"error": "no element"}), failed=True)
    decision = ctl.after_call("browser_type", {"ref": "@e3", "text": secret},
                              json.dumps({"error": "no element"}), failed=True)
    assert decision.code == "same_tool_failure_warning"
    assert "@e3" in decision.message
    assert "ABCD1234567890EFGH" not in decision.message


def test_hint_redacts_a_key_that_follows_a_newline():
    """Prism 4b07062f056e repro: JSON turns the newline into a literal backslash-n, which glues to the
    key prefix and defeats the prefix match when only the serialised preview is redacted."""
    tail = "ABCD1234567890EFGH"
    secret = "\n" + "sk-" + "proj-" + tail
    ctl = ToolCallGuardrailController(ToolCallGuardrailConfig())
    for ref in ("@e1", "@e2"):
        ctl.after_call("browser_type", {"ref": ref, "text": secret}, json.dumps({"error": "no element"}), failed=True)
    decision = ctl.after_call("browser_type", {"ref": "@e3", "text": secret},
                              json.dumps({"error": "no element"}), failed=True)
    assert decision.code == "same_tool_failure_warning"
    assert "@e3" in decision.message
    assert tail not in decision.message


def test_hint_redacts_url_credentials():
    """Prism 3be59430d63d repro: a ?token= value in the latest call must not reach the warning."""
    decision = _warn_after_three_failures("terminal", {"command": "false # https://example.test/?token=example-secret"})
    assert decision.code == "same_tool_failure_warning"
    assert "example-secret" not in decision.message
    assert "example.test" in decision.message
