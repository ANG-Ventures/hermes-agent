"""cpa Fast: the command verdict and the serialized request agree on every surface (t_73729dda).

Prism 035b133ba9a6 on hermes-agent#976: a URL-free capability preview treated cpa as trusted, so
`/fast ultrafast` reported success while the request went to (or was stripped for) a different
endpoint. For each surface (gateway, CLI, TUI, one-shot) and each endpoint case the test reads the
command's verdict and the JSON body a real OpenAI client serializes over an ``httpx.MockTransport``
(no network), and asserts they agree:

- configured: cpa on its registered proxy endpoint -> accepted, body carries ``service_tier``;
- alternate:  ``model.base_url`` elsewhere -> refused, nothing saved, no tier on the body;
- unresolved: no endpoint known to the caller and none resolvable -> refused, no tier.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

import providers
from providers.base import ProviderProfile
from hermes_cli import model_registry, models
from tests.gateway.test_fast_command import _make_event, _make_runner
import gateway.run as gateway_run
from gateway.run_turn import RouteOrigin

CPA_URL = "http://127.0.0.1:18812/v1"
FOREIGN_URL = "https://proxy.example.com/v1"
UNRESOLVED_WIRE = "http://unresolved.invalid/v1"  # only where the fake transport catches the body
MODEL = "sol"  # slot -> gpt-6.2-sol (priority + ultrafast)
TIER = "ultrafast"

# case -> (cpa profile base_url, model config, the endpoint the runtime resolved, expected accept)
CASES = {
    "configured": (CPA_URL, {"provider": "cpa", "default": MODEL}, CPA_URL, True),
    "alternate": (CPA_URL, {"provider": "cpa", "default": MODEL, "base_url": FOREIGN_URL}, FOREIGN_URL, False),
    "unresolved": ("", {"provider": "cpa", "default": MODEL}, None, False),
}


@pytest.fixture
def case(request, monkeypatch):
    profile_url, model_cfg, runtime_url, accept = CASES[request.param]
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra"})
    cpa = ProviderProfile(name="cpa", base_url=profile_url, api_mode="chat_completions",
                          codex_subscription_backend=True)
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: cpa if n == "cpa" else real(n))
    monkeypatch.setattr(models, "_get_model_config_dict", lambda: dict(model_cfg))
    return SimpleNamespace(name=request.param, runtime_url=runtime_url, accept=accept)


def _wire_body(overrides: dict, base_url) -> dict:
    """The chat.completions JSON body a real client serializes with these request overrides."""
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(400, json={"error": {"message": "captured"}})

    client = openai.OpenAI(api_key="x", base_url=base_url or UNRESOLVED_WIRE, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    extra = {k: v for k, v in (overrides or {}).items() if k != "service_tier"}
    kwargs = {"service_tier": overrides["service_tier"]} if "service_tier" in (overrides or {}) else {}
    with pytest.raises(openai.BadRequestError):
        client.chat.completions.create(model="gpt-6.2-sol", messages=[{"role": "user", "content": "hi"}],
                                       extra_body=extra or None, **kwargs)
    return seen["body"]


def _agree(case, accepted: bool, body: dict):
    assert accepted is case.accept, f"{case.name}: command verdict {accepted}"
    assert ("service_tier" in body) is case.accept, f"{case.name}: wire body {body}"
    if case.accept:
        assert body["service_tier"] == TIER


_ALL = pytest.mark.parametrize("case", list(CASES), indirect=True)


@_ALL
@pytest.mark.asyncio
async def test_gateway(case, monkeypatch, tmp_path):
    runner = _make_runner()
    monkeypatch.setattr("gateway.slash_commands_model.t", MagicMock(side_effect=lambda key, **_kw: key))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    runner._resolve_configured_session_route_identity = MagicMock(return_value=(MODEL, "cpa", "chat_completions"))
    # The turn's own route resolver answers with the endpoint the runtime resolved (None = unresolved).
    runner._resolve_session_agent_runtime = MagicMock(return_value=(
        MODEL, {"provider": "cpa", "api_mode": "chat_completions", "base_url": case.runtime_url}, RouteOrigin()))
    reply = await runner._handle_fast_command(_make_event(f"/fast {TIER}"))
    accepted = reply == "gateway.fast.route_saved"
    if not accepted:
        assert reply == "gateway.fast.route_unavailable"
        assert getattr(runner, "_service_tier", None) is None  # nothing saved
    runner._service_tier = TIER  # the wire must still refuse a tier the command refused
    route = runner._resolve_turn_agent_config(
        "hi", MODEL, {"provider": "cpa", "api_mode": "chat_completions", "base_url": case.runtime_url}, service_tier=runner._service_tier)
    _agree(case, accepted, _wire_body(route["request_overrides"], case.runtime_url))


@_ALL
def test_cli(case):
    from cli import HermesCLI
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin

    agent = SimpleNamespace(model=MODEL, provider="cpa", api_mode="chat_completions", base_url=case.runtime_url)
    shell = SimpleNamespace(
        agent=agent, model=MODEL, provider="cpa", api_mode="chat_completions", base_url=case.runtime_url,
        api_key="x", acp_command=None, acp_args=[], service_tier=TIER,
    )
    accepted = HermesCLI._fast_capability(shell, TIER).supported
    route = CLIAgentSetupMixin._resolve_turn_agent_config(shell, "hi")
    _agree(case, accepted, _wire_body(route["request_overrides"], case.runtime_url))


@_ALL
def test_tui(case, monkeypatch):
    from tui_gateway import server

    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
    agent = SimpleNamespace(model=MODEL, provider="cpa", api_mode="chat_completions", base_url=case.runtime_url,
                            service_tier=None, request_overrides={"extra_body": {"keep": 1}})
    server._fleet_mirror_fast("sid", {}, agent, TIER)
    accepted = agent.service_tier == TIER
    assert agent.request_overrides.get("extra_body") == {"keep": 1}
    _agree(case, accepted, _wire_body(agent.request_overrides, case.runtime_url))


class _Built(Exception):
    pass


@_ALL
def test_oneshot(case, monkeypatch):
    """`hermes -z` has no /fast: its verdict IS the tier it attaches from `agent.service_tier`."""
    from hermes_cli import oneshot

    captured = {}

    def fake_agent(**kwargs):
        captured.update(kwargs)
        raise _Built()

    runtime = {"provider": "cpa", "api_mode": "chat_completions", "base_url": case.runtime_url, "api_key": "x"}
    cfg = {"model": {"provider": "cpa", "default": MODEL}, "agent": {"service_tier": TIER}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_with_fallback",
                        lambda *a, **k: (dict(runtime), None))
    monkeypatch.setattr(oneshot, "_create_session_db_for_oneshot", lambda: None)
    monkeypatch.setattr(oneshot, "_load_resume_target", lambda *a, **k: (None, [], None))
    monkeypatch.setattr("hermes_cli.mcp_startup.ensure_mcp_discovery_before_agent_build", lambda **k: None)
    monkeypatch.setattr("run_agent.AIAgent", fake_agent)
    with pytest.raises(_Built):
        oneshot._run_agent("hi", use_config_toolsets=False)
    overrides = captured.get("request_overrides") or {}
    accepted = overrides.get("service_tier") == TIER
    _agree(case, accepted, _wire_body(overrides, captured.get("base_url")))
