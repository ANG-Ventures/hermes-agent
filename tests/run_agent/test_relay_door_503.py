"""The lane door's own 503 (``relay_error_hop: front``, t_ee435256).

Wire shape (harness log 2026-12-01 23:16 PT, standby drill, every pooled lane):
    HTTP 503, header Retry-After: 1
    {"error": "local_unavailable", "relay_error_class": "pool_pressure",
     "relay_error_hop": "front", "relay_error_cause": "local_unavailable"}

Before the fix each hop printed
    Model fallback (relay unavailable): claude-alr/claude-fable-5-2 -> claude-dtlr/claude-fable-5-2
    - relay unavailable: request refused (cause not stated), 23:16:37
six times in one chat, though the cause was in the body.

D-1: the banner names the door and its stated cause, once per turn.
"""

from __future__ import annotations

import datetime as _dt
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest

from agent import fallback_cause as fbc
from agent import fallback_events as fbe
from agent import fallback_policy as fp

TZ = _dt.timezone.utc
TS = _dt.datetime(2026, 12, 2, 7, 16, 37, tzinfo=TZ).timestamp()  # 23:16:37 PT, rendered in UTC here
HHMMSS = "07:16:37"
DOOR_BASE = "http://127.0.0.1:18790/v1"
DOOR_BODY = {"error": "local_unavailable", "relay_error_class": "pool_pressure",
             "relay_error_hop": "front", "relay_error_cause": "local_unavailable"}


def door_error(body=None, *, retry_after: str | None = "1", base: str = DOOR_BASE,
               status: int = 503) -> openai.APIStatusError:
    """The exact 503 the door sent, built the way the OpenAI SDK builds it
    (``body=data.get("error", data)``: the bare string ``local_unavailable``)."""
    body = DOOR_BODY if body is None else body
    req = httpx.Request("POST", f"{base}/chat/completions")
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    resp = httpx.Response(status, request=req, json=body, headers=headers)
    return openai.InternalServerError(f"Error code: {status} - {body}", response=resp,
                                      body=body.get("error", body))


def door_row(err=None, *, from_provider="claude-alr", to_provider="claude-elr"):
    ag = SimpleNamespace(_pending_fallback_error=None, _current_turn_id=None, session_id=None)
    fbe.stash_api_error(ag, err or door_error(), 503)
    row = fbe.build_row(ag, "failover", from_provider=from_provider,
                        from_model="claude-fable-5-2", to_provider=to_provider,
                        to_model="claude-fable-5-2", reason=None)
    row["ts"] = TS
    return row


def announce(ag, row, *, old_provider, new_provider):
    from agent.chat_completion_helpers import _emit_fallback_announce

    with patch("agent.fallback_policy._hms",
               side_effect=lambda ts, _tz: _dt.datetime.fromtimestamp(float(ts), TZ)):
        _emit_fallback_announce(ag, "claude-fable-5-2", "claude-fable-5-2", new_provider,
                                old_provider=old_provider, record_event=False,
                                reason=None, ledger_row=row)


def _agent():
    out: list = []
    ag = SimpleNamespace(
        _pending_quota_window=None, _pending_pool_scope=None, _pending_stream_error_reason=None,
        _last_fallback_announced=None, _last_fallback_event=None, context_compressor=None,
        _current_turn_id="s:1", _emit_status=out.append)
    return ag, out


DOOR_LINE = ("🔄 Model fallback (relays down): claude-alr/claude-fable-5-2 → "
             "claude-elr/claude-fable-5-2 — lane door 503 (local_unavailable): no relay behind "
             f"the door (ours, not Anthropic), {HHMMSS}")


def test_door_503_banner_names_the_door_and_its_cause():
    ag, out = _agent()
    announce(ag, door_row(), old_provider="claude-alr", new_provider="claude-elr")
    fbc.flush_banner(ag)
    assert out == [DOOR_LINE]
    assert "cause not stated" not in out[0]
    assert "Anthropic 503" not in out[0]


def test_door_episode_posts_one_line_per_turn_not_one_per_rung():
    ag, out = _agent()
    announce(ag, door_row(to_provider="claude-dtlr"), old_provider="claude-alr",
             new_provider="claude-dtlr")
    row2 = door_row(from_provider="claude-dtlr")
    announce(ag, row2, old_provider="claude-dtlr", new_provider="claude-elr")
    fbc.flush_banner(ag)
    assert out == [
        "🔄 Model fallback (relays down): fell back through 2 lanes to "
        "claude-elr/claude-fable-5-2 (from claude-alr/claude-fable-5-2) — lane door 503 "
        f"(local_unavailable): no relay behind the door (ours, not Anthropic), {HHMMSS}"]
    # Per-hop detail stays on each row (the route-change audit log keeps every hop).
    assert "claude-dtlr/claude-fable-5-2" in row2["notice_text"]


@pytest.mark.parametrize("cause,head,rider", [
    ("local_unavailable", "relays down",
     "lane door 503 (local_unavailable): no relay behind the door (ours, not Anthropic)"),
    ("studio_unavailable", "relays down",
     "lane door 503 (studio_unavailable): no relay behind the door (ours, not Anthropic)"),
    ("upstream_unavailable", "relays down",
     "lane door 503 (upstream_unavailable): no relay behind the door (ours, not Anthropic)"),
    ("studio-failover", "relays down",
     "lane door 503 (studio-failover): no relay behind the door (ours, not Anthropic)"),
    ("standby_drill", "standby drill",
     "planned standby drill, relays stopped on purpose (ours, not Anthropic)"),
    ("door says\nno", "relays down", 'lane door 503 ("door says no") (ours, not Anthropic)'),
    ("x" * 200, "relays down", f'lane door 503 ("{"x" * 59}…") (ours, not Anthropic)'),
])
def test_door_causes_render_short_label_and_rider(cause, head, rider):
    body = dict(DOOR_BODY, error=cause, relay_error_cause=cause)
    row = door_row(door_error(body))
    assert fp.head_label_override(row) == head
    assert fp.format_cause_rider(row, tz=TZ) == f"{rider}, {HHMMSS}"


def test_header_hop_and_cause_win_over_body():
    req = httpx.Request("POST", f"{DOOR_BASE}/chat/completions")
    resp = httpx.Response(503, request=req, json={"error": "unavailable"},
                          headers={"x-relay-error-hop": "front",
                                   "x-relay-error-cause": "standby_drill", "retry-after": "5"})
    err = openai.InternalServerError("Error code: 503", response=resp, body="unavailable")
    row = door_row(err)
    assert fp.head_label_override(row) == "standby drill"


def test_non_front_hop_keeps_old_rendering():
    body = dict(DOOR_BODY, relay_error_hop="relay")
    row = door_row(door_error(body))
    assert "door_cause" not in row
    assert fp.head_label_override(row) != "relays down"


def test_wait_notice_uses_the_same_door_words():
    ag = SimpleNamespace(provider="claude-alr", model="claude-fable-5-2",
                         _pending_fallback_error=None, _failover_cause=None,
                         _failover_carry=None, _current_turn_id=None, session_id=None)
    fbe.stash_api_error(ag, door_error(), 503)
    cause = fbc.peek(ag)
    assert cause is not None
    assert fbc.cause_text(ag, cause) == (
        "lane door 503 (local_unavailable): no relay behind the door (ours, not Anthropic)")
