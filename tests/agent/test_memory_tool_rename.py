"""The memory tools are ``memory_*`` since 2026-12-27; for one release an old ``mem0_*`` name still works, unlisted.

A real AIAgent with the fork's memory plugin and a loopback store; only the model call is stubbed.
"""

import json
import logging
from types import SimpleNamespace

import pytest

from session_rules.recovery import RENAMED_MEMORY_TOOLS
from tests.fork_canaries import test_fork_canary_mem0_provider as canary

agent, home, store = canary.agent, canary.home, canary.store  # fixtures
ALIAS_LOG = "memory tool alias called"


def _listed(agent):
    return {t["function"]["name"] for t in agent.tools}


def _call_then_answer(agent, monkeypatch, name, args):
    """The model calls *name* once, then answers with text."""
    from openai.types.responses import Response
    first = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": name,
             "arguments": json.dumps(args), "status": "completed"}
    last = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "phase": "final_answer",
            "content": [{"type": "output_text", "text": "Done.", "annotations": []}]}
    outputs = [[first], [last]]

    def respond(kwargs, **unused):
        return Response.model_validate({
            "id": "resp_1", "object": "response", "created_at": 1.0, "model": "test-model", "status": "completed",
            "usage": None, "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
            "parallel_tool_calls": True, "temperature": None, "tool_choice": "auto", "tools": [], "top_p": None,
            "output": outputs.pop(0)})

    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", respond)
    monkeypatch.setattr(agent, "_interruptible_api_call", respond)
    shown = []
    agent.tool_progress_callback = lambda *a, **k: shown.append(a)
    result = agent.run_conversation("go", conversation_history=[])
    (reply,) = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    return reply, shown


@pytest.mark.parametrize("name,aliased", [("memory_search", 0), ("mem0_search", 1)])
def test_a_turn_searches_under_either_name_and_shows_only_the_new_one(agent, store, monkeypatch, caplog, name, aliased):
    store.rows.append({"id": "seed", "memory": "The NAS lives at 192.168.1.50.", "metadata": {}, "score": 0.9})
    with caplog.at_level(logging.INFO):
        reply, shown = _call_then_answer(agent, monkeypatch, name, {"query": "nas address"})
    assert "192.168.1.50" in reply
    assert "memory_search" in str(shown) and "mem0_search" not in str(shown)
    assert sum(ALIAS_LOG in r.getMessage() for r in caplog.records) == aliased


@pytest.mark.parametrize("name", ["memory_conclude", "mem0_conclude"])
def test_a_save_lands_under_either_name(agent, store, name):
    reply = json.loads(agent._memory_manager.handle_tool_call(name, {"conclusion": "The spare key is at the office."}))
    assert "error" not in reply
    assert [r["memory"] for r in store.rows] == ["The spare key is at the office."]


def test_old_names_are_not_listed(agent):
    assert {"memory_profile", "memory_search", "memory_conclude"} <= _listed(agent)
    assert not {n for n in _listed(agent) | set(agent.valid_tool_names) if n.startswith("mem0_")}


def test_a_session_pinned_with_the_old_names_resumes_with_the_new_ones(agent):
    from agent.tool_snapshot import restore_agent_tool_prefix
    old = {new: old for old, new in RENAMED_MEMORY_TOOLS.items()}
    pin = {"version": "an older build", "tools": [
        {**t, "function": {**t["function"], "name": old.get(t["function"]["name"], t["function"]["name"])}}
        for t in agent.tools]}
    before = _listed(agent)
    restore_agent_tool_prefix(agent, pin)
    assert _listed(agent) == before and len(agent.tools) == len(before)


def test_an_old_name_never_shadows_a_live_tool_or_an_absent_one():
    from agent.memory_manager_tools import resolve_memory_tool_alias
    assert resolve_memory_tool_alias("mem0_search", {"mem0_search", "memory_search"}) is None
    assert resolve_memory_tool_alias("mem0_delete", {"memory_search"}) is None  # a gated tool stays gated


def test_the_background_review_tool_answers_to_its_old_name(monkeypatch, caplog):
    from tools import mem0_remember_tool  # noqa: F401  (registers the tool)
    from tools.calls import handle_function_call
    from tools.registry import registry
    assert "mem0_remember" not in registry.get_all_tool_names()
    with caplog.at_level(logging.INFO):
        assert handle_function_call("mem0_remember", {"fact": "x"}) == handle_function_call("memory_remember", {"fact": "x"})
    assert sum(ALIAS_LOG in r.getMessage() for r in caplog.records) == 1


# --- settings that still spell a tool by its old name -------------------------------------------------------

def test_a_hook_matcher_with_the_old_name_still_fires():
    from agent.shell_hooks.spec import ShellHookSpec
    def fires(matcher, tool):
        return ShellHookSpec(event="pre_tool_call", command="true", matcher=matcher).matches_tool(tool)
    assert fires("mem0_delete|terminal", "memory_delete") and fires("memory_delete", "memory_delete")
    assert fires("mem0_.*", "memory_forget") and not fires("mem0_delete", "memory_search")


def test_an_approval_rule_with_the_old_name_still_applies():
    from approval.tool_policy import ToolRule
    assert ToolRule(key="mem0_delete", tool="mem0_delete", verb="deny").matches("memory_delete", {})
    assert ToolRule(key="mem0_*", tool="mem0_*", verb="ask").matches("memory_conclude", {})
    assert not ToolRule(key="mem0_delete", tool="mem0_delete", verb="deny").matches("memory_search", {})


def test_review_extra_tools_and_the_defer_list_take_the_old_name():
    from agent.background_review import _review_tool_whitelist
    from tools.deferral import ToolSearchConfig
    fork = SimpleNamespace(_memory_enabled=False, _user_profile_enabled=False, tools=[])
    whitelist, extra = _review_tool_whitelist(fork, {"extra_tools": ["mem0_search"]})
    assert extra == {"memory_search"} and "memory_search" in whitelist
    fork.tools = [{"function": {"name": name}} for name in ("mem0_delete", "memory_delete")]  # another plugin's tool
    whitelist, extra = _review_tool_whitelist(fork, {"extra_tools": ["mem0_delete"]})
    assert extra == {"mem0_delete"} and "memory_delete" not in whitelist
    assert ToolSearchConfig.from_raw({"defer": ["mem0_search", "todo_list"]}).defer_tools == {"memory_search", "todo_list"}


def test_transcripts_and_held_writes_with_old_names_are_still_read():
    from gateway.auto_resume import _MUTATING_TOOLS, _READ_ONLY_TOOLS, _tool_name
    from hermes_cli.goal_turn_effects import classify_tool_call
    from plugins.memory.mem0.tool_names import current_name
    def stored(name):
        return _tool_name({"id": "c", "function": {"name": name}})[0]
    assert stored("mem0_search") in _READ_ONLY_TOOLS and stored("mem0_conclude") in _MUTATING_TOOLS
    assert classify_tool_call("mem0_search", "{}") == classify_tool_call("memory_search", "{}") == "read"
    assert {current_name(old) for old in RENAMED_MEMORY_TOOLS} == set(RENAMED_MEMORY_TOOLS.values())
