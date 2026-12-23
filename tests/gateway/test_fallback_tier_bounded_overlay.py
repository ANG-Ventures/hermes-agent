"""An explicit fallback-rung tier wins over the session's bounded ``/fast auto|cold`` window (t_73729dda).

Operator HOLD on hermes-agent#976 @ d1c46169: ``agent.fast_mode.effective_request_overrides`` layered
the bounded window's ``priority`` onto every request while the window was open, whatever tier the
active fallback rung named. Once cpa got a Fast contract, a codex/astra ``/fast auto`` session that fell
back to a cpa/sol rung with ``service_tier: normal`` sent ``priority`` to cpa. A rung that omits its
tier still inherits the session mode. Each turn goes through the real gateway route resolver, the
real reuse merge, the real fallback activation and ``fast_mode.begin_turn``; the wire body is read
from a real OpenAI client over an ``httpx.MockTransport`` (no network).
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

import hermes_time
import providers
from agent import fast_mode
from gateway.run_turn import GatewayTurnMixin
from gateway.run_turn_runner import TurnRunner
from providers.base import ProviderProfile
from run_agent import AIAgent
from hermes_cli import model_registry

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


def _route(tier):
    """This turn's gateway route for the PRIMARY seat (openai-codex / gpt-6.3-astra)."""
    runner = SimpleNamespace(_service_tier=tier)
    runtime = {"provider": "openai-codex", "base_url": CODEX_URL, "api_mode": "codex_responses", "api_key": _KEY}
    return GatewayTurnMixin._resolve_turn_agent_config(runner, "hi", "gpt-6.3-astra", runtime, service_tier=runner._service_tier)


def _agent(rung_tier, mode="auto"):
    first = _route(mode)
    rungs = [{"provider": "cpa", "model": "sol"}, {"provider": "openai-elr", "model": "sol"}]
    if rung_tier is not None:
        rungs[0]["service_tier"] = rung_tier
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
    ):
        agent = AIAgent(
            api_key=_KEY, base_url=CODEX_URL, provider="openai-codex", api_mode="codex_responses",
            model="gpt-6.3-astra", quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=rungs, service_tier=mode, request_overrides=first["request_overrides"],
        )
    agent.client = MagicMock()
    agent._primary_runtime["request_overrides"] = dict(agent.request_overrides)
    TurnRunner._merge_turn_request_overrides(agent, first)
    fast_mode.begin_turn(agent, [])  # first turn of the session: auto and cold both open the window
    return agent


def _fall_back(agent):
    client = MagicMock()
    client.base_url, client.api_key = CPA_URL, "fb-" + "key-1234"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, "gpt-6.2-sol")), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        assert agent._try_activate_fallback() is True
    assert (agent.provider, agent.model) == ("cpa", "gpt-6.2-sol")


def _turn(agent, tier="auto"):
    """A reused-agent follow-up turn: gateway wiring, turn-start restore, then the window opens."""
    agent.service_tier = tier
    TurnRunner._merge_turn_request_overrides(agent, _route(tier))
    with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):
        agent._restore_primary_runtime()
    fast_mode.begin_turn(agent, [] if tier == "cold" else [{"role": "user", "content": "x"}])


def _wire_body(agent) -> dict:
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    kwargs = agent._build_api_kwargs([{"role": "user", "content": "hi"}])
    client = openai.OpenAI(api_key="x", base_url=agent.base_url,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)
    call = client.responses.create if agent.api_mode == "codex_responses" else client.chat.completions.create
    with pytest.raises(openai.BadRequestError):
        call(**{k: v for k, v in kwargs.items() if k not in ("timeout",)})
    return seen


def _cool_down(agent, on: bool):
    agent._rate_limited_until = hermes_time.deadline_clock() + 600 if on else 0


@pytest.mark.parametrize("mode", ["auto", "cold"])
def test_normal_rung_sends_no_tier_inside_an_open_window(mode):
    agent = _agent("normal", mode)
    assert agent._fast_until > time.monotonic()  # the session window is open
    _fall_back(agent)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]


def test_normal_rung_stays_normal_on_cached_followups_then_primary_auto_resumes():
    agent = _agent("normal")
    _fall_back(agent)
    for _ in range(2):
        _cool_down(agent, True)
        _turn(agent)
        assert agent._fallback_activated is True and agent._fast_until > time.monotonic()
        wire = _wire_body(agent)
        assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]
    _cool_down(agent, False)
    _turn(agent)
    assert (agent.provider, agent._fallback_activated) == ("openai-codex", False)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CODEX_URL) and wire["body"]["service_tier"] == "priority"


@pytest.mark.parametrize("rung, sent", [("priority", "priority"), ("ultrafast", "ultrafast")])
def test_explicit_static_rung_sends_its_own_tier_inside_and_outside_the_window(rung, sent):
    agent = _agent(rung)
    _fall_back(agent)
    assert _wire_body(agent)["body"]["service_tier"] == sent  # window open: overlay must not replace it
    agent._fast_until = 0.0
    assert _wire_body(agent)["body"]["service_tier"] == sent  # window closed: the rung still owns it
    _cool_down(agent, True)
    _turn(agent)
    assert agent._fallback_activated is True
    assert _wire_body(agent)["body"]["service_tier"] == sent


def test_rung_without_tier_inherits_the_session_window():
    agent = _agent(None)
    _fall_back(agent)
    assert agent._route_tier_explicit is False
    assert _wire_body(agent)["body"]["service_tier"] == "priority"  # window open
    agent._fast_until = 0.0
    assert "service_tier" not in _wire_body(agent)["body"]  # window closed


def test_fast_off_during_fallback_then_primary_restoration_sends_no_tier():
    agent = _agent("normal")
    _fall_back(agent)
    _cool_down(agent, True)
    _turn(agent, tier=None)  # /fast off
    assert agent._fallback_activated is True
    assert "service_tier" not in _wire_body(agent)["body"]
    _cool_down(agent, False)
    _turn(agent, tier=None)
    assert (agent.provider, agent._fallback_activated) == ("openai-codex", False)
    assert "service_tier" not in _wire_body(agent)["body"]
