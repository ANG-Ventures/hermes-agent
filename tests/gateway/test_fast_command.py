"""Tests for gateway /fast support and Priority Processing routing."""

import sys
import json
import threading
import types
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import hermes_yaml as yaml

import gateway.run as gateway_run
from gateway.config import ChannelOverride, GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run_turn import RouteOrigin
from gateway.session import AsyncSessionStore, SessionSource, SessionStore


class _CapturingAgent:
    last_init = None
    last_run = None

    def __init__(self, *args, **kwargs):
        type(self).last_init = dict(kwargs)
        self.tools = []

    def run_conversation(
        self,
        user_message,
        conversation_history=None,
        task_id=None,
        persist_user_message=None,
        persist_user_timestamp=None,
    ):
        type(self).last_run = {
            "user_message": user_message,
            "conversation_history": conversation_history,
            "task_id": task_id,
            "persist_user_message": persist_user_message,
            "persist_user_timestamp": persist_user_timestamp,
        }
        return {
            "final_response": "ok",
            "messages": [],
            "api_calls": 1,
            "completed": True,
        }


def _install_fake_agent(monkeypatch):
    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = _CapturingAgent
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)


def _make_runner():
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.adapters = {}
    runner._ephemeral_system_prompt = ""
    runner._prefill_messages = []
    runner._reasoning_config = None
    runner._service_tier = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._running_agents = {}
    runner._pending_model_notes = {}
    runner._session_db = None
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    runner._session_model_overrides = {}
    runner.hooks = SimpleNamespace(loaded_hooks=False)
    runner.config = SimpleNamespace(streaming=None)
    runner.session_store = SimpleNamespace(
        get_or_create_session=lambda source, **_kw: SimpleNamespace(session_id="session-1"),
        load_transcript=lambda session_id: [],
    )
    runner._get_or_create_gateway_honcho = lambda session_key: (None, None)
    runner._enrich_message_with_vision = AsyncMock(return_value="ENRICHED")
    return runner


def _authoritative_route_store(*, ensure_loaded, entry_for):
    """Build a minimal real SessionStore capability without disk setup."""
    store = object.__new__(SessionStore)
    store._ensure_loaded = ensure_loaded
    store.entry_for = entry_for
    # The /stop gate reads the durable marker first; this fixture models a store with none.
    store.lookup_by_session_key = lambda session_key: None
    return store


def _route_entry(identity):
    return SimpleNamespace(
        model_override_identity=identity,
        model_override=None,
        _model_override_identity_invalid=False,
    )


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="12345",
        chat_type="dm",
        user_id="user-1",
    )


def _make_discord_auto_thread_source() -> SessionSource:
    return SessionSource(
        platform=Platform.DISCORD,
        chat_id="999",
        chat_type="thread",
        user_id="user-1",
        thread_id="999",
        parent_chat_id="100",
        auto_thread_created=True,
        auto_thread_initial_name="raw user prompt",
    )


def _make_event(text: str) -> MessageEvent:
    return MessageEvent(text=text, source=_make_source(), message_id="m1")


def test_turn_route_injects_priority_processing_without_changing_runtime():
    runner = _make_runner()
    runner._service_tier = "priority"
    runtime_kwargs = {
        "api_key": "***",
        "base_url": "https://api.openai.com/v1",
        "provider": "openai-api",
        "api_mode": "codex_responses",
        "command": None,
        "args": [],
        "credential_pool": None,
    }

    route = gateway_run.GatewayRunner._resolve_turn_agent_config(runner, "hi", "gpt-5.4", runtime_kwargs, service_tier=runner._service_tier)

    assert route["runtime"]["provider"] == "openai-api"
    assert route["runtime"]["api_mode"] == "codex_responses"
    assert route["request_overrides"] == {"service_tier": "priority"}


def test_turn_route_fails_closed_for_proxy_gpt_model():
    runner = _make_runner()
    runner._service_tier = "priority"
    runtime_kwargs = {
        "api_key": "***",
        "base_url": "https://openrouter.ai/api/v1",
        "provider": "openrouter",
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
    }

    route = gateway_run.GatewayRunner._resolve_turn_agent_config(
        runner, "hi", "gpt-5.6-sol", runtime_kwargs, service_tier=runner._service_tier
    )

    assert route["request_overrides"] == {}


