"""The relay's refusal of a per-seat pin (t_d41de21a).

Wire shape (operator read 2026-12-05 15:36, pin header on the alr door, seat 0 drained):
    HTTP 503, x-pool-served-by: none
    {"error": "pinned sub unavailable: drain; a pinned request is never re-routed"}

Before the fix (gateway session 2026-12-05 14:54, two 503s 3 s apart, then the fallback):
    Model fallback (provider overloaded): claude-alx-12/claude-haiku-5-5 -> claude-dtlr/claude-fable-5-2
    - unclassified error (hop unknown, relay sent no seat), 14:54:30
    replying on claude-dtlr/claude-fable-5-2 (fallback: provider overloaded) - pinned route claude-alx-12/haiku

The head says the pinned seat is unavailable, the tail says why in words (never a seat, lane or
card: owner ruling 2026-10-17), and the refused pin is not re-sent before the fallback.
"""

from __future__ import annotations

import datetime as _dt
import time as _real_time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from agent import fallback_cause as fbc
from agent import fallback_events as fbe
from agent import fallback_policy as fp
from agent.error_classifier import FailoverReason, classify_api_error
from agent.route_reasons import PIN_REFUSAL_PHRASES

TZ = _dt.timezone.utc
TS = _dt.datetime(2026, 12, 5, 22, 54, 30, tzinfo=TZ).timestamp()
HHMMSS = "22:54:30"
ALR_BASE = "http://127.0.0.1:18790/v1"
PIN = "claude-alx-12"
DEST = "claude-dtlr"


def pin_body(why: str) -> dict:
    return {"error": f"pinned sub unavailable: {why}; a pinned request is never re-routed"}


def pin_error(body, *, status: int = 503, headers=None) -> openai.APIStatusError:
    """The 503 built the way the OpenAI SDK builds it (``body=data.get("error", data)``)."""
    req = httpx.Request("POST", f"{ALR_BASE}/chat/completions")
    resp = httpx.Response(status, request=req, json=body,
                          headers={"x-pool-served-by": "none", **(headers or {})})
    return openai.InternalServerError(f"Error code: {status} - {body}", response=resp,
                                      body=body.get("error", body))


def failover_row(err, reason):
    ag = SimpleNamespace(_pending_fallback_error=None, _current_turn_id=None, session_id=None)
    fbe.stash_api_error(ag, err, getattr(err, "status_code", None))
    row = fbe.build_row(ag, "failover", from_provider=PIN, from_model="claude-haiku-5-5",
                        to_provider=DEST, to_model="claude-fable-5-2", reason=reason)
    row["ts"] = TS
    return row


def _agent():
    out: list = []
    ag = SimpleNamespace(
        _pending_quota_window=None, _pending_pool_scope=None, _pending_stream_error_reason=None,
        _last_fallback_announced=None, _last_fallback_event=None, context_compressor=None,
        _current_turn_id="s:1", _emit_status=out.append)
    return ag, out


def banner(err) -> str:
    """The 🔄 line the gateway posts for this failover, end to end from the error."""
    from agent.chat_completion_helpers import _emit_fallback_announce

    reason = classify_api_error(err, provider=PIN, model="claude-haiku-5-5").reason
    row = failover_row(err, reason)
    ag, out = _agent()
    with patch("agent.fallback_policy._hms",
               side_effect=lambda ts, _tz: _dt.datetime.fromtimestamp(float(ts), TZ)):
        _emit_fallback_announce(ag, "claude-haiku-5-5", "claude-fable-5-2", DEST,
                                old_provider=PIN, record_event=False, reason=reason,
                                ledger_row=row)
    fbc.flush_banner(ag)
    assert len(out) == 1, out
    return out[0]


HEAD = f"🔄 Model fallback (pinned seat unavailable): {PIN}/claude-haiku-5-5 → {DEST}/claude-fable-5-2 — "


