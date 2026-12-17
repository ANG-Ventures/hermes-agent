"""A resolution-time fallback rung sends only its OWN tier (t_73729dda, operator HOLD 422129a0).

When the primary's credentials fail before any agent exists, the gateway (``_resolve_runtime_agent_kwargs``
-> ``_resolve_session_agent_runtime`` -> ``TurnRunner.run_sync``) and the one-shot (``oneshot._run_agent``)
build the agent on a fallback rung. The session's / config's tier belongs to the primary: it must not
ride the rung, static or auto/cold. The rung's own ``service_tier`` rides construction, gated for the
rung's route. Each case builds a REAL AIAgent from the kwargs the production path hands it and reads the
JSON body a real OpenAI client serializes over an ``httpx.MockTransport`` (no network, no live spend).
"""

from __future__ import annotations

import json
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

import providers
from agent import fast_mode
from gateway.run_turn import GatewayTurnMixin
from gateway.session import Platform, SessionSource
from gateway.turn_context import TurnContext
from providers.base import ProviderProfile
from run_agent import AIAgent
from hermes_cli import model_registry
from hermes_cli.auth import AuthError

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

CPA_URL = "http://127.0.0.1:18812/v1"
_CPA = ProviderProfile(name="cpa", base_url=CPA_URL, api_mode="chat_completions", codex_subscription_backend=True)
_KEY = "test-" + "key-12345678"
RUNG_RUNTIME = {"provider": "cpa", "base_url": CPA_URL, "api_mode": "chat_completions", "api_key": _KEY}
PRIMARY = {"provider": "openai-codex", "default": "astra"}

# (rung service_tier word or None = omitted, session/config tier, tier expected on the wire)
GATEWAY_CASES = {
    "normal-under-static": ("normal", "ultrafast", None),
    "normal-under-auto": ("normal", "auto", None),
    "normal-under-cold": ("normal", "cold", None),
    "omitted-under-static": (None, "priority", None),
    "omitted-under-auto": (None, "auto", None),
    "own-ultrafast": ("ultrafast", None, "ultrafast"),
    "own-priority-under-static": ("priority", "ultrafast", "priority"),
    "own-priority-under-auto": ("priority", "auto", "priority"),
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"})
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: _CPA if n == "cpa" else real(n))


def _chain(rung_tier):
    entry = {"provider": "cpa", "model": "sol"}
    if rung_tier is not None:
        entry["service_tier"] = rung_tier
    return [entry]


def _primary_auth_fails(**kw):
    if kw.get("requested") in (None, "openai-codex"):  # the primary, from config.yaml
        raise AuthError("expired")
    return dict(RUNG_RUNTIME)  # the rung, walked by resolve_runtime_with_fallback


def _real_agent(**kwargs) -> AIAgent:
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
    ):
        agent = AIAgent(**{**kwargs, "quiet_mode": True, "skip_context_files": True, "skip_memory": True})
    agent.client = MagicMock()
    return agent


