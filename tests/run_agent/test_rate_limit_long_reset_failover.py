"""t_b7884174: a 429 whose stated reset is far beyond the turn budget fails over at once.

MEASURED 2026-12-15 (Studio default gateway, logs/agent.log, session
20261008_184838_dbe0955f, provider claude-alx-26, model claude-mythos-5-2)::

    01:22:46 API call failed (attempt 1/3) error_type=RateLimitError ... HTTP 429
    01:22:46 Honoring server Retry-After=600.0s (reason=rate_limit, attempt=2/3)
    01:22:46 Retrying API call in 600.0s (attempt 1/3)
    01:32:46 No first byte ... within the fallback wall budget (600s); cutting the attempt.
    01:32:46 API call failed (attempt 2/3, not retryable) error_type=FallbackWallBudgetExceeded
    01:32:50 Fallback activated: claude-mythos-5-2 -> claude-fable-5-2 (claude-dtlr)

The 429 said ``retry-after: 375875`` (4.3 days) and
``anthropic-ratelimit-unified-reset: 1797703200``. The session's credential pool
still listed an available entry, so the eager rate-limit fallback deferred to
"pool rotation may recover", the first 429 took the pool's retry-once step, and
the loop slept the 600 s cap. The failover was then recorded as a wall-budget
cut, not a rate limit, so nothing benched the primary and the next turn paid
the same 10 minutes.

Rig: the real ``run_conversation`` loop (same shape as
test_cpa_transient_429_retry.py), a fake clock so every sleep is recorded, not
served, and a two-entry credential pool that reports an available entry.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import hermes_time
from agent.error_classifier import FailoverReason
from run_agent import AIAgent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

PRIMARY = "claude-alx-26"
PRIMARY_URL = "http://100.96.183.86:18801/v1"
MSG = "This request would exceed your account's rate limit. Please try again later."


def _measured_headers(now: float, retry_after: int = 375875) -> dict:
    """The 429's headers from the measured row (state/fallback-unclassified.jsonl,
    01:35:24), with the reset epochs moved to the same distance from ``now``."""
    reset = int(now + retry_after)
    return {
        "anthropic-ratelimit-unified-fallback": "available",
        "anthropic-ratelimit-unified-representative-claim": "seven_day_overage_included",
        "anthropic-ratelimit-unified-overage-disabled-reason": "out_of_credits",
        "anthropic-ratelimit-unified-7d_oi-utilization": "1.0",
        "anthropic-ratelimit-unified-7d_oi-reset": str(reset),
        "anthropic-ratelimit-unified-7d-reset": str(reset),
        "anthropic-ratelimit-unified-7d-status": "allowed",
        "retry-after": str(retry_after),
        "anthropic-ratelimit-unified-overage-status": "rejected",
        "anthropic-ratelimit-unified-5h-status": "allowed",
        "anthropic-ratelimit-unified-reset": str(reset),
        "anthropic-ratelimit-unified-5h-utilization": "0.67",
        "anthropic-ratelimit-unified-5h-reset": str(int(now + 3600)),
        "anthropic-ratelimit-unified-7d_oi-status": "rejected",
        "anthropic-ratelimit-unified-7d-utilization": "0.64",
        "anthropic-ratelimit-unified-status": "rejected",
    }


class RateLimitError(Exception):
    """Shape of the SDK 429 the loop saw (name kept: the ledger keys on it)."""

    def __init__(self, headers: dict):
        super().__init__(f"Error code: 429 - {{'type': 'error', 'error': {{'type': "
                         f"'rate_limit_error', 'message': \"{MSG}\"}}}}")
        self.status_code = 429
        self.body = {"type": "error", "error": {"type": "rate_limit_error", "message": MSG}}
        self.response = SimpleNamespace(status_code=429, headers=headers,
                                        json=lambda: self.body)


class _Entry(SimpleNamespace):
    model_cooldowns: dict = {}
    auth_type = "api_key"
    access_token = ""


class _Pool:
    """Two relay keys for one seat; both report available (the measured state:
    "Restore re-selected pool entry 2ba6ce (CLAUDE_API_PROXY_F26_KEY)")."""

    provider = ""

    def __init__(self):
        self._entries = [_Entry(id="a", runtime_api_key="k1", last_status=None, priority=0,
                                label="F26", base_url=PRIMARY_URL),
                         _Entry(id="b", runtime_api_key="k2", last_status=None, priority=1,
                                label="F26b", base_url=PRIMARY_URL)]
        self.rotations = 0

    def has_available(self):
        return True

    def entries(self):
        return list(self._entries)

    def current(self):
        return self._entries[0]

    def next_available_at(self):
        return None

    def mark_exhausted_and_rotate(self, **_kw):
        self.rotations += 1
        return None  # nothing usable to rotate to


def _response(content: str):
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice], model="claude-fable-5-2", usage=None)


def _make_agent(statuses: list, *, fallback: bool = True) -> AIAgent:
    chain = [{"provider": "openrouter", "model": "fallback/model",
              "base_url": "https://fallback.example/v1"}] if fallback else None
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="k1", base_url=PRIMARY_URL, provider=PRIMARY, model="claude-mythos-5-2",
            quiet_mode=True, skip_context_files=True, skip_memory=True, fallback_model=chain,
            status_callback=lambda kind, message: statuses.append((kind, message)),
        )
    agent.api_mode = "chat_completions"
    agent._api_max_retries = 3
    agent._credential_pool = _Pool()
    return agent


def _fallback_client() -> MagicMock:
    client = MagicMock()
    client.api_key = "fallback-key"
    client.base_url = "https://fallback.example/v1"
    client._custom_headers = None
    client.default_headers = None
    return client


class _FakeClock:
    """``time`` stand-in: ``sleep`` advances a frozen clock and is recorded."""

    def __init__(self, sleeps: list):
        import time as _real

        self._real, self._offset, self._sleeps = _real, 0.0, sleeps
        self._t0, self._m0, self._p0 = _real.time(), _real.monotonic(), _real.perf_counter()

    def time(self):
        return self._t0 + self._offset

    def monotonic(self):
        return self._m0 + self._offset

    def perf_counter(self):
        return self._p0 + self._offset

    def sleep(self, secs):
        self._sleeps.append(float(secs))
        self._offset += float(secs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _run(agent, outcomes, sleeps: list, providers: list):
    seq = list(outcomes)

    def _fake_call(*_a, **_k):
        providers.append(agent.provider)
        outcome = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    clock = _FakeClock(sleeps)
    agent._disable_streaming = True
    with (
        patch("agent.chat_completion_helpers.should_use_direct_api_call", return_value=True),
        patch.object(agent, "_interruptible_api_call", side_effect=_fake_call),
        patch.object(agent, "_try_activate_fallback", wraps=agent._try_activate_fallback) as activate,
        patch.object(agent, "_try_recover_primary_transport", return_value=False),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.auxiliary_client.resolve_provider_client",
              return_value=(_fallback_client(), "fallback/model")),
        patch("hermes_cli.model_normalize.normalize_model_for_provider",
              side_effect=lambda model, _p: model),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
        patch("hermes_cli.config.read_raw_config",
              return_value={"model": {"announce_route_change": True}}),
        patch("agent.retry_utils.jittered_backoff", side_effect=lambda *_a, **_k: 2.0),
        patch("agent.turn_recovery.time", clock),
        patch("agent.turn_interrupt_exit.time", clock),
        patch("agent.turn_api_error.time", clock),
    ):
        t0 = time.monotonic()
        result = agent.run_conversation("hello")
        wall = time.monotonic() - t0
    return result, activate, wall


# ── WANT 1: no sleep on a reset beyond the wall budget; fail over now ──────────

def test_measured_429_fails_over_without_sleeping():
    """RED on main: the loop honours Retry-After=600 and sleeps it."""
    statuses: list = []
    sleeps: list = []
    providers: list = []
    agent = _make_agent(statuses)
    err = RateLimitError(_measured_headers(time.time()))
    result, activate, wall = _run(agent, [err, _response("via fallback")], sleeps, providers)
    assert result["final_response"] == "via fallback"
    assert providers == [PRIMARY, "openrouter"]
    assert sum(sleeps) < 5.0, sleeps
    assert wall < 5.0
    activate.assert_called_once()
    assert activate.call_args.kwargs["reason"] is FailoverReason.rate_limit


# ── WANT 2: the failover keeps the 429 as its cause; no restore before the reset ─

def test_primary_is_benched_until_the_stated_reset_and_next_turn_skips_it():
    """RED on main: the cause was the wall-budget cut, nothing benched the primary,
    and the next turn restored it ("cause was transient (no first byte)")."""
    statuses: list = []
    agent = _make_agent(statuses)
    err = RateLimitError(_measured_headers(time.time()))
    providers: list = []
    _run(agent, [err, _response("turn 1")], [], providers)
    assert providers == [PRIMARY, "openrouter"]
    # Bench length is the stated reset (4.3 days), not the 6 h unattributed ceiling.
    assert agent._rate_limited_until - hermes_time.deadline_clock() > 375875 - 120
    from agent import fallback_wiring as _fw

    decision = _fw.restore_allowed(agent, probe=False)
    assert decision.allowed is False and decision.reason == "cooldown"
    providers2: list = []
    result, activate, _wall = _run(agent, [_response("turn 2")], [], providers2)
    assert result["final_response"] == "turn 2"
    assert providers2 == ["openrouter"]
    activate.assert_not_called()


# ── WANT 3: the rider names the limit and its reset; no "relay sent no headers" ──

def test_rider_names_the_limit_and_its_reset_not_no_headers():
    statuses: list = []
    agent = _make_agent(statuses)
    err = RateLimitError(_measured_headers(time.time()))
    _run(agent, [err, _response("via fallback")], [], [])
    trace = " || ".join(m for _k, m in statuses)
    line = next((m for _k, m in statuses if "Model fallback" in m), "")
    assert "weekly (7d_oi) limit" in line, trace
    assert "upstream reset " in line, trace
    assert "relay sent no headers" not in trace, trace
    assert "retried after" not in line, trace


# ── controls ────────────────────────────────────────────────────────────────

def test_short_retry_after_is_still_honoured_on_the_primary():
    """A wait inside the budget keeps today's behaviour: sleep it, retry the primary."""
    statuses: list = []
    sleeps: list = []
    providers: list = []
    agent = _make_agent(statuses)
    err = RateLimitError({"retry-after": "30"})
    result, activate, _wall = _run(agent, [err, _response("served")], sleeps, providers)
    assert result["final_response"] == "served"
    assert providers == [PRIMARY, PRIMARY]
    assert sum(sleeps) == pytest.approx(30.0, abs=0.5)
    activate.assert_not_called()