@pytest.mark.parametrize(
    ("provider", "api_mode", "model", "expected"),
    [
        (
            "openai-codex",
            "codex_responses",
            "gpt-6.3-astra",
            {"service_tier": "priority"},
        ),
        (
            "anthropic",
            "anthropic_messages",
            "claude-opus-4-8",
            {"speed": "fast"},
        ),
    ],
)
def test_turn_route_serializes_provider_specific_fast_override(
    provider, api_mode, model, expected
):
    runner = _make_runner()
    runner._service_tier = "priority"
    runtime_kwargs = {
        "api_key": "runtime-secret",
        "base_url": "https://example.invalid",
        "provider": provider,
        "api_mode": api_mode,
        "command": None,
        "args": [],
        "credential_pool": None,
    }

    route = gateway_run.GatewayRunner._resolve_turn_agent_config(
        runner, "hi", model, runtime_kwargs, service_tier=runner._service_tier
    )

    assert route["request_overrides"] == expected


def test_gateway_configured_identity_uses_shared_api_mode_inference(monkeypatch):
    infer = MagicMock(return_value="shared-mode")
    monkeypatch.setattr(
        "hermes_cli.providers.infer_api_mode_from_provider", infer
    )

    identity = gateway_run.GatewayRunner._configured_route_identity(
        {"model": {"default": "m", "provider": "openai-codex"}}
    )

    assert identity == ("m", "openai-codex", "shared-mode")
    infer.assert_called_once_with("openai-codex")


def test_turn_route_injects_priority_for_native_openai_and_not_for_proxied_route():
    """Upstream c7e2e0b779 (route-aware fast gate) variant of the test above;
    renamed at the 2026-10-01 parity merge because the fork keeps its own
    same-named test for the openai-api/codex_responses route."""
    runner = _make_runner()
    runner._service_tier = "priority"
    runtime_kwargs = {
        "api_key": "***",
        "base_url": "https://api.openai.com/v1",
        "provider": "openai",
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
    }

    route = gateway_run.GatewayRunner._resolve_turn_agent_config(runner, "hi", "gpt-5.4", runtime_kwargs, service_tier=runner._service_tier)

    assert route["runtime"]["provider"] == "openai"
    assert route["runtime"]["api_mode"] == "chat_completions"
    assert route["request_overrides"] == {"service_tier": "priority"}

    # Proxied routes never receive the param (OpenRouter strips it / others 400).
    runtime_kwargs.update(base_url="https://openrouter.ai/api/v1", provider="openrouter")
    route = gateway_run.GatewayRunner._resolve_turn_agent_config(runner, "hi", "gpt-5.4", runtime_kwargs, service_tier=runner._service_tier)
    assert route["request_overrides"] == {}


@pytest.mark.asyncio
async def test_handle_fast_command_global_flag_persists_config(monkeypatch, tmp_path):
    runner = _make_runner()

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config=None: "gpt-5.4")
    # /fast now resolves eligibility through the session runtime resolver; with
    # no session override that path calls the real provider resolver, so stub it.
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {})

    response = await runner._handle_fast_command(_make_event("/fast fast --global"))

    assert "FAST" in response
    assert runner._service_tier == "priority"

    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["agent"]["service_tier"] == "fast"
    # Global write supersedes the session override.
    assert not runner._session_service_tier_overrides


@pytest.mark.asyncio
async def test_session_fast_override_beats_config_default(monkeypatch, tmp_path):
    """A session /fast normal wins over agent.service_tier: fast in config."""
    runner = _make_runner()

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(
        gateway_run,
        "_load_gateway_config",
        lambda: {"agent": {"service_tier": "fast"}},
    )
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config=None: "gpt-5.4")
    # Eligibility routes through the session runtime resolver; stub the real
    # provider resolution the no-override path would otherwise trigger.
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {})

    event = _make_event("/fast normal")
    session_key = runner._session_key_for_source(event.source)

    response = await runner._handle_fast_command(event)

    assert "NORMAL" in response
    # Override stores explicit None (normal) and wins over config "fast".
    assert session_key in runner._session_service_tier_overrides
    assert runner._resolve_session_service_tier(session_key=session_key) is None
    # A different session still gets the config default.
    assert runner._resolve_session_service_tier(session_key="other-session") == "priority"


@pytest.mark.asyncio
async def test_fast_status_and_toggle_replies_use_i18n(monkeypatch, tmp_path):
    runner = _make_runner()
    translator = MagicMock(side_effect=lambda key, **_kwargs: key)
    monkeypatch.setattr("gateway.slash_commands_model.t", translator)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(
        return_value=("gpt-6.3-astra", "openai-codex", "codex_responses")
    )

    assert await runner._handle_fast_command(
        _make_event("/fast status")
    ) == "gateway.fast.route_status"
    assert await runner._handle_fast_command(
        _make_event("/fast fast")
    ) == "gateway.fast.route_saved"

    runner._resolve_configured_session_route_identity.return_value = (
        "gpt-5.6-sol",
        "openai-codex",
        "codex_responses",
    )
    assert await runner._handle_fast_command(
        _make_event("/fast status")
    ) == "gateway.fast.route_off"
    assert await runner._handle_fast_command(
        _make_event("/fast fast")
    ) == "gateway.fast.route_unavailable"

    def _fail_write(*_args, **_kwargs):
        raise OSError("read-only test config")

    monkeypatch.setattr("gateway.slash_commands.atomic_config_write", _fail_write)
    runner._resolve_configured_session_route_identity.return_value = (
        "gpt-6.3-astra",
        "openai-codex",
        "codex_responses",
    )
    assert await runner._handle_fast_command(
        _make_event("/fast normal")
    ) == "gateway.fast.route_session_only"


