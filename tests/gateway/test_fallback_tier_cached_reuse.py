"""A cached gateway agent on an active fallback keeps the RUNG's tier on follow-up turns (t_73729dda).

Prism 2275c6ccde44 on hermes-agent#976: once cpa got Ultrafast, a cpa/gpt-6.2-sol Ultrafast session
that fell back to openai-codex/astra (rung ``service_tier: priority``) had the primary's
``service_tier: ultrafast`` merged back over the rung's ``priority`` on the next reused-agent turn by
``TurnRunner._merge_turn_request_overrides`` (the turn route is resolved for the primary, not the
fallback). Each turn below goes through the real gateway route resolver and the real reuse merge;
the wire body is read from a real OpenAI client over an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

import hermes_time
import providers
from gateway.run_turn import GatewayTurnMixin
from gateway.run_turn_runner import TurnRunner
from providers.base import ProviderProfile
from run_agent import AIAgent
from hermes_cli import model_registry

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

CPA_URL = "http://127.0.0.1:18812/v1"
CODEX_URL = "https://chatgpt.com/backend-api/codex"
SLOTS = {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"}
_CPA = ProviderProfile(name="cpa", base_url=CPA_URL, api_mode="chat_completions", codex_subscription_backend=True)
_KEY = "test-" + "key-12345678"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: _CPA if n == "cpa" else real(n))


def _route(tier, model="gpt-6.2-sol"):
    """This turn's gateway route for the PRIMARY seat (what the gateway resolves every turn)."""
    runner = SimpleNamespace(_service_tier=tier)
    runtime = {"provider": "cpa", "base_url": CPA_URL, "api_mode": "chat_completions", "api_key": _KEY}
    return GatewayTurnMixin._resolve_turn_agent_config(runner, "hi", model, runtime, service_tier=runner._service_tier)


def _agent(rung_tier):
    first = _route("ultrafast")
    assert first["request_overrides"] == {"service_tier": "ultrafast"}
    rungs = [{"provider": "openai-codex", "model": "astra"}, {"provider": "openai-elr", "model": "sol"}]
    if rung_tier is not None:
        rungs[0]["service_tier"] = rung_tier
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
    ):
        agent = AIAgent(
            api_key=_KEY, base_url=CPA_URL, provider="cpa", api_mode="chat_completions", model="gpt-6.2-sol",
            quiet_mode=True, skip_context_files=True, skip_memory=True, fallback_model=rungs,
            service_tier="ultrafast", request_overrides=first["request_overrides"],
        )
    agent.client = MagicMock()
    agent.request_overrides = {**agent.request_overrides, "extra_body": {"keep": 1}}
    agent._primary_runtime["request_overrides"] = dict(agent.request_overrides)
    TurnRunner._merge_turn_request_overrides(agent, first)  # turn 1 on a fresh agent
    return agent


def _fall_back(agent):
    client = MagicMock()
    client.base_url, client.api_key = CODEX_URL, "fb-" + "key-1234"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, "gpt-6.3-astra")), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        assert agent._try_activate_fallback() is True
    assert (agent.provider, agent.model) == ("openai-codex", "gpt-6.3-astra")


def _turn(agent, tier="ultrafast"):
    """A reused-agent follow-up turn: the gateway's per-turn wiring, then the agent's turn-start restore."""
    agent.service_tier = tier
    TurnRunner._merge_turn_request_overrides(agent, _route(tier))
    with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):
        agent._restore_primary_runtime()


def _wire_body(agent) -> dict:
    """The JSON body the agent's current route actually puts on the wire."""
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    kwargs = agent._build_api_kwargs([{"role": "user", "content": "hi"}])
    client = openai.OpenAI(api_key="x", base_url=agent.base_url, http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)
    call = client.responses.create if agent.api_mode == "codex_responses" else client.chat.completions.create
    with pytest.raises(openai.BadRequestError):
        call(**{k: v for k, v in kwargs.items() if k not in ("timeout",)})
    return seen


def _cool_down(agent, on: bool):
    agent._rate_limited_until = hermes_time.deadline_clock() + 600 if on else 0


def test_priority_rung_keeps_priority_on_cached_followups_then_primary_resumes_ultrafast():
    agent = _agent("priority")
    _fall_back(agent)
    assert agent.request_overrides.get("service_tier") == "priority"
    for _ in range(2):  # two cached follow-ups while the primary is still cooling down
        _cool_down(agent, True)
        _turn(agent)
        assert agent._fallback_activated is True and agent.provider == "openai-codex"
        wire = _wire_body(agent)
        assert wire["url"].startswith(CODEX_URL) and wire["body"]["service_tier"] == "priority"
        assert agent.request_overrides.get("extra_body") == {"keep": 1}
    _cool_down(agent, False)
    _turn(agent)
    assert (agent.provider, agent.model, agent._fallback_activated) == ("cpa", "gpt-6.2-sol", False)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and wire["body"]["service_tier"] == "ultrafast"


def test_priority_rung_survives_when_primary_tier_coincides_then_fast_turns_off():
    """Rung and primary both ``priority``: the previous-turn removal must not take the rung's key."""
    agent = _agent("priority")
    _fall_back(agent)
    _cool_down(agent, True)
    _turn(agent, tier="priority")
    _turn(agent, tier=None)  # the primary's turn route now carries no tier; the rung still owns it
    assert agent._fallback_activated is True
    assert _wire_body(agent)["body"]["service_tier"] == "priority"


def test_normal_rung_stays_normal_on_cached_followups():
    agent = _agent("normal")
    _fall_back(agent)
    assert "service_tier" not in agent.request_overrides
    for _ in range(2):
        _cool_down(agent, True)
        _turn(agent)
        assert agent._fallback_activated is True
        assert "service_tier" not in _wire_body(agent)["body"]


def test_no_spill_to_elr_and_unrelated_overrides_survive():
    agent = _agent("priority")
    _fall_back(agent)
    _cool_down(agent, True)
    _turn(agent)
    assert agent.provider != "openai-elr" and agent._fallback_index == 1
    assert agent.request_overrides.get("extra_body") == {"keep": 1}
