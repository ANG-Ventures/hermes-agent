"""Failed-turn boundary rows never reach a provider as the model's own reply (t_f9acc071).

2026-12-21 (session 20261008_184838_dbe0955f): four refused turns left four assistant rows
holding FAILED_TURN_NOTICE (display_kind failed_turn). After a model switch, two machine wakes
each got the notice back word for word as the model's whole answer: the rows went to the
provider as ordinary assistant turns, so the model learned that the notice is the reply.
"""
import json

import pytest

from agent.chat_completion_helpers import _iteration_summary_api_messages
from agent.context_compressor import ContextCompressor
from agent.replay_cleanup import canonicalize_replay_history
from agent.transports.anthropic import AnthropicTransport
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.transports.codex import ResponsesApiTransport
from agent.turn_context import build_api_messages
from agent import turn_failure_copy as tfc
from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND, FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from run_agent import AIAgent

_NOTICES = (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE)


def _history():
    """Typed rows (both closers' shapes), one untyped legacy row, then the live wake."""
    return [
        {"role": "user", "content": "deploy the thing"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
        {"role": "user", "content": "run the migration"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "halfway"},
        {"role": "assistant", "content": PARTIAL_FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND,
         "timestamp": 1.0},
        {"role": "user", "content": "hello?"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE + "\n"},  # untyped legacy row
        {"role": "user", "content": "[boomerang-wake] card t_x is blocked"},
    ]


class _SendAgent:
    api_mode = "chat_completions"
    provider = "custom"
    ephemeral_system_prompt = None
    _compression_warning = None
    _current_turn_timestamp = 10_000.0

    @staticmethod
    def _copy_reasoning_content_for_api(_source, _target):
        return None

    @staticmethod
    def _should_sanitize_tool_calls():
        return False


def _main_path(history):
    request, _ = build_api_messages(
        _SendAgent(), history, current_turn_user_idx=len(history) - 1,
        ext_prefetch_cache="", plugin_user_context="", moa_config=None, active_system_prompt="SYS",
    )
    return request


def _assert_withheld(wire: str):
    for notice in _NOTICES:
        assert notice not in wire, f"notice reached the provider: {notice!r}"


def _assert_alternation(messages):
    """Strict-provider shape: no empty assistant text, no user/user or assistant/assistant pair,
    every tool row answers the assistant tool_calls row before it."""
    roles = [m["role"] for m in messages if m["role"] != "system"]
    for prev, cur in zip(roles, roles[1:]):
        assert not (prev == cur == "user") and not (prev == cur == "assistant"), roles
    for idx, m in enumerate(messages):
        if m["role"] == "assistant" and not m.get("tool_calls"):
            assert isinstance(m.get("content"), str) and m["content"].strip(), m
        if m["role"] == "tool":
            assert messages[idx - 1]["role"] in ("assistant", "tool"), roles


def test_chat_completions_main_path_withholds_the_notice_rows():
    request = _main_path(_history())
    wire = ChatCompletionsTransport().convert_messages(list(request))
    _assert_withheld(json.dumps(wire))
    _assert_alternation(wire)
    # PARTIAL keeps its one fact for the model: some actions may already have run.
    contents = [m.get("content") for m in wire if m["role"] == "assistant"]
    assert tfc.FAILED_TURN_WIRE_MARKER in contents and tfc.PARTIAL_FAILED_TURN_WIRE_MARKER in contents


def test_anthropic_messages_path_withholds_the_notice_rows():
    request = _main_path(_history())
    system, msgs = AnthropicTransport().convert_messages(list(request))
    _assert_withheld(json.dumps(msgs, default=str))


def test_codex_responses_path_withholds_the_notice_rows():
    request = _main_path(_history())
    items = ResponsesApiTransport().convert_messages(list(request))
    _assert_withheld(json.dumps(items, default=str))


def test_native_responses_items_are_neutralized_too():
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE, "codex_message_items": [
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": FAILED_TURN_NOTICE}]}]},
        {"role": "user", "content": "q2"},
    ]
    request = _main_path(history)
    assert FAILED_TURN_NOTICE not in json.dumps(ResponsesApiTransport().convert_messages(list(request)), default=str)


def test_send_path_never_modifies_the_stored_rows():
    history = _history()
    snapshot = json.loads(json.dumps(history))
    _assert_withheld(json.dumps(_main_path(history)))
    assert history == snapshot  # stored transcript, and what the UI renders, unchanged


def test_resume_copy_keeps_the_stored_notice():
    """Resume surfaces install canonicalize_replay_history's copy as live history and compaction
    persists it, so that copy must keep the notice (Prism 3412f29df821); only requests swap it."""
    history = _history()
    out = canonicalize_replay_history(history)
    assert [m.get("content") for m in out] == [m.get("content") for m in history]
    assert out[1]["display_kind"] == FAILED_TURN_DISPLAY_KIND
    _assert_withheld(json.dumps(_main_path(out)))


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def _make(base_url, provider):
        agent = AIAgent(api_key="k", base_url=base_url, provider=provider, model="m", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
        agent._cached_system_prompt = "SYS"
        return agent
    return _make


def test_iteration_summary_path_withholds_the_notice_rows(make_agent):
    agent = make_agent("https://api.groq.com/openai/v1", "custom")
    out = _iteration_summary_api_messages(agent, _history())
    _assert_withheld(json.dumps(out))
    _assert_alternation(out)


def test_compaction_summarizer_input_withholds_the_notice_rows():
    text = ContextCompressor._serialize_for_summary(object.__new__(ContextCompressor), _history())
    _assert_withheld(text)


def test_a_reply_that_only_quotes_the_notice_is_kept():
    text = f"The bot said {FAILED_TURN_NOTICE} because the provider refused."

    history = [{"role": "user", "content": "why?"}, {"role": "assistant", "content": text},
               {"role": "user", "content": "ok"}]
    request = _main_path(history)
    assert text in json.dumps(request)


def test_other_failed_turn_copy_is_not_rewritten():
    """The oversized-message closer stores its own explanation under the same display_kind."""
    copy = "This message is too large for m. Send a shorter message."
    history = [{"role": "user", "content": "x" * 10},
               {"role": "assistant", "content": copy, "display_kind": FAILED_TURN_DISPLAY_KIND},
               {"role": "user", "content": "ok"}]
    assert copy in json.dumps(_main_path(history))


def test_kill_switch_restores_todays_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("agent:\n  withhold_failed_turn_notices: false\n")
    history = _history()
    replay = canonicalize_replay_history(history)
    assert [m.get("content") for m in replay] == [m.get("content") for m in history]
    wire = json.dumps(_main_path(history))
    assert FAILED_TURN_NOTICE in wire and PARTIAL_FAILED_TURN_NOTICE in wire


def test_codex_app_server_history_seed_withholds_the_notice_rows(monkeypatch):
    """Prism 3412f29df821: the app-server runtime renders history into a thread seed without
    build_api_messages (agent/codex_runtime.py); the seed copy carries the marker, live history the notice."""
    import agent.codex_runtime as rt
    import agent.transports.codex_app_server_session as session_mod
    from agent import persistent_reasoning as pr
    from tests.agent.transports.test_codex_app_server_persistent import _agent

    built: dict = {}

    class Rec:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setattr(session_mod, "CodexAppServerSession", Rec)
    monkeypatch.setattr(rt, "_codex_developer_instructions", lambda agent: "PROMPT")
    monkeypatch.setattr(rt, "_stored_codex_thread_id", lambda agent: None)
    monkeypatch.setattr("hermes_cli.codex_runtime_switch.get_configured_codex_binary", lambda cfg: "codex")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {})
    agent = _agent(reasoning_config=pr.persistent_config(), session_id="s1", session_cwd="/tmp", _codex_session=None)
    history = _history()
    snapshot = json.loads(json.dumps(history))
    rt._ensure_codex_session(agent, history)
    seed = built["history_seed"] or ""
    assert "deploy the thing" in seed  # the seed was rendered
    _assert_withheld(seed)
    assert tfc.FAILED_TURN_WIRE_MARKER in seed
    assert history == snapshot  # live history untouched


def test_a_muted_turn_notice_row_is_withheld_too():
    """Prism eca9e7866b33: a muted notification turn's flush re-types its new rows ``hidden``
    (agent/session_persistence.py), the failed-turn notice included."""
    history = _history()
    history[1] = dict(history[1], display_kind="hidden",
                      display_metadata={"notification_category": "diagnostic"})
    _assert_withheld(json.dumps(_main_path(history)))
