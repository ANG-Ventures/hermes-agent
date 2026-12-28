"""Fork canary: the relay error contract is negotiated on registered lanes and a seat quota never benches (A49).

Surface: ``agent/chat_completion_helpers.py`` (``build_api_kwargs`` and ``try_activate_fallback``).

The classifier half (stated class beats status text, read stall fails over on the first hit, cpa
``auth_unavailable`` is auth) and the header on the Anthropic and unregistered-lane paths already go red in
``tests/agent/test_relay_error_class.py``, ``test_relay_stall_capacity_fallback.py`` and
``test_cpa_auth_unavailable.py`` (listed in the lane manifest). Two call sites did not:

* the provider-PROFILE branch of ``build_api_kwargs``, the one the fleet's registered lanes take;
* ``quota_seat_on_relay`` in ``try_activate_fallback``, the only guard once ``fallback.sticky_policy`` is off.
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import openai
import pytest

import providers
from agent import fallback_wiring
from providers.base import ProviderProfile
from tests.agent.test_relay_error_class import RelayError
from tests.agent.test_relay_quota_retry_handoff import make_agent, run

pytestmark = pytest.mark.usefixtures("no_endpoint_probes", "claude_lane_table")


def _sent_headers(agent) -> httpx.Headers:
    seen = []

    def relay(request):
        seen.append(request.headers)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    kwargs = agent._build_api_kwargs([{"role": "user", "content": "hi"}])
    client = openai.OpenAI(api_key="x", base_url="https://relay.invalid/v1", max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(relay)))
    with pytest.raises(openai.BadRequestError):
        client.chat.completions.create(**{k: v for k, v in kwargs.items() if k != "timeout"})
    return seen[0]


@pytest.mark.parametrize("lane,accepts", [("claude-bpr", "error-class-v2"), ("claude-bpx-3", None)])
def test_a_registered_lane_asks_the_relay_for_stated_error_classes(monkeypatch, lane, accepts):
    """RED-PROVABLE: in ``build_api_kwargs``'s ``if _profile:`` branch drop ``merge_pool_capability_headers``.
    Without the header the relay answers in the old shape and no error class ever arrives."""
    profile = ProviderProfile(name=lane, base_url="https://relay.invalid/v1", api_mode="chat_completions")
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda name: profile if name == lane else real(name))
    agent = make_agent([], provider=lane)
    agent.api_mode = "chat_completions"
    assert _sent_headers(agent).get("x-hermes-accepts") == accepts


@pytest.mark.parametrize("policy", [False, True])
def test_a_seat_quota_on_the_relay_does_not_bench_the_lane(monkeypatch, policy):
    """One seat hit its limit: this turn may fall over, but the relay rotates seats, so the next turn starts on
    the same lane again.

    RED-PROVABLE: in ``try_activate_fallback`` replace ``_fbe_cls.quota_seat_on_relay(agent)`` with ``False``
    (``policy=False`` row; the sticky policy has its own guard)."""
    monkeypatch.setattr(fallback_wiring, "_raw_config", lambda: {"fallback": {"sticky_policy": policy}})
    text = "You've reached your Fable limit. Switch to another model to continue."
    limit = RelayError(429, {"error": {"type": "rate_limit_error", "message": text}},
                       {"x-relay-error-class": "quota_seat", "retry-after": "1783"})
    agent = make_agent([])
    with patch("agent.quota_registry_gate.prune_exhausted_entries") as prune:
        result, _activate, _call, attempts = run(agent, limit, [])
    assert result["completed"] is True
    assert [lane for lane, _ in attempts] == ["claude-alr", "claude-dtlr"]
    prune.assert_not_called()
    assert not getattr(agent, "_rate_limited_until", 0), "the relay lane was benched for one seat's quota"
