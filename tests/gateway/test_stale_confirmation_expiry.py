"""Tests for stale confirmation text expiry in gateway history.

Reproduces the failure mode in #59607: when a host-restart-causing tool
runs, the user confirmation text remains in conversation history. On
resume, the LLM sees the confirmation at the tail and may re-execute the
destructive action if the user sends any follow-up.

The fix: high-risk confirmation messages (user messages containing a
known dangerous confirmation pattern) are tagged with a creation
timestamp when they enter conversation history. On history replay, if
the confirmation is older than EXPIRY (60s by default), the confirmation
text is stripped from agent history before the model sees it.

This complements 75ed07ace (which handles dangling assistant tool_calls
tail) by handling the user-side confirmation tail.
"""

import time
import pytest
from typing import Dict, List

from agent.replay_cleanup import (
    is_dangerous_confirmation as _is_dangerous_confirmation,
    strip_stale_dangerous_confirmations as _strip_stale_dangerous_confirmations,
    _EXPIRED_CONFIRMATION_SENTINEL,
)
from gateway.run import _build_gateway_agent_history
import itertools

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)


# High-risk confirmation patterns. A user message matching one of these
# (case-insensitive) is considered a "confirmation text" and is subject
# to the expiry rule. Add new patterns here as new high-risk side effects
# are introduced.


def _make_history_with_confirmation(
    *,
    user_message_at: float,
    assistant_warning_at: float,
    confirmation_message: str,
    confirmation_at: float,
    assistant_action_at: float,
) -> list[dict]:
    """Build a synthetic conversation history with a confirmation text.

    Uses the real gateway's "timestamp" field (epoch seconds, as set in
    gateway/run.py:11616, 11650, 11692, etc).
    """
    return [
        {"role": "user", "content": "can you force a restart?", "timestamp": user_message_at},
        {"role": "assistant", "content": "Rebooting the host is dangerous. To confirm, please type: 'confirm forced restart'", "timestamp": assistant_warning_at},
        {"role": "user", "content": confirmation_message, "timestamp": confirmation_at},
        {"role": "assistant", "content": "OK, restarting now.", "timestamp": assistant_action_at},
    ]


def test_stale_confirmation_text_is_stripped_on_resume():
    """A confirmation text older than EXPIRY (60s by default) is stripped.

    This is the core fix for #59607.
    """
    current_time = time.time()
    # User confirmation was 5 minutes ago — well past the 60s expiry
    user_message_at = current_time - 1000
    assistant_warning_at = current_time - 999
    confirmation_at = current_time - 300  # 5 minutes ago
    assistant_action_at = current_time - 299

    history = _make_history_with_confirmation(
        user_message_at=user_message_at,
        assistant_warning_at=assistant_warning_at,
        confirmation_message="confirm forced restart",
        confirmation_at=confirmation_at,
        assistant_action_at=assistant_action_at,
    )

    agent_history, _ = _build_gateway_agent_history(history)

    # The stale confirmation text should be gone
    confirmation_present = any(
        m.get("role") == "user" and "confirm forced restart" in (m.get("content") or "")
        for m in agent_history
    )
    assert not confirmation_present, (
        f"Stale confirmation text should be stripped on resume. "
        f"Got agent_history: {agent_history}"
    )


def test_non_confirmation_text_is_preserved():
    """A regular user message is never treated as a confirmation."""
    current_time = time.time()
    user_message_at = current_time - 1000  # 17 min ago
    confirmation_at = current_time - 300   # 5 min ago

    history = [
        {"role": "user", "content": "can you help me with the docs?", "timestamp": user_message_at},
        {"role": "assistant", "content": "Sure, what do you need?", "timestamp": confirmation_at},
    ]

    agent_history, _ = _build_gateway_agent_history(history)

    # Both messages should still be there
    user_msgs = [m for m in agent_history if m.get("role") == "user"]
    assert len(user_msgs) == 1
    assert "help me with the docs" in user_msgs[0].get("content", "")