def test_long_reset_with_no_fallback_ends_the_turn_without_sleeping():
    statuses: list = []
    sleeps: list = []
    providers: list = []
    agent = _make_agent(statuses, fallback=False)
    err = RateLimitError(_measured_headers(time.time()))
    result, _activate, wall = _run(agent, [err, _response("never")], sleeps, providers)
    assert result.get("failed") is True or result.get("completed") is False
    assert providers == [PRIMARY]
    assert sum(sleeps) < 5.0, sleeps
    assert wall < 5.0


# ── the pieces ──────────────────────────────────────────────────────────────

def test_error_context_carries_the_unified_reset_of_a_rejected_account():
    from agent.agent_runtime_helpers import extract_api_error_context

    now = time.time()
    ctx = extract_api_error_context(RateLimitError(_measured_headers(now)))
    assert ctx["unified_reset"] == pytest.approx(int(now + 375875))
    assert ctx["reset_at"] == pytest.approx(now + 375875, abs=5)
    # An allowed account states nothing about itself.
    h = _measured_headers(now)
    h["anthropic-ratelimit-unified-status"] = "allowed"
    assert "unified_reset" not in extract_api_error_context(RateLimitError(h))


@pytest.mark.parametrize("ctx, expect", [
    ({"reset_at": 1_800_000_000 + 375875}, 375875.0),       # epoch, from Retry-After
    ({"reset_at": 30}, 30.0),                               # small relative number
    ({"unified_reset": 1_800_000_000 + 7200, "reset_at": 1_800_000_000 + 60}, 7200.0),
    ({"reset_at": 1_800_000_000 - 5}, None),                # already past
    ({"reset_at": "junk", "unified_reset": True}, None),
    ({}, None),
    (None, None),
])
def test_stated_reset_wait_s(ctx, expect):
    from agent.retry_utils import stated_reset_wait_s

    got = stated_reset_wait_s(ctx, now=1_800_000_000.0)
    assert got == (pytest.approx(expect) if expect is not None else None)


