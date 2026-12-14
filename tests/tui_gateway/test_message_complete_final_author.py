"""``message.complete`` says who wrote its ``text``: ``final_author`` is ``"model"`` or ``"runtime"``.

A websocket client (a voice front end) must not present a runtime-written failure account, notice,
halt line or fallback as the model's answer. Every case drives a real ``AIAgent.run_conversation``
(mocked provider client) through ``server._run_prompt_submit`` and reads the emitted frame.
"""

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.agent.conftest import _fast_retry_backoff, agent  # noqa: F401  (fixtures; the first is autouse)
from tests.run_agent._run_agent_helpers import _mock_response, _mock_tool_call
from tests.tui_gateway.test_auto_continue import _session, marker_home  # noqa: F401
from tui_gateway import server


@pytest.fixture()
def turn_env(monkeypatch, tmp_path, marker_home):  # noqa: F811
    """test_auto_continue.turn_env without its inline ``threading.Thread``: the real agent's relay
    runtime submits to a thread pool, which an inline Thread would deadlock."""
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})


def _setup(agent):
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent._disable_streaming = True  # the mocked client answers with whole responses


def _complete_frames(agent, monkeypatch, prompt="hello", *, bot_mode=False):
    frames = []
    monkeypatch.setattr(server, "write_json", lambda frame: frames.append(frame) or True)
    monkeypatch.setattr(
        server, "_start_usage_ticker", lambda *a: (threading.Event(), SimpleNamespace(join=lambda: None)))
    session = _session(agent=agent, running=True)
    if bot_mode:
        monkeypatch.setattr(server, "_is_bot_mode_session", lambda s: True)
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        server._run_prompt_submit("request", "session", session, prompt)
        thread = session.get("_run_thread")
        if thread is not None:
            thread.join(timeout=30)
            assert not thread.is_alive()
    events = [f["params"] for f in frames if isinstance(f.get("params"), dict)]
    return [e["payload"] for e in events if e.get("type") == "message.complete"]


def _only(payloads):
    assert len(payloads) == 1, payloads
    return payloads[0]


def test_model_content_is_model(agent, turn_env, monkeypatch):
    _setup(agent)
    agent.client.chat.completions.create.return_value = _mock_response(content="The lamp is on.")
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"], p["final_author"]) == ("The lamp is on.", "complete", "model")


def test_promoted_reasoning_is_model(agent, turn_env, monkeypatch):
    _setup(agent)
    agent.client.chat.completions.create.return_value = _mock_response(
        content="", finish_reason="stop", reasoning_content="The garage has no lights.")
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"], p["final_author"]) == ("The garage has no lights.", "complete", "model")


def test_model_answer_after_tool_round_is_model(agent, turn_env, monkeypatch):
    _setup(agent)
    tc = _mock_tool_call(name="web_search", arguments="{}", call_id="c1")
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls", tool_calls=[tc]),
        _mock_response(content="Found it.", finish_reason="stop"),
    ]
    with patch("model_tools.handle_function_call", return_value="search result"):
        p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"], p["final_author"]) == ("Found it.", "complete", "model")


def test_placeholder_final_notice_is_runtime(agent, turn_env, monkeypatch):
    from agent.conversation_loop import _TURN_ENDED_WITHOUT_REPLY
    _setup(agent)
    agent.client.chat.completions.create.return_value = _mock_response(content="No response requested.")
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"], p["final_author"]) == (_TURN_ENDED_WITHOUT_REPLY, "complete", "runtime")


def test_tool_guard_halt_is_runtime(agent, turn_env, monkeypatch):
    from agent.tool_guardrails import ToolGuardrailDecision
    _setup(agent)
    tc = _mock_tool_call(name="web_search", arguments="{}", call_id="c1")
    agent.client.chat.completions.create.return_value = _mock_response(
        content="", finish_reason="tool_calls", tool_calls=[tc])
    decision = ToolGuardrailDecision(
        action="halt", code="repeated_failure", message="same call failed 3 times", tool_name="web_search", count=3)

    def _execute(*a, **k):
        agent._tool_guardrail_halt_decision = decision
    monkeypatch.setattr(agent, "_execute_tool_calls", _execute)
    p = _only(_complete_frames(agent, monkeypatch))
    assert p["text"] == agent._toolguard_controlled_halt_response(decision)
    assert (p["status"], p["final_author"]) == ("complete", "runtime")