@pytest.mark.asyncio
async def test_fast_on_cpa_slot_seat_is_accepted_and_reaches_the_turn(monkeypatch, tmp_path):
    """`/m astra` + `/fast`, `/m sol` + `/fast ultrafast` on the cpa route (t_73729dda)."""
    from hermes_cli import model_registry

    import providers
    from providers.base import ProviderProfile

    monkeypatch.setattr(model_registry, "slot_view", lambda: {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"})
    cpa = ProviderProfile(
        name="cpa", base_url="http://127.0.0.1:18812/v1", api_mode="chat_completions", codex_subscription_backend=True,
    )
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: cpa if n == "cpa" else real(n))
    runner = _make_runner()
    translator = MagicMock(side_effect=lambda key, **_kwargs: key)
    monkeypatch.setattr("gateway.slash_commands_model.t", translator)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(
        return_value=("astra", "cpa", "chat_completions")
    )
    # The turn's route resolver: the session runs cpa on its configured endpoint.
    runner._resolve_session_agent_runtime = MagicMock(side_effect=lambda **_kw: (
        runner._resolve_configured_session_route_identity.return_value[0],
        {"provider": "cpa", "api_mode": "chat_completions", "base_url": "http://127.0.0.1:18812/v1"}, RouteOrigin()))
    assert await runner._handle_fast_command(_make_event("/fast fast")) == "gateway.fast.route_saved"
    assert await runner._handle_fast_command(_make_event("/fast ultrafast")) == "gateway.fast.route_unavailable"

    runner._resolve_configured_session_route_identity.return_value = ("sol", "cpa", "chat_completions")
    assert await runner._handle_fast_command(_make_event("/fast ultrafast")) == "gateway.fast.route_saved"

    runtime = {"provider": "cpa", "api_mode": "chat_completions", "base_url": "http://127.0.0.1:18812/v1"}
    runner._service_tier = "ultrafast"
    route = runner._resolve_turn_agent_config("hi", "sol", dict(runtime), service_tier=runner._service_tier)
    assert route["request_overrides"]["service_tier"] == "ultrafast"
    runner._service_tier = "priority"
    route = runner._resolve_turn_agent_config("hi", "astra", dict(runtime), service_tier=runner._service_tier)
    assert route["request_overrides"]["service_tier"] == "priority"
    runner._service_tier = "priority"
    route = runner._resolve_turn_agent_config("hi", "kimi-k3.1-pro", dict(runtime), service_tier=runner._service_tier)
    assert "service_tier" not in route["request_overrides"]


@pytest.mark.asyncio
async def test_fast_persistence_failure_is_honestly_process_wide(
    monkeypatch, tmp_path
):
    runner = _make_runner()
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(
        return_value=("gpt-6.3-astra", "openai-codex", "codex_responses")
    )
    monkeypatch.setattr(
        "gateway.slash_commands.atomic_config_write",
        MagicMock(side_effect=OSError("read only")),
    )

    response = await runner._handle_fast_command(_make_event("/fast fast"))

    assert "gateway-process-wide" in response
    assert "this session only" not in response
    assert runner._service_tier == "priority"
    runtime = {
        "provider": "openai-codex",
        "api_mode": "codex_responses",
        "api_key": "token",
    }
    # _service_tier belongs to the runner, so two distinct response scopes see
    # the same fallback state until restart.
    first = runner._resolve_turn_agent_config("s1", "gpt-6.3-astra", runtime, service_tier=runner._service_tier)
    second = runner._resolve_turn_agent_config("s2", "gpt-6.3-astra", runtime, service_tier=runner._service_tier)
    assert first["request_overrides"] == second["request_overrides"] == {
        "service_tier": "priority"
    }


@pytest.mark.asyncio
async def test_fast_status_uses_persisted_session_route_without_credentials(
    monkeypatch, tmp_path
):
    runner = _make_runner()
    source = _make_source()
    session_key = runner._session_key_for_source(source)
    persisted = {
        "model": "gpt-5.6-sol",
        "provider": "openai-codex",
        "api_mode": "codex_responses",
    }
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda key: _route_entry(persisted)
        if key == session_key
        else None,
    )
    runner._session_model_overrides[session_key] = {
        **persisted,
        "api_key": "must-not-be-read",
    }

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(
        gateway_run,
        "_load_gateway_config",
        lambda: {
            "model": {
                "default": "claude-opus-4-8",
                "provider": "anthropic",
                "api_mode": "anthropic_messages",
            }
        },
    )
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        MagicMock(side_effect=AssertionError("credential checkout during /fast status")),
    )
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs_for_provider",
        MagicMock(side_effect=AssertionError("provider checkout during /fast status")),
    )

    response = await runner._handle_fast_command(_make_event("/fast status"))

    assert "openai-codex/gpt-5.6-sol" in response
    assert "Codex Fast" in response
    assert "GPT-6.3-ASTRA" in response
    assert "claude" not in response.lower()