@pytest.mark.parametrize("wait, budget, expect", [
    (375875.0, 600.0, True), (601.0, 600.0, True), (600.0, 600.0, False),
    (300.0, 120.0, True),        # a tighter wall budget wins
    (900.0, 0.0, True),          # budget off: the 600 s Retry-After cap
    (500.0, 0.0, False), (None, 600.0, False),
])
def test_reset_outlasts_turn(wait, budget, expect):
    from agent.retry_utils import reset_outlasts_turn

    assert reset_outlasts_turn(wait, budget) is expect


def test_cooldown_uses_the_attributed_reset_not_the_6h_ceiling():
    from agent.chat_completion_helpers import _primary_cooldown_seconds

    now = time.time()
    attributed = {"reset_at": now + 375875, "unified_reset": now + 375875}
    assert _primary_cooldown_seconds(attributed) == pytest.approx(375875, abs=5)
    # Unattributed (no window, no rejected account): the 6 h ceiling is unchanged.
    assert _primary_cooldown_seconds({"reset_at": now + 375875}) == 6 * 3600


def test_cooldown_follows_the_later_unified_reset_not_a_short_reset_at():
    # Prism 61fab54cf71f: routing fails over on the later of reset_at/unified_reset,
    # so the bench must last that long too, not the short reset_at.
    from agent.chat_completion_helpers import _primary_cooldown_seconds

    now = time.time()
    ctx = {"reset_at": now + 60, "unified_reset": now + 375875}
    assert _primary_cooldown_seconds(ctx) == pytest.approx(375875, abs=5)
    assert _primary_cooldown_seconds({"unified_reset": now + 375875}) == pytest.approx(375875, abs=5)


