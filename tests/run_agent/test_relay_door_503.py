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


DOOR_LINE = ("🔄 Model fallback (our own servers were not answering): claude-alr/claude-fable-5-2 → "
             "claude-elr/claude-fable-5-2 — 503 local unavailable "
             f"(ours, not Anthropic), {HHMMSS}")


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
        "🔄 Model fallback (our own servers were not answering): fell back through 2 lanes to "
        "claude-elr/claude-fable-5-2 (from claude-alr/claude-fable-5-2) — 503 local "
        f"unavailable (ours, not Anthropic), {HHMMSS}"]
    # Per-hop detail stays on each row (the route-change audit log keeps every hop).
    assert "claude-dtlr/claude-fable-5-2" in row2["notice_text"]


@pytest.mark.parametrize("cause,head,rider", [
    ("local_unavailable", "our own servers were not answering",
     "503 local unavailable (ours, not Anthropic)"),
    ("studio_unavailable", "our own servers were not answering",
     "503 studio unavailable (ours, not Anthropic)"),
    ("upstream_unavailable", "our own servers were not answering",
     "503 upstream unavailable (ours, not Anthropic)"),
    ("studio-failover", "our own servers were not answering",
     "503 studio failover (ours, not Anthropic)"),
    ("standby_drill", "standby drill",
     "planned standby drill, relays stopped on purpose (ours, not Anthropic)"),
    ("door says\nno", "our own servers were not answering", '503 "door says no" (ours, not Anthropic)'),
    ("x" * 200, "our own servers were not answering", f'503 "{"x" * 59}…" (ours, not Anthropic)'),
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
    assert fp.head_label_override(row) != "our own servers were not answering"


def test_wait_notice_uses_the_same_door_words():
    ag = SimpleNamespace(provider="claude-alr", model="claude-fable-5-2",
                         _pending_fallback_error=None, _failover_cause=None,
                         _failover_carry=None, _current_turn_id=None, session_id=None)
    fbe.stash_api_error(ag, door_error(), 503)
    cause = fbc.peek(ag)
    assert cause is not None
    assert fbc.cause_text(ag, cause) == (
        "503 local unavailable (ours, not Anthropic)")


# ── D-2: the door 503 is waited out on the SAME route ─────────────────────
#
# The door sends Retry-After: 1 and re-probes its upstreams every 2 s; a relay standby
# autostart needs ~30 s. Before the fix: 2 attempts ~1 s apart, then failover to every
# sibling pooled lane behind the same door, all answering the same 503.

import re
import time as _real_time
from unittest.mock import MagicMock

from agent.error_classifier import FailoverReason, classify_api_error

FB_CHAIN = [
    # Same lane, another model: behind the same door.
    {"provider": "claude-alr", "model": "claude-opus-5-5", "base_url": DOOR_BASE},
    # Sibling pooled lanes on the same door host.
    {"provider": "claude-dtlr", "model": "claude-fable-5-2", "base_url": "http://127.0.0.1:18791/v1"},
    {"provider": "claude-btpr", "model": "claude-fable-5-2", "base_url": "http://127.0.0.1:18792/v1"},
    # The credit lane: not a pooled door lane (family e), so a different transport.
    {"provider": "claude-elr", "model": "claude-fable-5-2", "base_url": "http://127.0.0.1:18793/v1"},
    {"provider": "openrouter", "model": "fallback-model", "base_url": "https://openrouter.ai/api/v1"},
]


class _Clock:
    """Injected clock for turn_recovery: ``sleep`` advances it, so a 90 s door episode runs in ms."""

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


def _make_agent():
    from run_agent import AIAgent

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(api_key="k-abcdef123456", base_url=DOOR_BASE, provider="claude-alr",
                        model="claude-fable-5-2", quiet_mode=True, skip_context_files=True,
                        skip_memory=True, fallback_model=FB_CHAIN)
        agent.client = MagicMock()
        agent._api_max_retries = 3
        return agent


def _run(agent, fake_api_call, clock, *, door_wait_s=90.0):
    fb_client = MagicMock()
    fb_client.api_key = "k-abcdef123456"
    fb_client._custom_headers = None
    fb_client.default_headers = None

    def _resolve(provider, model=None, **kw):
        fb_client.base_url = kw.get("explicit_base_url") or DOOR_BASE
        return fb_client, model

    statuses: list = []
    activate = MagicMock(wraps=agent._try_activate_fallback)
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_try_activate_fallback", activate),
        patch.object(agent, "_emit_status", side_effect=lambda m: statuses.append(str(m))),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("run_agent.OpenAI", return_value=MagicMock()),
        patch("agent.turn_recovery.time", clock),
        patch("agent.turn_interrupt_exit.time", clock),
        # create=True so the contract runs (RED) on a tree without the fix.
        patch("agent.fallback_wiring.relay_door_wait_s", return_value=door_wait_s, create=True),
        patch("agent.retry_utils.jittered_backoff", return_value=0.05),
        patch("agent.auxiliary_client.resolve_provider_client", side_effect=_resolve),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, activate, statuses


def test_door_503_classifies_relay_door_down():
    r = classify_api_error(door_error(), provider="claude-alr", model="claude-fable-5-2")
    assert r.reason is FailoverReason.relay_door_down
    assert r.retryable is True and r.should_rotate_credential is False
    # A non-front hop with the same status keeps its old class.
    other = classify_api_error(door_error(dict(DOOR_BODY, relay_error_hop="relay")),
                               provider="claude-alr", model="claude-fable-5-2")
    assert other.reason is not FailoverReason.relay_door_down


def test_door_503_for_30s_then_200_completes_on_the_primary_with_no_route_change():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if clock.now - clock.t0 < 30.0:
            raise door_error()
        return _mock_response("served by fable after the relays came back")

    result, activate, statuses = _run(agent, fake_api_call, clock)
    assert result["completed"] is True
    assert result["final_response"] == "served by fable after the relays came back"
    assert set(calls) == {("claude-alr", "claude-fable-5-2")}
    assert len(calls) >= 10  # polled every 2 s for 30 s, not 2 tries in 1 s
    activate.assert_not_called()
    assert agent._fallback_activated is False
    assert statuses == [
        "⏳ our own servers are not answering, waiting up to 90s to retry claude-alr/claude-fable-5-2: 503 local "
        "unavailable (ours, not Anthropic)"]


def test_door_503_past_the_budget_fails_over_once_to_the_first_non_door_route(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: {"model": {"announce_route_change": True}})
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if agent.provider != "claude-elr":
            raise door_error()
        return _mock_response("served by the credit lane")

    result, activate, statuses = _run(agent, fake_api_call, clock)
    assert result["final_response"] == "served by the credit lane"
    assert calls[-1] == ("claude-elr", "claude-fable-5-2")
    assert set(calls[:-1]) == {("claude-alr", "claude-fable-5-2")}  # no sibling pooled lane
    assert 88.0 <= clock.now - clock.t0 <= 96.0  # waited the 90 s budget first
    assert activate.call_count == 1
    assert activate.call_args.kwargs.get("reason") is FailoverReason.relay_door_down
    fallback_lines = [s for s in statuses if "Model fallback" in s]
    assert len(fallback_lines) == 1
    assert re.fullmatch(
        r"🔄 Model fallback \(our own servers were not answering\): claude-alr/claude-fable-5-2 → "
        r"claude-elr/claude-fable-5-2( · context window \S+)? — 503 local unavailable "
        r"\(ours, not Anthropic\)(; .*)?, \d\d:\d\d:\d\d(-[\d:]+)?", fallback_lines[0]), \
        fallback_lines[0]
    assert all("cause not stated" not in s for s in statuses)


def test_door_wait_kill_switch_zero_fails_over_at_once():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if agent.provider != "claude-elr":
            raise door_error()
        return _mock_response("served by the credit lane")

    result, activate, _ = _run(agent, fake_api_call, clock, door_wait_s=0.0)
    assert result["final_response"] == "served by the credit lane"
    assert calls == [("claude-alr", "claude-fable-5-2"), ("claude-elr", "claude-fable-5-2")]
    assert clock.now == clock.t0


def test_door_wait_config_key_defaults_on():
    from agent import fallback_wiring as fw

    with patch.object(fw, "_raw_config", return_value={}):
        assert fw.relay_door_wait_s() == 90.0
    with patch.object(fw, "_raw_config", return_value={"fallback": {"relay_door_wait_s": 0}}):
        assert fw.relay_door_wait_s() == 0.0


def test_aux_caller_waits_out_the_door_on_the_same_route():
    from agent import auxiliary_client as aux

    waits: list = []
    replies = [door_error(), door_error(), "summary"]

    def call():
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    with (
        patch.object(aux, "_relay_drain_sleep", side_effect=waits.append),
        patch("agent.fallback_wiring.relay_door_wait_s", return_value=90.0, create=True),
    ):
        assert aux._call_through_relay_drain(call, "compression") == "summary"
    assert waits == [2.0, 2.0]  # Retry-After 1 clamped to the 2 s floor


def test_lcm_door_past_the_wait_never_counts_toward_the_summary_circuit():
    from plugins.context_engine.lcm import escalation

    breaker = escalation.SummaryCircuitBreaker()
    text = "conversation detail and decisions. " * 400
    with patch("agent.auxiliary_client.call_llm", side_effect=door_error()) as call:
        with pytest.raises(escalation.SummaryRelayDrainingError):
            escalation.summarize_with_escalation(
                text, source_tokens=4000, token_budget=500, circuit_breaker=breaker)
    assert breaker._failures == {} and breaker._open_until == {}
    assert call.call_count == 1  # no L2 on the same door, no L3 truncation


# ── Each refusal kind keeps its own budget (Prism P2 3e8d206c539a, t_3fc72d31) ──
# A relay deploy is drain refusals (up to ~30 s) and then the door's 503 once the relay is
# gone. Before the fix both waits measured from the first refusal of either kind, so the
# drain seconds came off the door's 90 s budget (and the door's off the drain's).

DRAIN_BODY = {"error": "draining-for-deploy", "retry_after": 15,
              "relay_error_class": "pool_pressure", "relay_error_hop": "relay",
              "relay_error_cause": "deploy-drain"}


def drain_error(*, retry_after: str = "5") -> openai.APIStatusError:
    """The relay's deploy-drain 503 (hop relay), built the way the OpenAI SDK builds it."""
    return door_error(DRAIN_BODY, retry_after=retry_after)


def test_drain_then_door_gives_the_door_its_full_budget():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        t = clock.now - clock.t0
        if t < 25.0:
            raise drain_error()
        if t < 25.0 + 80.0:
            raise door_error()
        return _mock_response("served after the relay deploy")

    with patch("agent.fallback_wiring.relay_drain_wait_s", return_value=300.0):
        result, activate, _ = _run(agent, fake_api_call, clock)
    assert result["completed"] is True
    assert result["final_response"] == "served after the relay deploy"
    assert set(calls) == {("claude-alr", "claude-fable-5-2")}
    activate.assert_not_called()
    assert agent._fallback_activated is False
    assert clock.now - clock.t0 >= 105.0


def test_door_then_drain_gives_the_drain_its_full_budget():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        t = clock.now - clock.t0
        if t < 60.0:
            raise door_error()
        if t < 60.0 + 25.0:
            raise drain_error()
        return _mock_response("served after the drain")

    # A 30 s drain budget: on one shared timer the drain would start 60 s in and fail over.
    with patch("agent.fallback_wiring.relay_drain_wait_s", return_value=30.0):
        result, activate, _ = _run(agent, fake_api_call, clock)
    assert result["final_response"] == "served after the drain"
    assert set(calls) == {("claude-alr", "claude-fable-5-2")}
    activate.assert_not_called()


def test_aux_caller_drain_then_door_gives_the_door_its_full_budget():
    from agent import auxiliary_client as aux

    clock = _Clock()

    def call():
        t = clock.now - clock.t0
        if t < 25.0:
            raise drain_error()
        if t < 25.0 + 80.0:
            raise door_error()
        return "summary"

    with (
        patch.object(aux, "time", clock),
        patch.object(aux, "_relay_drain_sleep", side_effect=clock.sleep),
        patch("agent.fallback_wiring.relay_drain_wait_s", return_value=300.0),
        patch("agent.fallback_wiring.relay_door_wait_s", return_value=90.0, create=True),
    ):
        assert aux._call_through_relay_drain(call, "compression") == "summary"
    assert clock.now - clock.t0 >= 105.0


def test_aux_caller_async_door_then_drain_gives_the_drain_its_full_budget():
    import asyncio

    from agent import auxiliary_client as aux

    clock = _Clock()

    async def call():
        t = clock.now - clock.t0
        if t < 60.0:
            raise door_error()
        if t < 60.0 + 25.0:
            raise drain_error()
        return "summary"

    async def _sleep(s):
        clock.sleep(s)

    with (
        patch.object(aux, "time", clock),
        patch.object(aux, "_arelay_drain_sleep", side_effect=_sleep),
        patch("agent.fallback_wiring.relay_drain_wait_s", return_value=30.0),
        patch("agent.fallback_wiring.relay_door_wait_s", return_value=90.0, create=True),
    ):
        assert asyncio.run(aux._acall_through_relay_drain(call, "compression")) == "summary"


# ── One clock per refusal kind for the whole episode (Prism P2 eb7c2006a4f3, t_a0adc74a) ──
# #647 restarted the timer on every kind change, so a route that alternated drain and door
# refusals got a fresh budget on each switch and never failed over. Each kind now resumes its
# own clock: the episode ends by the two budgets combined (300 + 90 s here).

_CAP_CALLS = 400  # on the unfixed tree the wait never ends; stop the fake there


def test_alternating_drain_and_door_fails_over_by_the_two_budgets_combined():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if agent.provider == "claude-elr":
            return _mock_response("served by the credit lane")
        if len(calls) > _CAP_CALLS:
            return _mock_response("primary never gave up")
        raise drain_error(retry_after="15") if len(calls) % 2 else door_error()

    with patch("agent.fallback_wiring.relay_drain_wait_s", return_value=300.0):
        result, activate, _ = _run(agent, fake_api_call, clock)
    assert result["final_response"] == "served by the credit lane"
    assert activate.call_count == 1
    assert clock.now - clock.t0 <= 390.0


def test_door_drain_door_resumes_the_first_door_clock():
    agent, clock = _make_agent(), _Clock()
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if agent.provider == "claude-elr":
            return _mock_response("served by the credit lane")
        if len(calls) > _CAP_CALLS:
            return _mock_response("primary never gave up")
        t = clock.now - clock.t0
        if 60.0 <= t < 85.0:
            raise drain_error()
        raise door_error()

    with patch("agent.fallback_wiring.relay_drain_wait_s", return_value=300.0):
        result, activate, _ = _run(agent, fake_api_call, clock)
    assert result["final_response"] == "served by the credit lane"
    # ~60 s of door, 25 s of drain, then the door's remaining ~30 s (not a fresh 90 s).
    assert 110.0 <= clock.now - clock.t0 <= 120.0


def test_aux_caller_alternating_drain_and_door_gives_up_by_the_two_budgets_combined():
    from agent import auxiliary_client as aux

    clock = _Clock()
    n = [0]

    def call():
        n[0] += 1
        if n[0] > _CAP_CALLS:
            return "never gave up"
        raise drain_error(retry_after="15") if n[0] % 2 else door_error()

    with (
        patch.object(aux, "time", clock),
        patch.object(aux, "_relay_drain_sleep", side_effect=clock.sleep),
        patch("agent.fallback_wiring.relay_drain_wait_s", return_value=300.0),
        patch("agent.fallback_wiring.relay_door_wait_s", return_value=90.0, create=True),
    ):
        with pytest.raises(openai.APIStatusError):
            aux._call_through_relay_drain(call, "compression")
    assert clock.now - clock.t0 <= 390.0