def test_rail_message_is_runtime(agent, turn_env, monkeypatch):
    _setup(agent)
    tc = _mock_tool_call(name="web_search", arguments="{}", call_id="c1")
    agent.client.chat.completions.create.return_value = _mock_response(
        content="", finish_reason="tool_calls", tool_calls=[tc])
    monkeypatch.setattr(agent, "_execute_tool_calls", lambda *a, **k: None)
    monkeypatch.setattr("tools.rail_preflight.take_rail_absent", lambda: "The screen rail is not on this host.")
    monkeypatch.setattr("hermes_cli.kanban_worker_exit.block_on_rail_absent", lambda message: True)
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"]) == ("The screen rail is not on this host.", "complete")
    assert p["final_author"] == "runtime"


def _stub_tool_call_response(*, clean_eof):
    from hermes_constants import PARTIAL_STREAM_STUB_ID
    resp = _mock_response(content="", finish_reason="length",
                          tool_calls=[_mock_tool_call(name="web_search", arguments='{"q": ', call_id="c1")])
    resp.id = PARTIAL_STREAM_STUB_ID
    resp._clean_eof = clean_eof
    return resp


@pytest.mark.parametrize("clean_eof,copy_key", [(True, "stream_closed_tool_call"), (False, "stream_dropped_tool_call")])
def test_stream_closed_and_dropped_tool_call_notices_are_runtime(agent, turn_env, monkeypatch, clean_eof, copy_key):
    from agent.turn_failure_copy import provider_label_for, site_copy
    _setup(agent)
    agent.client.chat.completions.create.return_value = _stub_tool_call_response(clean_eof=clean_eof)
    p = _only(_complete_frames(agent, monkeypatch))
    assert p["text"] == site_copy(copy_key, label=provider_label_for(agent.provider))
    assert (p["status"], p["final_author"]) == ("error", "runtime")


def test_failure_account_is_runtime(agent, turn_env, monkeypatch):
    _setup(agent)
    agent.client.chat.completions.create.side_effect = RuntimeError("upstream exploded")
    p = _only(_complete_frames(agent, monkeypatch))
    assert p["status"] == "error"
    assert p["final_author"] == "runtime"


def test_empty_completion_is_runtime(agent, turn_env, monkeypatch):
    _setup(agent)
    agent.client.chat.completions.create.return_value = _mock_response(content="", finish_reason="stop")
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["status"], p["final_author"]) == ("complete", "runtime")


def test_interrupted_completion_is_runtime(agent, turn_env, monkeypatch):
    """Interrupted mid-call after streaming part of an answer: the partial text is the model's
    words, but an interrupted completion is never labelled as the model's answer."""
    _setup(agent)

    def _interrupt(api_kwargs):
        agent._current_streamed_assistant_text = "Half an answ"
        agent._interrupt_requested = True
        raise InterruptedError("Agent interrupted during API call")
    monkeypatch.setattr("run_agent._set_interrupt", lambda *a, **k: None)
    monkeypatch.setattr("agent.interrupt_control._set_interrupt", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_interruptible_api_call", _interrupt)
    p = _only(_complete_frames(agent, monkeypatch))
    assert (p["text"], p["status"], p["final_author"]) == ("Half an answ", "interrupted", "runtime")


def test_bot_mode_silence_marker_is_runtime(agent, turn_env, monkeypatch):
    _setup(agent)
    agent.client.chat.completions.create.return_value = _mock_response(content="NO_REPLY")
    p = _only(_complete_frames(agent, monkeypatch, bot_mode=True))
    assert (p["text"], p["final_author"]) == ("", "runtime")
