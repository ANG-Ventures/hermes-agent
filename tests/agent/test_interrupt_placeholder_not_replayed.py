"""The interrupt placeholder ("Operation interrupted: waiting for model response (2.4s elapsed).") is
cancellation metadata, never assistant prose a model should see.

2026-12-20 (session 20261008_184838_dbe0955f, kimi-k3.1): an interrupt_close row carrying the placeholder
sat in context as an ordinary assistant message; a later, un-interrupted turn copied it verbatim as its
visible reply (the real answer went to reasoning_content) and the gateway delivered it to the chat.
"""
import json

import pytest

from agent.agent_runtime_helpers_placeholders import _INTERRUPTED_PLACEHOLDER
from agent.message_sanitization import close_interrupted_tool_sequence, is_interrupt_close_row
from agent.replay_cleanup import canonicalize_replay_history
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_context import build_api_messages

_WAIT = "Operation interrupted: waiting for model response (2.4s elapsed)."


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


def _send(history):
    request, _ = build_api_messages(
        _SendAgent(), history, current_turn_user_idx=len(history) - 1,
        ext_prefetch_cache="", plugin_user_context="", moa_config=None, active_system_prompt="",
    )
    return json.dumps(ChatCompletionsTransport().convert_messages(list(request)))


def _tool_tail():
    return [
        {"role": "user", "content": "run the migration"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "halfway"},
    ]


def test_provider_never_sees_a_stored_interrupt_close_placeholder_row():
    """A row already stored by an old build (content = the placeholder, finish_reason interrupt_close)
    is neutralized when history is rebuilt for a provider call; no migration needed."""
    history = _tool_tail() + [
        {"role": "assistant", "content": _WAIT, "finish_reason": "interrupt_close"},
        {"role": "user", "content": "hello?"},
        {"role": "assistant", "content": "Operation interrupted.", "_interrupt_close": True},
        {"role": "user", "content": "still there?"},
    ]
    wire = _send(history)
    assert "Operation interrupted" not in wire
    assert _INTERRUPTED_PLACEHOLDER in wire
    # the durable rows are untouched (resume/boot sweep still read them)
    assert history[3]["content"] == _WAIT and is_interrupt_close_row(history[3])


def test_model_copied_placeholder_row_is_neutralized_too():
    """The 6 measured rows: finish_reason stop, content exactly the placeholder."""
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "Operation interrupted: waiting for model response (29.0s elapsed).",
         "finish_reason": "stop"},
        {"role": "user", "content": "q2"},
    ]
    assert "Operation interrupted" not in _send(history)


def test_real_prose_opening_with_the_words_is_replayed_unchanged():
    text = "Operation interrupted is the error you saw; here is why."
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": text},
               {"role": "user", "content": "q2"}]
    assert text in _send(history)


def test_canonicalize_keeps_interrupt_close_flags_for_resume():
    rows = [{"role": "user", "content": "q"},
            {"role": "assistant", "content": _WAIT, "finish_reason": "interrupt_close", "_interrupt_close": True}]
    out = canonicalize_replay_history(rows)
    assert out[-1]["content"] == _INTERRUPTED_PLACEHOLDER
    assert out[-1]["finish_reason"] == "interrupt_close" and out[-1]["_interrupt_close"] is True
    assert rows[-1]["content"] == _WAIT  # input never modified


def test_new_close_row_stores_hidden_shape_not_the_placeholder():
    msgs = _tool_tail()
    assert close_interrupted_tool_sequence(msgs, _WAIT) is True
    row = msgs[-1]
    assert row["content"] == ""
    assert row["display_kind"] == "hidden"
    assert row["api_content"] == _INTERRUPTED_PLACEHOLDER
    assert row["finish_reason"] == "interrupt_close" and row["_interrupt_close"] is True
    assert is_interrupt_close_row(row)
    msgs.append({"role": "user", "content": "next"})
    assert "Operation interrupted" not in _send(msgs)


def test_new_close_row_with_no_text_is_hidden_too():
    msgs = _tool_tail()
    assert close_interrupted_tool_sequence(msgs) is True
    assert msgs[-1]["content"] == "" and msgs[-1]["display_kind"] == "hidden"