@pytest.mark.parametrize("why,tail", [
    ("drain", "pinned seat is set aside for maintenance"),
    ("quota_seat", "pinned seat is out of quota for every model"),
    ("quota_model", "pinned seat is out of quota for this model only"),
    ("ineligible", "pinned seat cannot take requests right now"),
    ("reserved_by:t_0123abcd", "pinned seat is reserved for other work"),
    ("unknown_sub", "pinned seat is not set up on our servers"),
    ("throttle", "pinned seat is held back by its new-account limits"),
    ("fable_reserved", "pinned seat is keeping the rest of its week for Fable"),
])
def test_pinned_refusal_banner_names_the_reason(why, tail):
    line = banner(pin_error(pin_body(why)))
    assert line.startswith(HEAD), line
    assert line.endswith(f"{tail}, {HHMMSS}") or line.startswith(HEAD + tail + ";"), line
    assert "provider overloaded" not in line and "unclassified" not in line
    # Owner ruling 2026-10-17: the tail names no seat, lane or card.
    tail_text = line[len(HEAD):]
    for word in ("t_0123abcd", "sub-vps", "claude-", "seat 12", "relay sent no seat"):
        assert word not in tail_text, line


def test_unknown_plain_token_reason_is_shown_in_words():
    line = banner(pin_error(pin_body("new_reason")))
    assert line == HEAD + f"pinned seat unavailable: new reason, {HHMMSS}"


@pytest.mark.parametrize("why", [
    "pinning unsupported",  # claude-pool: a dispatcher that cannot pin (no "; never re-routed")
    "held_by:t_0123abcd",  # could name a card
    "seat-12 offline",
    "Drained",
    "a_reason_longer_than_twenty_four",
])
def test_unknown_reason_that_is_not_a_plain_token_gets_no_tail(why):
    line = banner(pin_error({"error": f"pinned sub unavailable: {why}"}))
    assert line == HEAD + f"pinned seat unavailable, {HHMMSS}"


@pytest.mark.parametrize("body", [
    {"error": "upstream overloaded; previous error: pinned sub unavailable: drain"},
    {"error": {"message": "upstream overloaded", "last_error": "pinned sub unavailable: drain"}},
])
def test_marker_not_at_the_start_of_the_current_message_reads_as_today(body):
    err = pin_error(body)
    r = classify_api_error(err, provider=PIN, model="claude-haiku-5-5")
    assert r.reason is FailoverReason.overloaded
    line = banner(err)
    assert line.startswith("🔄 Model fallback (provider overloaded): "), line
    assert "pinned seat" not in line


def test_sdk_text_is_unwrapped_when_there_is_no_structured_body():
    from agent.error_classifier import pin_refusal_reason

    assert pin_refusal_reason(
        "Error code: 503 - {'error': 'pinned sub unavailable: drain; a pinned request is never re-routed'}"
    ) == "drain"
    assert pin_refusal_reason(
        "Error code: 503 - {'error': 'upstream overloaded; previous error: pinned sub unavailable: drain'}"
    ) is None
    assert pin_refusal_reason('{"error": {"message": "x", "last_error": "pinned sub unavailable: drain"}}') is None


def test_plain_503_reads_as_today():
    err = pin_error({"error": "upstream overloaded"})
    r = classify_api_error(err, provider=PIN, model="claude-haiku-5-5")
    assert r.reason is FailoverReason.overloaded
    line = banner(err)
    assert line.startswith("🔄 Model fallback (provider overloaded): "), line
    assert "pinned seat" not in line


@pytest.mark.parametrize("headers", [{}, {"x-relay-error-class": "conn", "x-relay-error-hop": "relay"}])
def test_pinned_refusal_classifies_pin_refused_fall_back_now(headers):
    r = classify_api_error(pin_error(pin_body("drain"), headers=headers),
                           provider=PIN, model="claude-haiku-5-5")
    assert r.reason is FailoverReason.pin_refused
    assert r.retryable is False and r.should_fallback is True
    assert r.should_rotate_credential is False


