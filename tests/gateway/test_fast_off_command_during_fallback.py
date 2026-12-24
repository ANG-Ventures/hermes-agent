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

Operator HOLD 422129a0 extends it to a STORED sticky episode: a real session id keys the episode the
real failover writes; after ``/fast off`` the fresh agent goes through the real per-turn wiring, whose
construction-time decision resumes the rung. The resumed rung sends only its own tier (priority, or
none when it names none), and the restored primary never sends Ultrafast again.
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

import hermes_time
import gateway.run as gateway_run
import providers
from agent import fast_mode
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_turn import RouteOrigin
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from providers.base import ProviderProfile
from run_agent import AIAgent
from hermes_cli import model_registry

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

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
    runner._resolve_session_agent_runtime = MagicMock(return_value=("sol", dict(RUNTIME), RouteOrigin()))  # the turn's route
    runner._refresh_fallback_model = lambda: list(RUNGS)
    runner._send_fast_picker = AsyncMock(return_value=False)
    return runner


@pytest.fixture(autouse=True)
def _startup_registry(no_endpoint_probes):
    """The gateway has its tools and plugins loaded before the first turn. The first AIAgent build
    here runs plugin discovery, which bumps the tool-registry generation in the agent-cache signature;
    build one first so turn signatures compare as they do in a running gateway."""
    _build({"model": "gpt-6.2-sol", "request_overrides": {}})


async def _command(runner, text):
    return await runner._handle_fast_command(MessageEvent(text=text, source=_source(), message_id="m1"))


def _build(turn_route):
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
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
    turn_route = runner._resolve_turn_agent_config("hi", "gpt-6.2-sol", dict(RUNTIME), service_tier=runner._service_tier)
    ctx = SimpleNamespace(session_key=session_key, session_id=None, user_config={}, enabled_toolsets=[],
                          source=_source(), _interrupt_depth=0, interim_assistant_messages_enabled=False)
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
    agent._rate_limited_until = hermes_time.deadline_clock() + 600  # primary cooldown holds the fallback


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


# ── stored sticky episode: the real construction-time decision resumes the rung ─────────────────


def _wired_turn(runner, rungs, served="gpt-6.3-astra"):
    """One gateway turn through the real selection, fresh-agent build and per-turn wiring
    (``_wire_turn_agent_callbacks``, which runs ``fallback_wiring.decide_rebuild_for_agent`` on a fresh
    agent), then the turn-start restore. The session id is real and keys the sticky episode."""
    session_key = runner._session_key_for_source(_source())
    runner._service_tier = runner._resolve_session_service_tier(source=_source(), session_key=session_key)
    turn_route = runner._resolve_turn_agent_config("hi", "gpt-6.2-sol", dict(RUNTIME), service_tier=runner._service_tier)

    def build(**kwargs):
        with (
            patch("tools.schemas.get_tool_definitions", return_value=[]),
            patch("tools.schemas.check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
            patch("agent.context_compressor.get_model_context_length", return_value=200_000),
        ):
            agent = AIAgent(**{**kwargs, "skip_memory": True})
        agent.client = MagicMock()
        agent._primary_runtime["request_overrides"] = dict(agent.request_overrides or {})
        return agent

    ctx = SimpleNamespace(
        session_key=session_key, session_id="sess-sticky-1", user_config={}, enabled_toolsets=[],
        disabled_toolsets=[], source=_source(), _interrupt_depth=0, AIAgent=build, interim_assistant_messages_enabled=False,
        progress_callback=None, native_tool_start_callback=None, voice_ack_callback=None,
        _voice_ack_guild=[None], _native_slack_task_cards=False, native_tool_complete_callback=None,
        _step_callback_sync=None, _hooks_ref=SimpleNamespace(loaded_hooks=[]), _status_callback_sync=None,
        _event_callback_sync=None, _status_adapter=None, mute_notification_reply=False,
        _thinking_enabled=False, agent_holder=[None], tools_holder=[None], process_task_id=None,
        process_baseline=None, run_generation=0, voice_turn=False,
    )
    runner._refresh_fallback_model = lambda: [dict(r) for r in rungs]
    runner._prefill_messages = None
    runner._override_target_just_changed = {}
    # Presentation-only hooks of the wiring (announce / route-known / sidecar notes): no sinks here.
    runner._announce_reinit_recovery = lambda **_kw: None
    runner._bind_route_known = lambda agent, session_key: None
    runner._consume_pending_turn_sidecar_notes = lambda session_key: []
    runner._switch_announce_enabled = lambda cfg: False
    tr = TurnRunner(runner, ctx)
    tr._make_bg_review_callbacks = lambda: (lambda message: None, lambda: None)
    tr._flush_route_notice_outbox = lambda: 0
    tr._attach_session_title_callback = lambda agent, ctx: None
    codex = MagicMock()
    codex.base_url, codex.api_key = CODEX_URL, "fb-" + "key-1234"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(codex, served)), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        agent, reused = tr._resolve_turn_agent(turn_route, "telegram", "", 90, None, {})
        tr._wire_turn_agent_callbacks(agent, turn_route, None, None, None, False, reused_cached_agent=reused)
        with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):
            agent._restore_primary_runtime()
    fast_mode.begin_turn(agent, [{"role": "user", "content": "x"}])
    return agent, reused


