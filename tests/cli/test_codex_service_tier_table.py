"""One Codex service-tier table, slot names resolved, and Fast on the cpa route (t_73729dda).

The table is pinned to a copy of the official Codex catalog
(``tests/fixtures/codex_models_cache_service_tiers.json``, refresh recipe in its header), so the
next catalog change is one fixture refresh plus one table row.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import fast_mode_contracts as contracts
from hermes_cli import model_registry
from hermes_cli.models import resolve_fast_mode_capability, service_tier_request_overrides

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "codex_models_cache_service_tiers.json"
SLOTS = {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol", "terra": "gpt-6.1-terra", "luna": "gpt-6-luna"}
CPA_BASE_URL = "http://127.0.0.1:18812/v1"


def _catalog() -> dict[str, frozenset[str]]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {
        m["slug"]: frozenset(m["service_tiers"])
        for m in data["models"]
        if m["visibility"] == "list" and m["service_tiers"]
    }


@pytest.fixture(autouse=True)
def _slots(monkeypatch):
    monkeypatch.setattr(model_registry, "slot_view", lambda: dict(SLOTS))


def _cap(model, provider, tier=None, api_mode=None, base_url=None):
    if api_mode is None:
        api_mode = "codex_responses" if provider == "openai-codex" else "chat_completions"
    return resolve_fast_mode_capability(
        model=model, provider=provider, api_mode=api_mode, tier=tier, base_url=base_url,
    )


# ── the one table ────────────────────────────────────────────────────────────


def test_table_equals_the_codex_catalog_fixture():
    assert {k: frozenset(v) for k, v in contracts.CODEX_SERVICE_TIERS.items()} == _catalog()


def test_hand_lists_are_derived_from_the_table():
    from hermes_cli.models_catalog_static import _OPENAI_ULTRAFAST_MODELS

    fast = {m for m, tiers in contracts.CODEX_SERVICE_TIERS.items() if "priority" in tiers}
    ultra = {m for m, tiers in contracts.CODEX_SERVICE_TIERS.items() if "ultrafast" in tiers}
    assert set(contracts.FAST_MODE_CAPABILITY_CATALOG["codex_fast"]["models"]) == fast
    assert set(contracts.ULTRAFAST_CAPABILITY_CONTRACT["models"]) == ultra
    assert set(_OPENAI_ULTRAFAST_MODELS) == ultra
    assert not hasattr(contracts, "CODEX_FAST_LIVE_MEASURED")


# ── both GPT routes, every table id, every tier ──────────────────────────────


@pytest.mark.parametrize("provider", ["openai-codex", "cpa"])
@pytest.mark.parametrize("model", sorted(_catalog()))
def test_every_table_id_gets_exactly_its_catalog_tiers(provider, model):
    tiers = _catalog()[model]
    fast = _cap(model, provider)
    ultra = _cap(model, provider, tier="ultrafast")
    assert fast.supported is ("priority" in tiers), fast.reason
    assert ultra.supported is ("ultrafast" in tiers), ultra.reason
    if fast.supported:
        assert fast.request_overrides == {"service_tier": "priority"}
    if ultra.supported:
        assert ultra.request_overrides == {"service_tier": "ultrafast"}


@pytest.mark.parametrize("provider", ["openai-codex", "cpa"])
def test_slot_names_resolve_before_the_lookup(provider):
    assert _cap("astra", provider).request_overrides == {"service_tier": "priority"}
    assert not _cap("astra", provider, tier="ultrafast").supported
    assert _cap("sol", provider).request_overrides == {"service_tier": "priority"}
    assert _cap("sol", provider, tier="ultrafast").request_overrides == {"service_tier": "ultrafast"}
    assert _cap("terra", provider).supported and _cap("luna", provider).supported
    assert _cap(f"{provider}/sol", provider, tier="ultrafast").supported


def test_ultrafast_on_gpt63_astra_refused_on_both_routes():
    for provider in ("openai-codex", "cpa"):
        cap = _cap("gpt-6.3-astra", provider, tier="ultrafast")
        assert not cap.supported and cap.request_overrides == {}


def test_wire_value_for_fast_is_never_the_word_fast():
    for provider in ("openai-codex", "cpa"):
        for model in _catalog():
            assert _cap(model, provider, tier="fast").request_overrides.get("service_tier") != "fast"


# ── cpa: only table ids, everything else keeps its current refusal ───────────


def test_cpa_through_its_local_proxy_base_url():
    assert _cap("sol", "cpa", tier="ultrafast", base_url=CPA_BASE_URL).supported
    assert _cap("astra", "cpa", base_url=CPA_BASE_URL).supported


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-reserve", "kimi-k3.1-pro", "kimi", "grok-4.20", "claude-opus-5-5"])
@pytest.mark.parametrize("tier", [None, "ultrafast"])
def test_cpa_refuses_ids_outside_the_table_with_the_generic_message(model, tier):
    cap = _cap(model, "cpa", tier=tier)
    assert not cap.supported and cap.request_overrides == {}
    if tier is None:
        assert "does not declare a supported Fast contract" in cap.reason
    with_url = _cap(model, "cpa", tier=tier, base_url=CPA_BASE_URL)
    assert not with_url.supported and with_url.request_overrides == {}


def test_cpa_served_tier_echo_is_not_trusted():
    assert "cpa" in contracts.SERVED_TIER_ECHO_UNRELIABLE_PROVIDERS


# ── openai-elr stays refused, with the billing reason ────────────────────────


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "sol", "gpt-6.3-astra"])
@pytest.mark.parametrize("tier", [None, "ultrafast"])
def test_elr_refused_with_api_credit_reason(model, tier):
    for api_mode in ("chat_completions", "codex_responses"):
        cap = _cap(model, "openai-elr", tier=tier, api_mode=api_mode)
        assert not cap.supported and cap.request_overrides == {}
        assert "API-credit relay" in cap.reason and "higher API rate" in cap.reason


# ── static agent.service_tier on a seat named by slot ────────────────────────


def test_static_service_tier_on_slot_seat():
    assert service_tier_request_overrides(
        model="astra", provider="openai-codex", api_mode="codex_responses", tier="priority",
    ) == {"service_tier": "priority"}
    assert service_tier_request_overrides(
        model="sol", provider="cpa", api_mode="chat_completions", tier="ultrafast",
    ) == {"service_tier": "ultrafast"}
    assert service_tier_request_overrides(
        model="astra", provider="cpa", api_mode="chat_completions", tier="ultrafast",
    ) == {}


# ── fallback rung named by slot, through the real config loader ──────────────


def test_fallback_rung_slot_service_tier_through_config_loader(tmp_path):
    from unittest.mock import MagicMock, patch

    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.fallback_config import get_fallback_chain

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "fallback_providers:\n"
        "  - provider: openai-codex\n"
        "    model: astra\n"
        "    service_tier: priority\n",
        encoding="utf-8",
    )
    chain = get_fallback_chain(load_user_config_effective(cfg_path, fail_closed=True))
    assert chain and chain[0]["model"] == "astra" and chain[0]["service_tier"] == "priority"

    from run_agent import AIAgent

    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
            skip_context_files=True, skip_memory=True, fallback_model=chain,
        )
        agent.client = MagicMock()
    agent.provider, agent.api_mode, agent.model = "openai-codex", "codex_responses", "gpt-6-astra"
    agent.service_tier = "ultrafast"
    agent.request_overrides = {"service_tier": "ultrafast"}

    client = MagicMock()
    client.base_url = "https://chatgpt.com/backend-api/codex"
    client.api_key = "fb-key"
    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, "gpt-6.3-astra")), \
            patch("agent.model_metadata.get_model_context_length", return_value=128_000):
        assert agent._try_activate_fallback() is True
    assert agent.model == "gpt-6.3-astra"
    assert agent.request_overrides.get("service_tier") == "priority"