@pytest.mark.parametrize("why,words", [
    *((_why, f"pinned seat {phrase}") for _why, phrase in PIN_REFUSAL_PHRASES.items()),
    ("reserved_by:t_0123abcd", "pinned seat is reserved for other work"),
    ("new_reason", "pinned seat unavailable: new reason"),
    ("seat-12 offline", "pinned seat unavailable"),  # not a plain token: no tail
])
def test_the_away_reason_says_why_the_pin_was_refused(why, words):
    row = failover_row(pin_error(pin_body(why)), FailoverReason.pin_refused)
    away = fbc.away_fields(SimpleNamespace(), row, fp.head_label_override(row), (PIN, "claude-haiku-5-5"))
    # The note the model reads never carries a word the relay made up.
    assert away == {"why": words, "cause": words.partition(":")[0], "reset_at": None, "retry_at": None}


@pytest.mark.parametrize("why,stated,reset_in", [
    ("fable_reserved", {"retry_after_s": 3000.0}, 3000.0),
    ("quota_model", {"retry_after_s": 3000.0}, 3000.0),
    ("fable_reserved", {"retry_at": TS + 1200}, None),  # our bench does not lift it: no time
    ("drain", {"retry_after_s": 5.0}, None),  # paces retries, says nothing about the drain
])
def test_only_a_quota_refusals_retry_after_is_a_reset(why, stated, reset_in):
    row = {**failover_row(pin_error(pin_body(why)), FailoverReason.pin_refused), **stated}
    away = fbc.away_fields(SimpleNamespace(), row, fp.head_label_override(row), (PIN, "claude-haiku-5-5"))
    assert (away["reset_at"], away["retry_at"]) == (reset_in and TS + reset_in, None)


# ── no retry: the refused pin is not re-sent before the fallback ─────────

FB_CHAIN = [{"provider": DEST, "model": "claude-fable-5-2", "base_url": "http://127.0.0.1:18791/v1"}]


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.t0 = self.now

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += max(float(s), 0.01)

    def __getattr__(self, name):
        return getattr(_real_time, name)


def _mock_response(content: str):
    msg = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    return SimpleNamespace(choices=[choice], model="m", usage=None)


def _run_turn(raise_on_primary):
    from run_agent import AIAgent

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(api_key="k-abcdef123456", base_url=ALR_BASE, provider="claude-alr",
                        model="claude-haiku-5-5", quiet_mode=True, skip_context_files=True,
                        skip_memory=True, fallback_model=FB_CHAIN)
        agent.client = MagicMock()
        agent._api_max_retries = 3
    clock = _Clock()
    calls: list = []

    def fake_api_call(api_kwargs):
        calls.append(agent.provider)
        if agent.provider != DEST:
            raise raise_on_primary()
        return _mock_response("served on the fallback")

    fb_client = MagicMock()
    fb_client.api_key = "k-abcdef123456"
    fb_client._custom_headers = None
    fb_client.default_headers = None

    def _resolve(provider, model=None, **kw):
        fb_client.base_url = kw.get("explicit_base_url") or ALR_BASE
        return fb_client, model

    statuses: list = []
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_emit_status", side_effect=lambda m: statuses.append(str(m))),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("run_agent.OpenAI", return_value=MagicMock()),
        patch("agent.turn_recovery.time", clock),
        patch("agent.turn_interrupt_exit.time", clock),
        patch("agent.retry_utils.jittered_backoff", return_value=0.05),
        patch("agent.auxiliary_client.resolve_provider_client", side_effect=_resolve),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, calls, statuses


def test_pinned_refusal_falls_back_on_the_first_answer(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: {"model": {"announce_route_change": True}})
    result, calls, statuses = _run_turn(lambda: pin_error(pin_body("drain")))
    assert result["final_response"] == "served on the fallback"
    assert calls == ["claude-alr", DEST]  # one refused attempt, then the fallback
    assert not any("retrying" in s.lower() for s in statuses), statuses
    fallback_lines = [s for s in statuses if "Model fallback" in s]
    assert len(fallback_lines) == 1 and "(pinned seat unavailable)" in fallback_lines[0], statuses
    assert "pinned seat is set aside for maintenance" in fallback_lines[0]


def test_plain_503_still_retries_before_the_fallback():
    # Control for the test above: the same harness with an ordinary 503 re-sends first.
    result, calls, _ = _run_turn(lambda: pin_error({"error": "upstream overloaded"}))
    assert result["final_response"] == "served on the fallback"
    assert calls.count("claude-alr") >= 2, calls
