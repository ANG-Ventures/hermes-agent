"""Gateway `/fast` on cpa reads the session's ACTUAL endpoint, not the global config (t_73729dda).

Operator HOLD 422129a0: ``_fast_route_context`` judged a cpa session URL-free, so the verdict followed the
global config while the session's own ``/model`` override pointed cpa somewhere else. Here the global config
is healthy (cpa on its registered proxy endpoint) and only the session override differs. The verdict comes
from the real ``_handle_fast_command``, the turn route from the real ``_resolve_session_agent_runtime`` +
``_resolve_turn_agent_config``, and the wire from a real OpenAI client over ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import openai
import pytest

import gateway.run as gateway_run
import providers
from providers.base import ProviderProfile
from tests.gateway.test_fast_command import _make_event, _make_runner
from hermes_cli import model_registry, models

CPA_URL = "http://127.0.0.1:18812/v1"
FOREIGN_URL = "https://proxy.example.com/v1"
CFG = {"model": {"provider": "cpa", "default": "sol"}}
GLOBAL_RUNTIME = {"provider": "cpa", "base_url": CPA_URL, "api_mode": "chat_completions", "api_key": "k"}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol"})
    cpa = ProviderProfile(name="cpa", base_url=CPA_URL, api_mode="chat_completions", codex_subscription_backend=True)
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: cpa if n == "cpa" else real(n))
    monkeypatch.setattr(models, "_get_model_config_dict", lambda: dict(CFG["model"]))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: CFG)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(GLOBAL_RUNTIME))  # healthy
    monkeypatch.setattr("gateway.slash_commands_model.t", MagicMock(side_effect=lambda key, **_kw: key))


def _session(session_url):
    runner = _make_runner()
    event = _make_event("/fast ultrafast")
    key = runner._session_key_for_source(event.source)
    if session_url is not None:  # the session's own /model route (in memory, as the /model door writes it)
        runner._apply_session_model_override_in_memory(key, {
            "model": "sol", "provider": "cpa", "base_url": session_url, "api_key": "k",
            "api_mode": "chat_completions"})
    return runner, event, key


def _turn_wire(runner, event, key, tier) -> dict:
    """The serialized body of this session's next turn with *tier* as the session tier."""
    model, runtime = runner._resolve_session_agent_runtime(source=event.source, session_key=key, user_config=CFG)
    runner._service_tier = tier
    route = runner._resolve_turn_agent_config("hi", model, runtime, service_tier=runner._service_tier)
    overrides = dict(route["request_overrides"] or {})
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    client = openai.OpenAI(api_key="x", base_url=route["runtime"]["base_url"], max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    kwargs = {"service_tier": overrides.pop("service_tier")} if "service_tier" in overrides else {}
    with pytest.raises(openai.BadRequestError):
        client.chat.completions.create(model="gpt-6.2-sol", messages=[{"role": "user", "content": "hi"}],
                                       extra_body=overrides or None, **kwargs)
    return seen


@pytest.mark.asyncio
async def test_session_only_alternate_endpoint_is_refused_against_healthy_global_config():
    runner, event, key = _session(FOREIGN_URL)
    assert await runner._handle_fast_command(event) == "gateway.fast.route_unavailable"
    assert runner._service_tier is None
    assert runner._resolve_session_service_tier(source=event.source, session_key=key) is None  # nothing saved
    assert await runner._handle_fast_command(_make_event("/fast fast")) == "gateway.fast.route_unavailable"
    wire = _turn_wire(runner, event, key, "ultrafast")  # even a tier set elsewhere never reaches this wire
    assert wire["url"].startswith(FOREIGN_URL) and "service_tier" not in wire["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_url", [CPA_URL, None], ids=["session-on-configured", "no-session-override"])
async def test_configured_endpoint_is_accepted_and_the_wire_carries_the_tier(session_url):
    runner, event, key = _session(session_url)
    assert await runner._handle_fast_command(event) == "gateway.fast.route_saved"
    tier = runner._resolve_session_service_tier(source=event.source, session_key=key)
    assert tier == "ultrafast"
    wire = _turn_wire(runner, event, key, tier)
    assert wire["url"].startswith(CPA_URL) and wire["body"]["service_tier"] == "ultrafast"


@pytest.mark.asyncio
async def test_unresolvable_session_route_is_refused_before_saving(monkeypatch):
    """The turn resolver cannot prove the endpoint (here it raises): refuse, never fall back to global."""
    runner, event, key = _session(FOREIGN_URL)

    def boom(**_kw):
        raise RuntimeError("credentials could not be resolved")

    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", boom)
    assert await runner._handle_fast_command(event) == "gateway.fast.route_unavailable"
    assert runner._resolve_session_service_tier(source=event.source, session_key=key) is None


@pytest.mark.asyncio
async def test_global_save_judges_the_configured_route_from_the_default_resolver(monkeypatch):
    """`/fast ultrafast --global` gates on the configured route; its cpa endpoint comes from the same
    default-route resolver a turn uses, and a route that resolves to a fallback rung or fails is refused
    before anything is saved."""
    runner, _event, _key = _session(None)
    saved = []
    runner._save_gateway_config_key = lambda key, value: saved.append((key, value)) or True
    runner._persist_session_service_tier = lambda *_a, **_kw: True
    assert await runner._handle_fast_command(_make_event("/fast ultrafast --global")) == "gateway.fast.route_saved"
    assert saved == [("agent.service_tier", "ultrafast")]

    saved.clear()
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        **GLOBAL_RUNTIME, "base_url": FOREIGN_URL})  # configured cpa pointed elsewhere
    assert await runner._handle_fast_command(_make_event("/fast ultrafast --global")) == "gateway.fast.route_unavailable"
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        **GLOBAL_RUNTIME, "model": "kimi-k3"})  # the primary failed over before any agent: not the configured route
    assert await runner._handle_fast_command(_make_event("/fast ultrafast --global")) == "gateway.fast.route_unavailable"

    def boom():
        raise RuntimeError("no credentials")

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", boom)
    assert await runner._handle_fast_command(_make_event("/fast ultrafast --global")) == "gateway.fast.route_unavailable"
    assert saved == []