def _wire_body(agent) -> dict:
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    kwargs = agent._build_api_kwargs([{"role": "user", "content": "hi"}])
    client = openai.OpenAI(api_key="x", base_url=agent.base_url, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(openai.BadRequestError):
        client.chat.completions.create(**{k: v for k, v in kwargs.items() if k != "timeout"})
    return seen


def _assert_tier(wire, expected):
    assert wire["url"].startswith(CPA_URL)
    if expected is None:
        assert "service_tier" not in wire["body"], wire["body"]
    else:
        assert wire["body"]["service_tier"] == expected


# ── gateway: credential-resolution fallback through the real turn path ──────────────────────────


def _gateway_runner(session_tier):
    """MagicMock runner with the REAL resolver and route builder bound (same shape as
    tests/gateway/test_pre_agent_fallback_notice.py)."""
    from gateway.session import PersistedSessionRouteLookup

    runner = MagicMock()
    runner.config = SimpleNamespace(streaming=None)
    runner._provider_routing = {}
    runner._agent_cache_lock = None
    runner._agent_cache = {}
    runner._session_db = runner._prefill_messages = None
    runner._pending_model_notes = runner._pending_skills_reload_notes = {}
    runner.session_store._entries = {}
    runner._get_system_prompt_for_channel.return_value = None
    runner._resolve_session_reasoning_config.return_value = None
    runner._resolve_session_service_tier.return_value = session_tier
    runner._agent_config_signature.return_value = ("sig",)
    runner._extract_cache_busting_config.return_value = {}
    runner._refresh_fallback_model.return_value = None
    runner._consume_pending_native_image_paths.return_value = []
    runner._consume_pending_turn_sidecar_notes.return_value = []
    for lane in ("_is_telegram_topic_lane", "_is_discord_auto_thread_lane", "_is_relay_discord_channel_lane"):
        getattr(runner, lane).return_value = False
    runner._resolve_session_key_or_none.return_value = "test-session-key"
    runner._persisted_session_route_identity.return_value = PersistedSessionRouteLookup("absent")
    runner._peek_session_state.return_value = None
    runner._sessions_map.return_value = {}
    for name in ("_resolve_session_agent_runtime", "_resolve_turn_agent_config"):
        setattr(runner, name, types.MethodType(getattr(GatewayTurnMixin, name), runner))
    return runner


def _gateway_turn(runner, rung_tier) -> dict:
    """One real gateway turn; the agent's run_conversation serializes its first request."""
    from gateway.run_turn_runner import TurnRunner

    seen = {}

    def build(**kwargs):
        agent = _real_agent(**kwargs)

        def run_conversation(_message, **_kw):
            fast_mode.begin_turn(agent, [])  # opens the auto/cold window when the agent carries one
            seen.update(_wire_body(agent))
            seen["agent"] = agent
            return {"final_response": "ok", "messages": []}

        agent.run_conversation = run_conversation
        return agent

    ctx = TurnContext(
        source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"),
        message="hi", history=[], session_id="sid", session_key="test-session-key", user_config={},
        AIAgent=build, resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=SimpleNamespace(loaded_hooks=False),
    )
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_primary_auth_fails), \
         patch("hermes_cli.runtime_provider._get_model_config", return_value=dict(PRIMARY)), \
         patch("gateway.run._load_gateway_config", return_value={"fallback_providers": _chain(rung_tier)}), \
         patch("gateway.run._resolve_gateway_model", return_value="astra"), \
         patch("gateway.run._get_channel_override", return_value=None):
        assert TurnRunner(runner, ctx).run_sync()["final_response"] == "ok"
    return seen


@pytest.mark.parametrize("case", list(GATEWAY_CASES))
def test_gateway_pre_agent_rung_sends_only_its_own_tier(case):
    rung_tier, session_tier, expected = GATEWAY_CASES[case]
    runner = _gateway_runner(session_tier)
    for _turn in range(2):  # every turn on the rung, not just the first
        wire = _gateway_turn(runner, rung_tier)
        _assert_tier(wire, expected)
        agent = wire["agent"]
        assert (agent.provider, agent.model) == ("cpa", "gpt-6.2-sol")
        assert agent.service_tier is None  # no session tier (static or auto/cold) on the rung's agent


def test_gateway_primary_route_still_carries_the_session_tier():
    """Control: no fallback, the session's tier rides the primary's turn as before."""
    runner = _gateway_runner("ultrafast")
    runner._service_tier = "ultrafast"
    route = runner._resolve_turn_agent_config("hi", "sol", dict(RUNG_RUNTIME), service_tier=runner._service_tier)
    assert route["service_tier"] == "ultrafast" and route["request_overrides"]["service_tier"] == "ultrafast"


# ── one-shot: the same credential-resolution fallback in `hermes -z` ───────────────────────────

ONESHOT_CASES = {
    "normal-under-static": ("normal", "ultrafast", None),
    "omitted-under-static": (None, "priority", None),
    "own-ultrafast": ("ultrafast", None, "ultrafast"),
    "own-priority-under-static": ("priority", "ultrafast", "priority"),
}


class _Built(Exception):
    def __init__(self, agent):
        self.agent = agent


@pytest.mark.parametrize("case", list(ONESHOT_CASES))
def test_oneshot_pre_agent_rung_sends_only_its_own_tier(case, monkeypatch):
    from hermes_cli import oneshot

    rung_tier, config_tier, expected = ONESHOT_CASES[case]
    cfg = {"model": dict(PRIMARY), "fallback_providers": _chain(rung_tier)}
    if config_tier:
        cfg["agent"] = {"service_tier": config_tier}

    def build(**kwargs):
        raise _Built(_real_agent(**kwargs))

    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", _primary_auth_fails)
    monkeypatch.setattr(oneshot, "_create_session_db_for_oneshot", lambda: None)
    monkeypatch.setattr(oneshot, "_load_resume_target", lambda *a, **k: (None, [], None))
    monkeypatch.setattr("hermes_cli.mcp_startup.ensure_mcp_discovery_before_agent_build", lambda **k: None)
    monkeypatch.setattr("run_agent.AIAgent", build)
    with pytest.raises(_Built) as built:
        oneshot._run_agent("hi", use_config_toolsets=False)
    agent = built.value.agent
    assert (agent.provider, agent.model) == ("cpa", "gpt-6.2-sol")
    assert agent.service_tier is None
    _assert_tier(_wire_body(agent), expected)
