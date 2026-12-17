"""A pinned relay face's 5h 429 is a 5h limit, and the harness moves on at once (t_b1dc9d01).

2026-12-16 14:41:41 PT, claude-alx-26 (pinned onto sub-vps-26 of the claude-alr relay): the relay
logged ``429 retry_after 4698`` and ``capped sub-vps-26 scope=global claim=five_hour``. The banner
read "account rate limit on sub-vps-26 (hop unknown); retried after a 600 s wait, moved on at
603 s". The pinned face never sent ``x-hermes-accepts: error-class-v2`` (gated by provider name,
not by the relay it dials), so the relay answered with v1 bytes: Retry-After, x-pool-served-by and
Anthropic's "exceed your account's rate limit" text, no class, no window. And the long-quota
handoff was gated by the same name list, so the 4698 s Retry-After was capped to 600 s and slept.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from agent.fork_ext import relay_headers as rh
from tests.agent.test_relay_error_class import RelayError
from tests.agent.test_relay_quota_retry_handoff import make_agent, run

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

RELAY = "http://127.0.0.1:18810/anthropic"      # the alr relay the pooled AND pinned faces dial
TEXT = "This request would exceed your account's rate limit. Please try again later."
MODEL = "claude-mythos-5-2"


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    urls = {"claude-alr": RELAY, "claude-alx-26": RELAY,
            "claude-apx-26": "http://100.96.183.86:18801/anthropic"}
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: urls.get(name))
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def card_429():
    """The card's fixture: account-rate-limit text, 5h rejected, Retry-After 4698, seat."""
    return RelayError(429, {"type": "error", "error": {"type": "rate_limit_error", "message": TEXT}},
                      {"retry-after": "4698", "anthropic-ratelimit-unified-5h-status": "rejected",
                       "x-relay-seat": "sub-vps-26"})


def relay_v2_429():
    """What the claude-pool relay emits for that pinned 429 once the face negotiates v2
    (claude_pool_relay.classify_relay_error + apply_error_class_v2, pin=sub-vps-26)."""
    return RelayError(429, {"type": "error", "error": {"type": "rate_limit_error", "message": TEXT}},
                      {"retry-after": "4698", "x-pool-served-by": "sub-vps-26",
                       "x-pool-route-id": "639b6fb73ad84ca08925795ba3e75394",
                       "x-relay-error-class": "quota_model", "x-relay-error-hop": "bridge->upstream",
                       "x-relay-seat": "sub-vps-26", "x-relay-seats-tried": "1",
                       "x-relay-eligible": "1", "x-relay-quota-window": "five_hour"})


def relay_v2_pin_refused():
    """The next call on that pin (relay 22:41:46 ``no_eligible scope=pinned reason=quota_seat
    retry_after 4694``): the relay refuses the capped pin itself, v2 states quota_seat."""
    return RelayError(503, {"error": "pinned sub unavailable: quota_seat; a pinned request is never re-routed"},
                      {"retry-after": "4694", "x-pool-pin-refused": "quota_seat",
                       "x-relay-error-class": "quota_seat", "x-relay-error-hop": "relay",
                       "x-relay-seat": "sub-vps-26", "x-relay-seats-tried": "0", "x-relay-eligible": "1"})


def _agent(provider, base_url=RELAY):
    return SimpleNamespace(provider=provider, base_url=base_url, api_mode="anthropic_messages",
                           _anthropic_base_url=base_url)


def test_pinned_face_of_a_pool_relay_negotiates_error_class_v2():
    assert rh._pool_capability_headers(_agent("claude-alx-26")) == {"x-hermes-accepts": "error-class-v2"}
    # A direct seat proxy (its own box) and a third party never get it.
    assert rh._pool_capability_headers(_agent("claude-apx-26", "http://100.96.183.86:18801/anthropic")) == {}
    assert rh._pool_capability_headers(_agent("anthropic", "https://api.anthropic.com")) == {}


@pytest.mark.parametrize("error", [card_429, relay_v2_429, relay_v2_pin_refused],
                         ids=["card", "relay_v2", "relay_v2_pin_refused"])
def test_pinned_5h_429_moves_on_without_sleeping(error):
    agent = make_agent([], provider="claude-alx-26")
    agent.base_url = agent._anthropic_base_url = RELAY
    sleeps = []
    result, activate, call, attempts = run(agent, error(), sleeps)
    assert sum(sleeps) == 0, sleeps
    assert result["completed"] is True
    assert activate.called
    assert [p for p, _ in attempts] == ["claude-alx-26", "claude-dtlr"]


@pytest.mark.parametrize("error", [card_429, relay_v2_429], ids=["card", "relay_v2"])
def test_pinned_5h_429_banner_names_the_5h_limit_and_reset(error):
    a = SimpleNamespace(_pending_fallback_error=None, session_id="20261216_144100_27ce86",
                        _current_turn_id="20261216_144100_27ce86:t1", provider="claude-alx-26",
                        model=MODEL)
    fbe.stash_api_error(a, error(), 429, None, elapsed_s=1.6)
    row = fbe.build_row(a, "failover", from_provider=a.provider, from_model=MODEL,
                        to_provider="claude-dtlr", to_model="claude-fable-5-2", reason="rate_limit")
    rider = fp.format_cause_rider(row, tz=dt.timezone.utc)
    assert fp.head_label_override(row) == "5h limit"
    assert rider.startswith("5h limit"), rider
    assert "sub-vps-26" in rider
    assert "upstream reset" in rider, rider
    assert "account rate limit" not in rider
    assert "wait" not in rider


def test_relay_v2_banner_names_the_hop():
    a = SimpleNamespace(_pending_fallback_error=None, session_id="s", _current_turn_id="s:t1",
                        provider="claude-alx-26", model=MODEL)
    fbe.stash_api_error(a, relay_v2_429(), 429, None, elapsed_s=1.6)
    row = fbe.build_row(a, "failover", from_provider=a.provider, from_model=MODEL,
                        to_provider="claude-dtlr", to_model="claude-fable-5-2", reason="rate_limit")
    rider = fp.format_cause_rider(row, tz=dt.timezone.utc)
    assert "(Anthropic 429) on sub-vps-26" in rider, rider
    assert "hop unknown" not in rider


def test_a_pinned_quota_model_does_not_skip_the_pool():
    """The relay classes a pinned seat's 5h 429 ``quota_model`` (its tried set is the one pin);
    the pool's other seats may still serve that model, so the walk must not skip them."""
    import time

    from agent.chat_completion_helpers import _note_pool_exhausted_model

    def noted(provider):
        agent = SimpleNamespace(provider=provider, model=MODEL, _pool_exhausted_models=None,
                                _pending_fallback_error={"at": time.monotonic(), "text": TEXT, "status": 429,
                                                         "headers": {"x-relay-error-class": "quota_model"}})
        _note_pool_exhausted_model(agent)
        return MODEL in (agent._pool_exhausted_models or ())

    assert noted("claude-alx-26") is False
    assert noted("claude-alr") is True