def test_close_row_keeps_real_partial_text():
    msgs = _tool_tail()
    assert close_interrupted_tool_sequence(msgs, "half an answer") is True
    assert msgs[-1]["content"] == "half an answer" and "display_kind" not in msgs[-1]


def test_exact_placeholder_matcher():
    from agent.message_sanitization import is_exact_interrupt_placeholder

    for text in (
        _WAIT, "Operation interrupted.", "  Operation interrupted: retrying API call after error (retry 2/3).\n",
        "Operation interrupted: handling API error (APIConnectionError: connection refused).",
        "Operation interrupted during retry (empty response, attempt 1/3).",
        "Operation interrupted: waiting for the provider to recover (cycle 1/4).",
        "Operation interrupted: retrying empty response from model (retry 2/3).",
    ):
        assert is_exact_interrupt_placeholder(text), text
    for text in ("Operation interrupted is the error you saw; here is why.", "Done.", "", None,
                 "Operation interrupted.\n\nHere is the full answer anyway.",
                 "Operation interrupted: restart the app (your changes are saved).",
                 "Operation interrupted during retry (see the log).",
                 "Operation interrupted: handling API error (timeout).",
                 "Operation interrupted: handling API error (BadRequestError: line one\nline two)."):
        assert not is_exact_interrupt_placeholder(text), text


@pytest.mark.parametrize("text", [
    # Prism 3dfd05d9d52b repro: same-line prose after the template, message far past the 153-char cap.
    "Operation interrupted: handling API error (TimeoutError: the upstream operation timed out). The migration "
    "is still running on the primary database; do not restart the worker before you verify the replication lag "
    "and confirm that the pending transaction has committed (see the migration runbook).",
    "Operation interrupted: handling API error (TimeoutError: timed out). Retry later (see the runbook).",
    "Operation interrupted: handling API error (TimeoutError: " + "x" * 154 + ").",
])
def test_api_error_template_rejects_same_line_follow_up_prose(text):
    from agent.message_sanitization import is_exact_interrupt_placeholder

    assert not is_exact_interrupt_placeholder(text)


def test_api_error_template_accepts_capped_message_with_parentheses():
    from agent.message_sanitization import is_exact_interrupt_placeholder

    assert is_exact_interrupt_placeholder(
        "Operation interrupted: handling API error (RateLimitError: Error code: 429 (rate limited)).")
    assert is_exact_interrupt_placeholder(
        "Operation interrupted: handling API error (APIError: " + "y" * 150 + "...).")


@pytest.mark.parametrize("text", [
    "Operation interrupted: handling API error (TimeoutError).\n\nRetry the migration (see the runbook).",
    "Operation interrupted: handling API error (timeout).\n\nUse the fallback (recommended).",
])
def test_close_row_keeps_multiline_partial_text_shaped_like_the_api_error_template(text):
    msgs = _tool_tail()
    assert close_interrupted_tool_sequence(msgs, text) is True
    assert msgs[-1]["content"] == text and "display_kind" not in msgs[-1]


def test_close_row_keeps_partial_text_that_opens_with_the_words():
    text = "Operation interrupted is the error you saw; here is why."
    msgs = _tool_tail()
    assert close_interrupted_tool_sequence(msgs, text) is True
    assert msgs[-1]["content"] == text and "display_kind" not in msgs[-1]


def test_responses_replay_does_not_send_the_placeholder_from_native_message_items():
    from agent.codex_responses_adapter import _chat_messages_to_responses_input

    keep = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "kept"}]}
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "Operation interrupted.", "codex_message_items": [
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "Operation interrupted."}]}, keep]},
        {"role": "user", "content": "q2"},
    ]
    wire = json.dumps(_chat_messages_to_responses_input(canonicalize_replay_history(history)))
    assert "Operation interrupted" not in wire
    assert _INTERRUPTED_PLACEHOLDER in wire and "kept" in wire
    assert history[1]["codex_message_items"][0]["content"][0]["text"] == "Operation interrupted."