@pytest.mark.asyncio
async def test_fast_status_reports_persisted_preference_as_unavailable_without_checkout(
    monkeypatch, tmp_path
):
    runner = _make_runner()
    source = _make_source()
    session_key = runner._session_key_for_source(source)
    persisted = {
        "model": "gpt-5.5",
        "provider": "openai-codex",
        "api_mode": "codex_responses",
    }
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda _key: _route_entry(persisted),
    )
    runner._session_model_override_unavailable = {session_key}
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    checkout = MagicMock(side_effect=AssertionError("status checked credentials"))
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials", checkout)

    response = await runner._handle_fast_command(_make_event("/fast status"))
    toggle_response = await runner._handle_fast_command(_make_event("/fast fast"))

    assert "Configured session preference" in response
    assert "currently unavailable" in response
    assert "openai-codex/gpt-5.5" in response
    assert toggle_response == response
    checkout.assert_not_called()


@pytest.mark.asyncio
async def test_fast_status_opus_48_proxy_points_to_separate_fast_model(
    monkeypatch, tmp_path
):
    runner = _make_runner()
    runner._resolve_configured_session_route_identity = MagicMock(
        return_value=(
            "claude-opus-4-8",
            "claude-apr",
            "anthropic_messages",
        )
    )
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})

    response = await runner._handle_fast_command(_make_event("/fast status"))

    assert "claude-apr/claude-opus-4-8" in response
    assert "speed=fast" in response
    assert "claude-opus-4-8-fast" in response


def test_pure_route_identity_matches_runtime_precedence(monkeypatch):
    source = _make_source()
    session_key = "agent:main:telegram:dm:12345"
    config = {
        "model": {
            "default": "gpt-5.4",
            "provider": "openai-api",
            "api_mode": "codex_responses",
        }
    }

    runner = _make_runner()
    runner.config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(
                channel_overrides={
                    "12345": ChannelOverride(
                        model="gpt-5.5",
                        provider="openai-codex",
                    )
                }
            )
        }
    )
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None, entry_for=lambda _key: None
    )

    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        lambda: {
            "provider": "openai-api",
            "api_mode": "codex_responses",
            "api_key": "global-key",
        },
    )
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs_for_provider",
        lambda provider, target_model=None: {
            "provider": provider,
            "api_mode": "codex_responses",
            "api_key": "channel-key",
        },
    )

    pure = runner._resolve_configured_session_route_identity(
        source=source,
        session_key=session_key,
        user_config=config,
    )
    model, runtime = runner._resolve_session_agent_runtime(
        source=source,
        session_key=session_key,
        user_config=config,
    )

    assert pure == (model, runtime["provider"], runtime["api_mode"])
    assert pure == ("gpt-5.5", "openai-codex", "codex_responses")


def test_pure_route_identity_matches_runtime_for_session_override(monkeypatch):
    source = _make_source()
    runner = _make_runner()
    session_key = runner._session_key_for_source(source)
    identity = {
        "model": "gpt-5.6-sol",
        "provider": "openai-codex",
        "api_mode": "codex_responses",
    }
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda _key: _route_entry(identity),
    )
    runner._session_model_overrides[session_key] = {
        **identity,
        "api_key": "session-secret",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "credential_pool": object(),
    }
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        MagicMock(side_effect=AssertionError("session override must win")),
    )
    config = {
        "model": {
            "default": "claude-opus-4-8",
            "provider": "anthropic",
            "api_mode": "anthropic_messages",
        }
    }

    pure = runner._resolve_configured_session_route_identity(
        source=source, session_key=session_key, user_config=config
    )
    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key=session_key, user_config=config
    )

    assert pure == (model, runtime["provider"], runtime["api_mode"])
    assert pure == ("gpt-5.6-sol", "openai-codex", "codex_responses")