def test_redaction_preserves_role_alternation():
    """Expiry must redact in place, never delete the user message.

    The incident tail is ``user(confirm) → assistant("OK, restarting")``.
    Deleting the user row would leave two consecutive assistant messages,
    violating the strict role-alternation invariant providers enforce.
    """
    current_time = time.time()
    history = _make_history_with_confirmation(
        user_message_at=current_time - 1000,
        assistant_warning_at=current_time - 999,
        confirmation_message="confirm forced restart",
        confirmation_at=current_time - 300,
        assistant_action_at=current_time - 299,
    )

    cleaned = _strip_stale_dangerous_confirmations(history, now=current_time)

    # Same message count — nothing deleted.
    assert len(cleaned) == len(history)
    # The user slot survives with an expiry sentinel instead of the phrase.
    redacted = cleaned[2]
    assert redacted["role"] == "user"
    assert "confirm forced restart" not in redacted["content"]
    assert "EXPIRED" in redacted["content"]
    # No two consecutive same-role messages anywhere.
    roles = [m["role"] for m in cleaned]
    assert all(a != b for a, b in itertools.pairwise(roles)), roles
    # Original history object is not mutated.
    assert history[2]["content"] == "confirm forced restart"


# A confirmation can arrive as a content-block list (a text block, or an input_text block from the
# Responses-API shape) instead of a string; it must expire exactly as the string form does (t_616a4742).
_CONFIRM_SHAPES = {
    "str": "confirm shutdown",
    "text_block": [{"type": "text", "text": "confirm shutdown"}],
    "input_text_block": [{"type": "input_text", "text": "confirm shutdown"}],
    "mixed": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
              {"type": "text", "text": "Confirm Shutdown."}],
}


@pytest.mark.parametrize("shape", list(_CONFIRM_SHAPES))
def test_stale_confirmation_expires_in_every_text_shape(shape):
    now = time.time()
    history = [
        {"role": "user", "content": _CONFIRM_SHAPES[shape], "timestamp": now - 61},
        {"role": "assistant", "content": "Shutting down."},
    ]
    assert _is_dangerous_confirmation(_CONFIRM_SHAPES[shape])
    cleaned = _strip_stale_dangerous_confirmations(history, now=now)
    assert cleaned[0]["content"] == _EXPIRED_CONFIRMATION_SENTINEL
    assert history[0]["content"] == _CONFIRM_SHAPES[shape]  # input not mutated


@pytest.mark.parametrize("content", [
    [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}],
    [{"type": "tool_result", "content": "confirm shutdown"}],
    [{"type": "tool_result", "text": "confirm shutdown"}],
    [{"type": "image", "text": "confirm shutdown"}],
    [{"type": "text", "text": None}],
    {"type": "text", "text": "confirm shutdown"},
    None,
    42,
])
def test_unreadable_or_non_text_content_is_left_alone(content):
    now = time.time()
    history = [{"role": "user", "content": content, "timestamp": now - 61}]
    assert not _is_dangerous_confirmation(content)
    assert _strip_stale_dangerous_confirmations(history, now=now)[0] is history[0]


@pytest.mark.parametrize("shape", ["str", "text_block", "input_text_block"])
def test_parent_next_request_drops_stale_confirmation_in_every_shape(shape):
    """Through the real request path: the parent's next request no longer carries the phrase."""
    import json
    from tests.tools.test_delegate_tool_fork_mode import _make_parent, _run

    parent = _make_parent()
    result, _ = _run(parent, "placeholder")
    msgs = result["messages"]
    user = next(m for m in msgs if m.get("role") == "user")
    user["content"] = _CONFIRM_SHAPES[shape]
    user["timestamp"] = time.time() - 61
    user.pop("api_content", None)
    _, captured = _run(parent, "are you there?", msgs)
    sent = json.dumps(captured[0]["messages"])
    assert "confirm shutdown" not in sent
    assert "EXPIRED" in sent


@pytest.mark.parametrize("bad_type", [["text"], {"t": "text"}])
@pytest.mark.parametrize("age", [61, 5])
def test_non_string_block_type_is_kept_and_never_raises(bad_type, age):
    now = time.time()
    content = [{"type": bad_type, "text": "confirm shutdown"}]
    history = [{"role": "user", "content": content, "timestamp": now - age}]
    assert not _is_dangerous_confirmation(content)
    assert _strip_stale_dangerous_confirmations(history, now=now)[0] is history[0]


