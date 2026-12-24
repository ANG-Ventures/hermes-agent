"""Fork behaviour in agent/ that had no test naming it after the 2026-12-22 parity merge (its NO-GUARD ledger list).

Each case fails when the one line it guards is taken out.
"""

import json
import logging
import types
from unittest.mock import MagicMock, patch

import pytest

from hermes_constants import get_hermes_home


def test_unreadable_offline_wait_keeps_the_forks_off():
    """Upstream waits up to six hours for the network by default; the fork's default is no wait."""
    from agent.turn_recovery_autorecover import offline_wait_seconds
    for broken in ("later", "[1]"):
        (get_hermes_home() / "config.yaml").write_text(f"agent:\n  offline_wait_minutes: {broken}\n")
        assert offline_wait_seconds() == 0.0


def test_registered_redaction_max_len_is_the_longest_registered_form():
    """LCM widens its masking margin to this, so a secret cut by the margin cannot survive in halves."""
    from agent.redact import register_credential_redaction_value, registered_redaction_max_len
    before = registered_redaction_max_len()
    value = "Zq7" * (before // 3 + 40)
    register_credential_redaction_value("GUARD_TEST_TOKEN", value)
    assert registered_redaction_max_len() >= len(value) > before


@pytest.mark.parametrize("config, compact", [({}, True), ({"compact_skill_index": True}, True),
                                             ({"compact_skill_index": False}, False)])
def test_compact_skill_index_switch_reaches_a_subagents_prompt(config, compact):
    from agent import system_prompt
    agent = types.SimpleNamespace(platform="subagent", valid_tool_names={"skill_view", "skills_list"},
                                  _delegate_skills=("github",))
    (get_hermes_home() / "config.yaml").write_text(json.dumps({"delegation": config}))
    with patch.object(system_prompt._pb, "build_skills_system_prompt", return_value="") as build, \
            patch.object(system_prompt, "_agent_skills_dir", return_value=None), \
            patch.object(system_prompt, "gateway_guides_in_reach", return_value=False):
        system_prompt._skills_prompt(agent)
    kwargs = build.call_args.kwargs
    assert ("*" in (kwargs["compact_categories"] or ())) is compact
    assert kwargs["promoted_skills"] == (frozenset({"github"}) if compact else None)


def test_an_async_rewake_hook_is_never_put_in_the_calls_batch():
    from agent import shell_hooks, shell_hooks_batch

    def argv(**kw):
        return shell_hooks_batch.batch_argv(shell_hooks.ShellHookSpec(
            event="post_tool_call", command="/usr/bin/python3 /h/a.py", batch=True, **kw))
    assert argv() is not None
    assert argv(async_rewake=True) is None  # it runs on its own in the background; the batch would run it twice


def test_a_failed_rewake_hook_logs_the_detailed_reason(caplog):
    from agent.shell_hooks import rewake
    spec = types.SimpleNamespace(event="post_llm_call", command="/h/x.sh", timeout=5)
    with caplog.at_level(logging.WARNING):
        rewake._log_quiet_end(spec, {"error": "hook could not start", "error_detail": "ENOEXEC on /h/x.sh",
                                     "timed_out": False, "returncode": None})
    assert "ENOEXEC on /h/x.sh" in caplog.text


def test_a_rebuild_keeps_context_engine_tools_given_in_the_wrapped_form():
    """The LCM engine returns ``{"type": "function", "function": {...}}``; a wrapper read dropped every lcm_* tool."""
    from agent.tool_snapshot import _reinject_post_build_tools
    function = {"name": "lcm_grep", "description": "search", "parameters": {"type": "object", "properties": {}}}
    engine = types.SimpleNamespace(get_tool_schemas=lambda: [{"type": "function", "function": function}])
    agent = types.SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None, context_compressor=engine,
                                  _memory_manager=None)
    tools, names = [], set()
    assert _reinject_post_build_tools(agent, tools, names) == {"lcm_grep"}
    assert names == {"lcm_grep"} and tools[0]["function"]["name"] == "lcm_grep"


def test_live_subagent_agents_lists_only_children_with_an_agent():
    """Gateway shutdown records the turn of every agent this returns."""
    from agent.subagents import registry
    live = MagicMock()
    with patch.dict(registry._active_subagents, {"a": {"agent": live}, "b": {"agent": None}, "c": {}}, clear=True):
        assert registry.live_subagent_agents() == [live]
        registry._active_subagents.clear()
        assert registry.live_subagent_agents() == []


def test_a_second_spawn_of_a_goal_waiting_to_resume_is_refused(tmp_path):
    from agent.subagents.spawn import delegate_task
    from tests.tools.test_delegate_auto_resume_silent import _enable, _parent, _silent_stop
    _enable()
    parent = _parent()
    sid, _unit = _silent_stop(tmp_path, parent)
    with patch("run_agent.AIAgent", side_effect=AssertionError("a duplicate child was built")):
        out = json.loads(delegate_task(tasks=[{"goal": " write the parser "}], background=True, parent_agent=parent))
    assert sid in out["error"] and "already has this exact goal" in out["error"]