def test_pure_route_identity_matches_runtime_for_channel_and_session_override(
    monkeypatch,
):
    source = _make_source()
    runner = _make_runner()
    session_key = runner._session_key_for_source(source)
    identity = {
        "model": "claude-opus-4-6",
        "provider": "anthropic",
        "api_mode": "anthropic_messages",
    }
    runner.config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(
                channel_overrides={
                    "12345": ChannelOverride(
                        model="gpt-5.5",
                        provider="openai-codex",
                    )
                }
            )
        }
    )
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda _key: _route_entry(identity),
    )
    runner._session_model_overrides[session_key] = {
        **identity,
        "api_key": "session-secret",
    }
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        MagicMock(side_effect=AssertionError("session override must win")),
    )
    config = {
        "model": {
            "default": "gpt-5.4",
            "provider": "openai-api",
            "api_mode": "codex_responses",
        }
    }

    pure = runner._resolve_configured_session_route_identity(
        source=source, session_key=session_key, user_config=config
    )
    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key=session_key, user_config=config
    )

    assert pure == (model, runtime["provider"], runtime["api_mode"])
    assert pure == ("claude-opus-4-6", "anthropic", "anthropic_messages")


def test_missing_persisted_api_mode_does_not_rehydrate_matching_cached_route(
    monkeypatch,
):
    source = _make_source()
    runner = _make_runner()
    session_key = runner._session_key_for_source(source)
    persisted = {"model": "gpt-5.5", "provider": "openai-codex"}
    cached = {
        **persisted,
        "api_mode": "codex_responses",
        "api_key": "cached-secret",
    }
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda _key: _route_entry(persisted),
    )
    runner._session_model_overrides[session_key] = cached
    reresolve = MagicMock(
        side_effect=AssertionError("matching route must not rehydrate credentials")
    )
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials", reresolve)

    model, runtime = runner._resolve_session_agent_runtime(
        source=source,
        session_key=session_key,
        user_config={"model": {"default": "global-model"}},
    )

    assert model == "gpt-5.5"
    assert runtime["api_mode"] == "codex_responses"
    assert runner._session_model_overrides[session_key] is cached
    reresolve.assert_not_called()


def test_pure_route_identity_matches_runtime_for_global_route(monkeypatch):
    runner = _make_runner()
    runner.config = GatewayConfig()
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None, entry_for=lambda _key: None
    )
    config = {
        "model": {
            "default": "claude-opus-4-6",
            "provider": "anthropic",
            "api_mode": "anthropic_messages",
        }
    }
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        lambda: {
            "provider": "anthropic",
            "api_mode": "anthropic_messages",
            "api_key": "global-secret",
        },
    )

    pure = runner._resolve_configured_session_route_identity(
        source=_make_source(), session_key="global-key", user_config=config
    )
    model, runtime = runner._resolve_session_agent_runtime(
        source=_make_source(), session_key="global-key", user_config=config
    )

    assert pure == (model, runtime["provider"], runtime["api_mode"])


@pytest.mark.parametrize(
    ("channel_model", "channel_provider", "session_override"),
    product((False, True), repeat=3),
)
def test_pure_route_identity_matches_runtime_exhaustive_precedence_matrix(
    monkeypatch, channel_model, channel_provider, session_override
):
    """Guard pure /fast identity selection against full runtime precedence."""
    source = _make_source()
    runner = _make_runner()
    session_key = runner._session_key_for_source(source)
    runner.config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(
                channel_overrides={
                    "12345": ChannelOverride(
                        model="claude-opus-4-6" if channel_model else None,
                        provider="anthropic" if channel_provider else None,
                    )
                }
            )
        }
    )
    identity = (
        {
            "model": "gpt-5.5",
            "provider": "openai-codex",
            "api_mode": "codex_responses",
        }
        if session_override
        else None
    )
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda _key: _route_entry(identity) if identity else None,
    )
    if identity:
        runner._session_model_overrides[session_key] = {
            **identity,
            "api_key": "session-secret",
        }

    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        lambda: {
            "provider": "openai-api",
            "api_mode": "codex_responses",
            "api_key": "global-secret",
        },
    )
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs_for_provider",
        lambda provider, target_model=None: {
            "provider": provider,
            "api_mode": "anthropic_messages",
            "api_key": "channel-secret",
        },
    )
    config = {
        "model": {
            "default": "gpt-5.4",
            "provider": "openai-api",
            "api_mode": "codex_responses",
        }
    }

    pure = runner._resolve_configured_session_route_identity(
        source=source, session_key=session_key, user_config=config
    )
    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key=session_key, user_config=config
    )

    assert pure == (model, runtime["provider"], runtime["api_mode"])


def test_model_switch_note_reports_enabled_fast_becoming_unavailable():
    runner = _make_runner()
    runner._service_tier = "priority"
    result = SimpleNamespace(
        new_model="gpt-5.6-sol",
        target_provider="openai-codex",
        api_mode="codex_responses",
    )

    note = runner._fast_unavailable_model_switch_row(result)

    assert "Fast: unavailable" in note
    assert "openai-codex/gpt-5.6-sol" in note
    assert "normal speed" in note