def test_pool_rotates_on_the_first_long_reset_429_instead_of_retrying_the_entry():
    from agent.agent_runtime_helpers import _recover_rate_limit

    pool = _Pool()
    rotated = []
    ctx = {"reset_at": time.time() + 375875, "unified_reset": time.time() + 375875, "message": MSG}
    recovered, retried = _recover_rate_limit(
        pool, has_retried_429=False, error_context=ctx, api_key_hint="k1",
        credential_id="a", rotate_and_swap=lambda *a: rotated.append(a) or True,
        model="m", base_url="")
    assert (recovered, retried) == (True, False)
    assert rotated == [(429, "rate limit")]
    # Control: a short reset keeps the retry-once step.
    rotated.clear()
    recovered, retried = _recover_rate_limit(
        pool, has_retried_429=False,
        error_context={"reset_at": time.time() + 30, "unified_reset": time.time() + 30, "message": MSG},
        api_key_hint="k1", credential_id="a", rotate_and_swap=lambda *a: rotated.append(a) or True,
        model="m", base_url="")
    assert (recovered, retried, rotated) == (False, True, [])


def test_anthropic_rate_limit_headers_are_not_no_headers():
    from agent.fallback_cause import attribution

    assert attribution(_measured_headers(time.time()))["relay_answered"] == "1"
    assert attribution({"content-type": "application/json"})["relay_answered"] is None
    assert attribution({"x-relay-error-class": "quota_seat"})["relay_answered"] == "1"


def test_a_long_retry_after_alone_is_not_proof_of_a_spent_quota():
    """Evidence gate: unified-status rejected or a named window. A bare long Retry-After
    keeps today's capped wait (pinned by test_relay_quota_retry_handoff, #1979)."""
    from agent.retry_utils import quota_reset_outlasts_turn

    now = time.time()
    assert quota_reset_outlasts_turn({"reset_at": now + 375875}, 600.0) is None
    assert quota_reset_outlasts_turn({"reset_at": now + 375875, "unified_reset": now + 375875},
                                     600.0) == pytest.approx(375875, abs=5)
    assert quota_reset_outlasts_turn({"reset_at": now + 7200, "quota_window": "5h"},
                                     600.0) == pytest.approx(7200, abs=5)
    assert quota_reset_outlasts_turn({"reset_at": now + 300, "quota_window": "5h"}, 600.0) is None
