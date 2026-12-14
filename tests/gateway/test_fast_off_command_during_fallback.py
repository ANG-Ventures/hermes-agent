"""``/fast off`` typed during an active fallback, through the real gateway command (t_73729dda).

Operator send-back on hermes-agent#976 @ 4243ca44: setting ``service_tier=None`` on the agent is not
proof of the slash-command path. Here the session's tier is set and cleared by the real
``GatewayRunner._handle_fast_command``; each turn's agent is picked by the real
``TurnRunner._resolve_turn_agent`` (signature + cache lookup, so the command's cache eviction is what
decides reuse vs rebuild), wired with ``runner._service_tier`` and the real reuse merge, then restored
to primary at turn start. The wire body comes from a real OpenAI client over an
``httpx.MockTransport`` (no network, no live spend).

Scenario: cpa/sol primary with ``/fast ultrafast``, falls back to the openai-codex/astra rung
(``service_tier: priority``) with openai-elr behind it. ``/fast off`` while the fallback is active
must evict the cached agent; the next turn rebuilds on the primary and sends no tier, during the
cooldown and after it, and the previous ``ultrafast`` never comes back.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

import gateway.run as gateway_run
import providers
from agent import fast_mode
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from providers.base import ProviderProfile
from run_agent import AIAgent
from hermes_cli import model_registry

CPA_URL = "http://127.0.0.1:18812/v1"
CODEX_URL = "https://chatgpt.com/backend-api/codex"
SLOTS = {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"}
_CPA = ProviderProfile(name="cpa", base_url=CPA_URL, api_mode="chat_completions", codex_subscription_backend=True)
_KEY = "test-" + "key-12345678"
RUNGS = [
    {"provider": "openai-codex", "model": "astra", "service_tier": "priority"},
    {"provider": "openai-elr", "model": "sol"},
]
RUNTIME = {"provider": "cpa", "base_url": CPA_URL, "api_mode": "chat_completions", "api_key": _KEY}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: _CPA if n == "cpa" else real(n))
    monkeypatch.setattr("gateway.slash_commands_model.t", MagicMock(side_effect=lambda key, **_kw: key))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm", user_id="user-1")


def _runner():
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.adapters = {}
    runner._service_tier = None
    runner._fallback_model = list(RUNGS)
    runner._running_agents = {}
    runner._session_db = None
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    runner._session_model_overrides = {}
    runner.config = SimpleNamespace(streaming=None)
    runner._resolve_configured_session_route_identity = MagicMock(return_value=("sol", "cpa", "chat_completions"))
    runner._refresh_fallback_model = lambda: list(RUNGS)
    runner._send_fast_picker = AsyncMock(return_value=False)
    return runner


@pytest.fixture(autouse=True)
def _startup_registry():
    """The gateway has its tools and plugins loaded before the first turn. The first AIAgent build
    here runs plugin discovery, which bumps the tool-registry generation in the agent-cache signature;
    build one first so turn signatures compare as they do in a running gateway."""
    _build({"model": "gpt-6.2-sol", "request_overrides": {}})


async def _command(runner, text):
    return await runner._handle_fast_command(MessageEvent(text=text, source=_source(), message_id="m1"))


def _build(turn_route):
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
    ):
        agent = AIAgent(
            api_key=_KEY, base_url=CPA_URL, provider="cpa", api_mode="chat_completions",
            model=turn_route["model"], quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=list(RUNGS), service_tier=turn_route.get("service_tier"),
            request_overrides=turn_route["request_overrides"],
        )
    agent.client = MagicMock()
    agent._primary_runtime["request_overrides"] = dict(agent.request_overrides)
    return agent


def _turn(runner, *, first=False):
    """One gateway turn: session tier -> route -> real agent selection -> wiring -> turn-start restore."""
    session_key = runner._session_key_for_source(_source())
    runner._service_tier = runner._resolve_session_service_tier(source=_source(), session_key=session_key)
    turn_route = runner._resolve_turn_agent_config("hi", "gpt-6.2-sol", dict(RUNTIME))
    ctx = SimpleNamespace(session_key=session_key, session_id=None, user_config={}, enabled_toolsets=[],
                          source=_source(), _interrupt_depth=0)
    tr = TurnRunner(runner, ctx)
    built = []
    tr._build_fresh_agent = lambda route, *_a: built.append(_build(route)) or built[-1]
    agent, reused = tr._resolve_turn_agent(turn_route, "telegram", "", 90, None, None)
    agent.service_tier = runner._service_tier
    TurnRunner._merge_turn_request_overrides(agent, turn_route)
    with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):
        agent._restore_primary_runtime()
    fast_mode.begin_turn(agent, [] if first else [{"role": "user", "content": "x"}])
    return agent, reused


def _fall_back(agent):
    client = MagicMock()
    client.base_url, client.api_key = CODEX_URL, "fb-" + "key-1234"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, "gpt-6.3-astra")), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        assert agent._try_activate_fallback() is True
    assert (agent.provider, agent.model) == ("openai-codex", "gpt-6.3-astra")
    agent._rate_limited_until = time.monotonic() + 600  # primary cooldown holds the fallback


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


@pytest.mark.asyncio
async def test_fast_off_command_during_fallback_evicts_and_previous_tier_never_returns():
    runner = _runner()
    session_key = runner._session_key_for_source(_source())
    assert await _command(runner, "/fast ultrafast") == "gateway.fast.route_saved"

    agent, reused = _turn(runner, first=True)
    assert reused is False
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and wire["body"]["service_tier"] == "ultrafast"

    _fall_back(agent)
    agent, reused = _turn(runner)  # cached follow-up inside the cooldown: same agent, rung owns the tier
    assert reused is True and agent._fallback_activated is True
    wire = _wire_body(agent)
    assert wire["url"].startswith(CODEX_URL) and wire["body"]["service_tier"] == "priority"
    fallback_agent = agent

    assert await _command(runner, "/fast off") == "gateway.fast.route_saved"
    assert runner._service_tier is None
    assert runner._resolve_session_service_tier(source=_source(), session_key=session_key) is None
    assert session_key not in runner._agent_cache  # the command's real cache invalidation

    agent, reused = _turn(runner)  # next turn: selection rebuilds, fresh agent starts on the primary
    assert reused is False and agent is not fallback_agent
    assert (agent.provider, agent._fallback_activated) == ("cpa", False)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]

    agent2, reused = _turn(runner)  # cached follow-up on the rebuilt agent: still no tier
    assert reused is True and agent2 is agent
    wire = _wire_body(agent2)
    assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]


@pytest.mark.asyncio
async def test_fast_off_then_fallback_and_primary_recovery_on_the_rebuilt_agent_sends_no_session_tier():
    """After /fast off the rebuilt agent can fall back again: the rung keeps its own tier, and primary
    recovery sends nothing (the old session ultrafast does not come back through the restore snapshot)."""
    runner = _runner()
    assert await _command(runner, "/fast ultrafast") == "gateway.fast.route_saved"
    agent, _ = _turn(runner, first=True)
    _fall_back(agent)
    assert await _command(runner, "/fast off") == "gateway.fast.route_saved"

    agent, reused = _turn(runner)
    assert reused is False
    _fall_back(agent)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CODEX_URL) and wire["body"]["service_tier"] == "priority"
    assert agent._fallback_index == 1  # on the codex rung, no spill to openai-elr

    agent._rate_limited_until = 0  # cooldown over: the next turn restores the primary
    agent, reused = _turn(runner)
    assert reused is True and (agent.provider, agent._fallback_activated) == ("cpa", False)
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]