def test_model_switch_note_derives_api_mode_when_result_omits_it():
    runner = _make_runner()
    runner._service_tier = "priority"
    result = SimpleNamespace(
        new_model="gpt-6.3-astra",
        target_provider="openai-codex",
    )

    assert runner._fast_unavailable_model_switch_row(result) is None


def test_model_switch_unavailable_note_uses_i18n(monkeypatch):
    runner = _make_runner()
    runner._service_tier = "priority"
    translator = MagicMock(return_value="localized model-switch note")
    monkeypatch.setattr("gateway.slash_commands.t", translator)

    note = runner._fast_unavailable_model_switch_row(
        SimpleNamespace(
            new_model="gpt-5.6-sol",
            target_provider="openai-codex",
            api_mode="codex_responses",
        )
    )

    assert note == "localized model-switch note"
    translator.assert_called_once_with(
        "gateway.fast.model_switch_unavailable",
        route="openai-codex/gpt-5.6-sol",
    )


def test_new_fast_gateway_messages_have_english_i18n_fallbacks():
    from agent.i18n import t

    assert t(
        "gateway.fast.route_status",
        lang="es",
        state="on",
        family="Codex Fast",
        route="openai-codex/gpt-5.5",
    ) == "⚡ Fast: on — Codex Fast on `openai-codex/gpt-5.5`"
    assert t(
        "gateway.fast.model_switch_unavailable",
        lang="es",
        route="openai-codex/gpt-5.6-sol",
    ).endswith("requests will use normal speed.")


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution_failure", [None, RuntimeError("keychain unavailable")])
async def test_run_agent_fails_closed_when_persisted_route_credentials_unavailable(
    monkeypatch, tmp_path, resolution_failure
):
    _install_fake_agent(monkeypatch)
    runner = _make_runner()
    session_key = "agent:main:telegram:dm:12345"
    identity = {
        "model": "gpt-5.5",
        "provider": "openai-codex",
        "api_mode": "codex_responses",
    }
    runner.session_store = _authoritative_route_store(
        ensure_loaded=lambda: None,
        entry_for=lambda key: (
            SimpleNamespace(
                model_override_identity=identity,
                model_override=None,
                _model_override_identity_invalid=False,
            )
            if key == session_key
            else None
        ),
    )
    resolver = MagicMock()
    if resolution_failure is None:
        resolver.return_value = None
    else:
        resolver.side_effect = resolution_failure
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials", resolver)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_env_path", tmp_path / ".env")
    monkeypatch.setattr(gateway_run, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    monkeypatch.setattr(
        gateway_run, "_resolve_gateway_model", lambda config=None: "global-fallback"
    )
    configured_provider = MagicMock(
        side_effect=AssertionError("configured provider must not be resolved")
    )
    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", configured_provider
    )

    _CapturingAgent.last_init = None
    result = await runner._run_agent(
        message="do not reroute this prompt",
        context_prompt="",
        history=[],
        source=_make_source(),
        session_id="session-1",
        session_key=session_key,
    )

    assert "currently unavailable" in result["final_response"]
    assert "preference was preserved" in result["final_response"]
    assert result["api_calls"] == 0
    configured_provider.assert_not_called()
    assert _CapturingAgent.last_init is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "ensure_loaded",
        "entry_for",
        "identity_read",
        "malformed_string",
        "malformed_missing_provider",
    ],
)
async def test_persisted_route_lookup_failures_abort_before_enrichment_or_provider(
    monkeypatch, failure
):
    _install_fake_agent(monkeypatch)
    runner = _make_runner()
    source = _make_source()
    session_key = "agent:main:telegram:dm:12345"
    entry = SimpleNamespace(session_key=session_key, session_id="session-1")

    def ensure_loaded():
        if failure == "ensure_loaded":
            raise OSError("routing store unavailable")

    def entry_for(_key):
        if failure == "entry_for":
            raise OSError("routing entry unavailable")
        if failure == "identity_read":
            class UnreadableEntry:
                _model_override_identity_invalid = False

                @property
                def model_override_identity(self):
                    raise OSError("identity read unavailable")

            return UnreadableEntry()
        identity = (
            "not-a-mapping"
            if failure == "malformed_string"
            else {"model": "gpt-5.5"}
        )
        return SimpleNamespace(
            model_override_identity=identity,
            model_override=None,
            _model_override_identity_invalid=False,
        )

    store = _authoritative_route_store(
        ensure_loaded=ensure_loaded,
        entry_for=entry_for,
    )
    store.get_or_create_session = lambda _source, **_kw: entry
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    runner._recover_telegram_topic_thread_id = MagicMock(return_value=None)
    runner._prepare_inbound_message_text = AsyncMock(
        side_effect=AssertionError("enrichment must not run")
    )
    global_provider = MagicMock(
        side_effect=AssertionError("global provider must not run")
    )
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", global_provider)

    _CapturingAgent.last_init = None
    response = await runner._handle_message_with_agent(
        _make_event("route safely"), source, "quick", 1
    )

    assert "could not be read or validated" in response
    runner._prepare_inbound_message_text.assert_not_awaited()
    global_provider.assert_not_called()
    assert _CapturingAgent.last_init is None