def _primary_quota_failure(agent, served="gpt-6.3-astra"):
    """The primary's relay says the model's budget is capped (a sticky ``quota_model`` episode); the real
    failover moves to the codex rung and records the episode; the rung then serves a call."""
    from agent import fallback_events, fallback_wiring

    class _Capped(Exception):
        status_code = 503
        response = SimpleNamespace(headers={})
        body = None

    fallback_events.stash_api_error(agent, _Capped("this model's budget is capped"), 503,
                                    {"message": "this model's budget is capped"})
    codex = MagicMock()
    codex.base_url, codex.api_key = CODEX_URL, "fb-" + "key-1234"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(codex, served)), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        assert agent._try_activate_fallback() is True
    fallback_wiring.note_success(agent, {})


@pytest.fixture
def sticky_home(monkeypatch):
    import os
    import pathlib

    import agent.auxiliary_client as aux

    home = pathlib.Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text("blackbox:\n  enabled: true\n")
    aux.clear_runtime_main()
    return home


@pytest.mark.asyncio
@pytest.mark.parametrize("rung_tier, resumed_tier", [("priority", "priority"), (None, None)],
                         ids=["rung-priority", "rung-omitted"])
async def test_fast_off_then_stored_sticky_episode_resumes_rung_with_only_its_own_tier(
        sticky_home, rung_tier, resumed_tier):
    from agent import fallback_sticky_store as fss
    from agent import fallback_wiring

    rungs = [dict(RUNGS[0]), dict(RUNGS[1])]
    rungs[0].pop("service_tier", None)
    if rung_tier:
        rungs[0]["service_tier"] = rung_tier
    runner = _runner()
    session_key = runner._session_key_for_source(_source())
    assert await _command(runner, "/fast ultrafast") == "gateway.fast.route_saved"

    agent, reused = _wired_turn(runner, rungs)
    assert reused is False and agent.session_id == "sess-sticky-1"
    wire = _wire_body(agent)
    assert wire["url"].startswith(CPA_URL) and wire["body"]["service_tier"] == "ultrafast"

    _primary_quota_failure(agent)
    episode = fss.get(fallback_wiring.key_for(agent))
    assert episode is not None and episode.active and episode.cls == "quota_model"  # stored, keyed on the session

    assert await _command(runner, "/fast off") == "gateway.fast.route_saved"
    assert session_key not in runner._agent_cache

    resumed, reused = _wired_turn(runner, rungs)  # fresh agent: the stored episode resumes the rung
    assert reused is False and resumed is not agent
    assert (resumed.provider, resumed._fallback_activated) == ("openai-codex", True)
    wire = _wire_body(resumed)
    assert wire["url"].startswith(CODEX_URL)
    assert wire["body"].get("service_tier") == resumed_tier  # the rung's own tier, never the old session one

    again, reused = _wired_turn(runner, rungs)  # cached follow-up inside the episode
    assert reused is True and again is resumed and again._fallback_activated is True
    assert _wire_body(again)["body"].get("service_tier") == resumed_tier

    key = fallback_wiring.key_for(again)  # the episode ends: the next turn restores the primary
    from agent import fallback_policy

    fallback_policy.record_return(fss.default_store(), key, time.time(), fallback_policy.USER_ROUTE_BRANCH)
    again._rate_limited_until = 0
    restored, reused = _wired_turn(runner, rungs)
    assert reused is True and (restored.provider, restored._fallback_activated) == ("cpa", False)
    wire = _wire_body(restored)
    assert wire["url"].startswith(CPA_URL) and "service_tier" not in wire["body"]  # never Ultrafast again


@pytest.mark.asyncio
async def test_two_turns_on_a_same_model_fallback_reuse_one_agent(sticky_home):
    """Fork contract (operator ruling 2026-12-22): a provider fallback that serves the SAME model name keeps
    the cached agent. Upstream evicts after every such turn; on a relay lane a fallback can last for hours,
    so that is a rebuild and a lost prompt cache per turn. A fallback to ANOTHER model still evicts."""
    from gateway.turn_context import TurnContext

    rungs = [{"provider": "openai-codex", "model": "sol"}]
    runner = _runner()
    session_key = runner._session_key_for_source(_source())

    def end_turn(agent):
        ctx = TurnContext(source=_source(), session_key=session_key)
        ctx.agent_holder[0], ctx.result_holder[0] = agent, {"final_response": "ok"}
        with patch("gateway.run._resolve_gateway_model", return_value="gpt-6.2-sol"), \
                patch.object(type(runner), "_resolve_model_for_channel", lambda *a, **k: "gpt-6.2-sol"):
            runner._run_agent_evict_on_fallback(ctx)

    agent, _ = _wired_turn(runner, rungs, served="gpt-6.2-sol")
    _primary_quota_failure(agent, served="gpt-6.2-sol")
    assert (agent.provider, agent.model, agent._provider_fallback_active) == ("openai-codex", "gpt-6.2-sol", True)
    end_turn(agent)
    second, reused = _wired_turn(runner, rungs, served="gpt-6.2-sol")
    assert reused is True and second is agent and second._provider_fallback_active is True
    end_turn(second)
    assert session_key in runner._agent_cache

    second.model = "gpt-6.3-astra"  # served by another model: drift, rebuilt as before
    end_turn(second)
    assert session_key not in runner._agent_cache