@pytest.mark.parametrize("tail_is_tool_result", [True, False])
def test_steer_refs_commit_only_where_the_steer_is_injected(tail_is_tool_result):
    from agent import agent_runtime_helpers
    from agent.turn_iteration_prep import _deliver_pending_steer_at_tool_tail
    messages = [{"role": "user", "content": "go"}]
    if tail_is_tool_result:
        messages += [{"role": "assistant", "content": "", "tool_calls": [
                         {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
                     {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    agent = MagicMock()
    agent._drain_pending_steer.return_value = "use staging"
    with patch.object(agent_runtime_helpers, "commit_steer_refs_at_injection") as commit, \
            patch.object(agent_runtime_helpers, "note_steer_injected") as noted, \
            patch("agent.voice_turn_route.spoken_steer_row", return_value={"role": "user", "content": "use staging"}):
        assert _deliver_pending_steer_at_tool_tail(agent, messages, 0) is tail_is_tool_result
    assert commit.called is noted.called is agent._drain_pending_steer.called is tail_is_tool_result


@pytest.mark.parametrize("feature", ["prompt_suggestions", "voice.concise_responses"])
def test_features_the_fork_ships_off_stay_off_when_the_config_has_no_key(feature):
    """R6: upstream's fallback for an absent key is on for both."""
    from agent import prompt_suggestion, voice_turn_route
    with patch("hermes_cli.config.load_config_readonly", return_value={}):
        if feature == "prompt_suggestions":
            assert prompt_suggestion.enabled() is False
        else:
            assert voice_turn_route.VOICE_TURN_NOTE not in voice_turn_route._spoken_reply_note()


@pytest.mark.parametrize("name", ["FAILED_TURN_NOTICE", "PARTIAL_FAILED_TURN_NOTICE", "AUTOMATION_INTERRUPTED_NOTICE",
                                  "LOST_CHAT_TURN_NOTICE"])
def test_every_failed_turn_notice_has_a_wire_marker(name):
    """A stored notice with no marker failed the chat's next turn before the model call."""
    from agent import turn_failure_copy as copy
    row = {"role": "assistant", "content": getattr(copy, name)}
    assert copy.untyped_failed_turn_display_kind(**row) == copy.FAILED_TURN_DISPLAY_KIND
    expected = copy.FAILED_TURN_WIRE_MARKER if name == "FAILED_TURN_NOTICE" else copy.PARTIAL_FAILED_TURN_WIRE_MARKER
    assert copy.failed_turn_wire_marker(row) == expected


def test_a_refused_config_read_keeps_card_masking_on():
    from agent.redact_cards import mask_reply_text
    from hermes_cli.config_backend import ConfigBackendUnavailable
    refused = ConfigBackendUnavailable.__new__(ConfigBackendUnavailable)
    with patch("hermes_cli.config.load_config_readonly", side_effect=refused):
        assert "4532 0151 1283 0366" not in mask_reply_text("card 4532 0151 1283 0366 ok")


def test_an_unexplained_rejection_names_the_request_size_and_the_window_and_keeps_the_session():
    from agent import turn_overflow
    agent = types.SimpleNamespace(model="test/model", log_prefix="", _persist_session=lambda *a, **k: None)
    st = turn_overflow._Recovery(
        agent=agent, api_messages=[], system_message=None, effective_task_id="t", api_call_count=2,
        max_compression_attempts=3, messages=[], active_system_prompt=None, conversation_history=None,
        approx_tokens=155_618, compression_attempts=3)
    result = turn_overflow._unexplained_rejection_kept(st, 155_618, 1_000_000, "measured").result
    for part in ("155,618 tokens (counted by the provider)", "1,000,000-token window", "test/model", "/compress"):
        assert part in result["final_response"]
    assert not result.get("compression_exhausted")  # the gateway would wipe the session


@pytest.mark.parametrize("name", ["cronjob_manage", "cronjob"])
def test_a_cron_call_sees_the_calling_agents_model(name):
    """The flagship-route guard judges the CREATOR's provider and model (#922), under the legacy name too."""
    from agent.tool_executor import _run_agent_tool_execution_middleware
    from tests.agent.test_route_notes import _make_agent
    from tools.cronjob_tools import get_current_agent_model
    agent, seen = _make_agent(), []

    def execute(_args):
        seen.append(get_current_agent_model())
        return "{}"

    _run_agent_tool_execution_middleware(
        agent, function_name=name, function_args={"action": "list"}, effective_task_id="task-1",
        tool_call_id="call-1", execute=execute)
    assert seen == [(agent.provider, agent.model)]