@pytest.mark.parametrize("store", [MagicMock(), SimpleNamespace(_entries={})])
def test_non_persistent_fixture_stores_have_no_persisted_route_authority(store):
    runner = _make_runner()
    runner.session_store = store

    lookup = runner._persisted_session_route_identity("fixture-session")

    assert lookup.state == "absent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_identity",
    [
        "not-a-mapping",
        {"model": "gpt-5.5"},
        {"provider": "openai-codex"},
    ],
)
async def test_malformed_persisted_identity_roundtrip_fails_closed_before_enrichment(
    monkeypatch, tmp_path, malformed_identity
):
    """Exercise SessionEntry.from_dict via the real sessions.json load path."""
    import hermes_state

    monkeypatch.setattr(
        hermes_state,
        "SessionDB",
        MagicMock(side_effect=RuntimeError("JSON-only persistence fixture")),
    )
    source = _make_source()
    sessions_dir = tmp_path / "sessions"
    seed = SessionStore(sessions_dir, GatewayConfig())
    entry = seed.get_or_create_session(source)
    payload = json.loads((sessions_dir / "sessions.json").read_text())
    payload[entry.session_key]["model_override_identity"] = malformed_identity
    (sessions_dir / "sessions.json").write_text(json.dumps(payload), encoding="utf-8")

    loaded = SessionStore(sessions_dir, GatewayConfig())
    loaded._ensure_loaded()
    loaded_entry = loaded.entry_for(entry.session_key)
    assert loaded_entry.model_override_identity is None
    assert loaded_entry._model_override_identity_invalid is True

    runner = _make_runner()
    runner.session_store = loaded
    runner._async_session_store = AsyncSessionStore(loaded)
    runner._recover_telegram_topic_thread_id = MagicMock(return_value=None)
    runner._prepare_inbound_message_text = AsyncMock(
        side_effect=AssertionError("enrichment must not run")
    )
    global_provider = MagicMock(
        side_effect=AssertionError("global provider must not run")
    )
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", global_provider)
    _install_fake_agent(monkeypatch)

    _CapturingAgent.last_init = None
    response = await runner._handle_message_with_agent(
        _make_event("route safely"), source, "quick", 1
    )

    assert "could not be read or validated" in response
    runner._prepare_inbound_message_text.assert_not_awaited()
    global_provider.assert_not_called()
    assert _CapturingAgent.last_init is None




@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "cold"])
async def test_gateway_runner_accepts_bounded_fast_modes(monkeypatch, tmp_path, mode):
    """/fast auto|cold reach the one /fast handler on GatewayRunner (no stale mixin shadow) and
    become the session's bounded tier, durably persisted for that session."""
    owners = [
        cls.__module__ for cls in gateway_run.GatewayRunner.__mro__
        if "_handle_fast_command" in cls.__dict__
    ]
    assert owners == ["gateway.slash_commands_model"]

    runner = _make_runner()
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(
        return_value=("gpt-6.3-astra", "openai-codex", "codex_responses")
    )
    event = _make_event(f"/fast {mode}")
    session_key = runner._session_key_for_source(event.source)

    response = await runner._handle_fast_command(event)

    assert "Unknown argument" not in response
    assert mode.upper() in response
    assert runner._resolve_session_service_tier(session_key=session_key) == mode
    assert runner._resolve_session_service_tier(session_key="other-session") is None
    assert mode in await runner._handle_fast_command(_make_event("/fast status"))


@pytest.mark.asyncio
async def test_session_fast_tier_survives_gateway_restart(monkeypatch, tmp_path):
    """The "saved" reply is true: a fresh runner (restart) reads the session tier back, and a
    --global write clears it so the global default wins after the next restart too."""
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    route = MagicMock(return_value=("gpt-6.3-astra", "openai-codex", "codex_responses"))
    event = _make_event("/fast cold")

    first = _make_runner()
    first._resolve_configured_session_route_identity = route
    session_key = first._session_key_for_source(event.source)
    assert "saved" in await first._handle_fast_command(event)

    restarted = _make_runner()
    assert restarted._resolve_session_service_tier(session_key=session_key) == "cold"
    assert restarted._resolve_session_service_tier(session_key="other-session") is None

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config=None: "gpt-6.3-astra")
    restarted._resolve_configured_session_route_identity = route
    monkeypatch.setattr(
        gateway_run.GatewayRunner, "_configured_route_identity",
        staticmethod(lambda _cfg: ("gpt-6.3-astra", "openai-codex", "codex_responses")),
    )
    assert "saved" in await restarted._handle_fast_command(_make_event("/fast normal --global"))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {"agent": {"service_tier": "fast"}})
    assert _make_runner()._resolve_session_service_tier(session_key=session_key) == "priority"