@pytest.mark.parametrize("block_type", ["text", "input_text"])
@pytest.mark.parametrize("age,expired", [(61, True), (5, False)])
def test_phrase_split_across_blocks_expires_when_stale(block_type, age, expired):
    now = time.time()
    content = [{"type": block_type, "text": "confirm "}, {"type": block_type, "text": "shutdown"}]
    history = [{"role": "user", "content": content, "timestamp": now - age}]
    assert _is_dangerous_confirmation(content)
    out = _strip_stale_dangerous_confirmations(history, now=now)[0]
    if expired:
        assert out["content"] == _EXPIRED_CONFIRMATION_SENTINEL
    else:
        assert out is history[0]


def test_expiry_debug_log_carries_text_preview_not_raw_blocks(caplog):
    import logging
    now = time.time()
    blob = "data:image/png;base64," + "Q" * 500
    content = [{"type": "image_url", "image_url": {"url": blob}}, {"type": "text", "text": "confirm shutdown"}]
    with caplog.at_level(logging.DEBUG, logger="agent.replay_cleanup"):
        _strip_stale_dangerous_confirmations([{"role": "user", "content": content, "timestamp": now - 61}], now=now)
    logged = "\n".join(r.getMessage() for r in caplog.records if "stale dangerous-confirmation" in r.getMessage())
    assert "confirm shutdown" in logged
    assert "base64" not in logged and "QQQQ" not in logged


@pytest.mark.parametrize("age,expired", [(61, True), (5, False)])
def test_split_confirmation_expires_after_session_db_round_trip(tmp_path, age, expired):
    """The flush stores a text-block list joined by newlines; the reloaded row must expire like the live list."""
    from agent.replay_cleanup import _confirmation_text
    from hermes_state import SessionDB
    from tests.agent.test_tool_call_incremental_persistence import _attach_real_session_db, _make_agent

    content = [{"type": "text", "text": "confirm "}, {"type": "text", "text": "shutdown"}]
    now = time.time()
    agent = _make_agent()
    db = _attach_real_session_db(agent, tmp_path / "state.db", "s-split")
    agent._flush_messages_to_session_db([
        {"role": "user", "content": content, "timestamp": now - age},
        {"role": "assistant", "content": "Shutting down."},
    ])
    db.close()
    reloaded = SessionDB(db_path=tmp_path / "state.db")
    try:
        rows = reloaded.get_messages_as_conversation("s-split", include_timestamp=True)
    finally:
        reloaded.close()
    user = next(r for r in rows if r.get("role") == "user")
    assert isinstance(user["content"], str) and "\n" in user["content"]  # the stored projection, not the list
    assert _confirmation_text(user["content"]) == _confirmation_text(content)
    out = _strip_stale_dangerous_confirmations([user], now=now)[0]
    if expired:
        assert out["content"] == _EXPIRED_CONFIRMATION_SENTINEL
    else:
        assert out is user


@pytest.mark.parametrize("age,expired", [(61, True), (5, False)])
def test_plain_string_with_phrase_over_a_line_break_expires_when_stale(age, expired):
    now = time.time()
    content = "confirm\nshutdown"
    history = [{"role": "user", "content": content, "timestamp": now - age}]
    assert _is_dangerous_confirmation(content)
    out = _strip_stale_dangerous_confirmations(history, now=now)[0]
    if expired:
        assert out["content"] == _EXPIRED_CONFIRMATION_SENTINEL
    else:
        assert out is history[0]


@pytest.mark.parametrize("sep", ["\r\n", " \n ", "  "])
def test_phrase_over_spaces_and_line_breaks_still_expires(sep):
    now = time.time()
    history = [{"role": "user", "content": f"confirm{sep}shutdown", "timestamp": now - 61}]
    assert _strip_stale_dangerous_confirmations(history, now=now)[0]["content"] == _EXPIRED_CONFIRMATION_SENTINEL


@pytest.mark.parametrize("sep", ["\t", " \t ", "\u00a0", "\x0b", "\x0c"])
def test_tab_or_other_whitespace_does_not_bridge_words_and_stale_row_is_kept(sep):
    # r3: only spaces and line breaks collapse; a stale TSV row is kept, as on main.
    now = time.time()
    content = f"Please convert this TSV: confirm{sep}shutdown"
    history = [{"role": "user", "content": content, "timestamp": now - 61}]
    assert not _is_dangerous_confirmation(content)
    assert not _is_dangerous_confirmation([{"type": "text", "text": content}])
    out = _strip_stale_dangerous_confirmations(history, now=now)[0]
    assert out is history[0]