@pytest.mark.asyncio
async def test_fast_on_cpa_with_foreign_model_base_url_is_refused_like_the_turn(monkeypatch, tmp_path):
    """Prism 035b133ba9a6: `model.base_url` elsewhere on cpa. /fast must not save a tier the turn
    builder then strips: both read the same endpoint."""
    from hermes_cli import model_registry, models

    import providers
    from providers.base import ProviderProfile

    monkeypatch.setattr(model_registry, "slot_view", lambda: {"sol": "gpt-6.2-sol"})
    cpa = ProviderProfile(
        name="cpa", base_url="http://127.0.0.1:18812/v1", api_mode="chat_completions", codex_subscription_backend=True,
    )
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: cpa if n == "cpa" else real(n))
    foreign = "https://proxy.example.com/v1"
    monkeypatch.setattr(
        models, "_get_model_config_dict",
        lambda: {"provider": "cpa", "default": "gpt-6.2-sol", "base_url": foreign},
    )
    runner = _make_runner()
    monkeypatch.setattr("gateway.slash_commands_model.t", MagicMock(side_effect=lambda key, **_kwargs: key))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(return_value=("sol", "cpa", "chat_completions"))
    assert await runner._handle_fast_command(_make_event("/fast ultrafast")) == "gateway.fast.route_unavailable"

    runner._service_tier = "ultrafast"
    route = runner._resolve_turn_agent_config(
        "hi", "sol", {"provider": "cpa", "api_mode": "chat_completions", "base_url": foreign}, service_tier=runner._service_tier,
    )
    assert "service_tier" not in route["request_overrides"]


_ASTRA_ON_CODEX = {"model": "gpt-6-astra", "provider": "openai-codex",
                   "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "***"}
_GPT_ON_OPENROUTER = {"model": "openai/gpt-5.4", "provider": "openrouter",
                      "base_url": "https://openrouter.ai/api/v1", "api_key": "***"}


@pytest.mark.asyncio
@pytest.mark.parametrize("default_model, override, command, accepted", [
    # #118761: Astra picked with session /model over a default /fast can't serve.
    ("claude-sonnet-4-6", _ASTRA_ON_CODEX, "/fast ultrafast", True),
    # Converse: a fast-capable default must not admit a session route whose turns never carry the tier.
    ("claude-opus-5-5", _GPT_ON_OPENROUTER, "/fast fast", False),
])
async def test_fast_gate_follows_the_session_route(monkeypatch, tmp_path, default_model, override, command, accepted):
    """Real fast-mode tables: /fast accepts exactly the tiers the session's next turn would send."""
    runner = _make_runner()
    event = _make_event(command)
    session_key = runner._session_key_for_source(event.source)
    runner._session_model_overrides[session_key] = dict(override)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config=None: default_model)

    response = await runner._handle_fast_command(event)

    tier = runner._resolve_session_service_tier(session_key=session_key)
    model, runtime = runner._resolve_session_agent_runtime(source=event.source)
    route = runner._resolve_turn_agent_config("hi", model, runtime, service_tier=tier)
    if accepted:
        assert tier == "ultrafast" and "Fast unavailable" not in response
        assert route["request_overrides"] == {"service_tier": "ultrafast"}
    else:
        assert "Fast unavailable" in response
        assert session_key not in runner._session_service_tier_overrides


@pytest.mark.asyncio
async def test_fast_override_lands_under_the_recovered_telegram_topic_key(monkeypatch, tmp_path):
    """/fast keys its eligibility check AND its tier override by the topic-recovered source the next
    turn uses (#30479), not the raw lobby-shaped event source."""
    import dataclasses

    runner = _make_runner()
    source = _make_source()
    monkeypatch.setattr(runner, "_recover_telegram_topic_thread_id", lambda src: "77")
    raw_key = runner._session_key_for_source(source)
    turn_key = runner._session_key_for_source(dataclasses.replace(source, thread_id="77"))
    assert turn_key != raw_key
    runner._session_model_overrides[turn_key] = dict(_ASTRA_ON_CODEX)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config=None: "claude-sonnet-4-6")

    response = await runner._handle_fast_command(MessageEvent(text="/fast fast", source=source, message_id="m1"))

    assert "FAST" in response
    assert runner._resolve_session_service_tier(session_key=turn_key) == "priority"
    assert raw_key not in runner._session_service_tier_overrides
