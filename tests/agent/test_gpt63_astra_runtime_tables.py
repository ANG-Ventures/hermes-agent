"""GPT-6.3 Astra runtime tables (rollout gate G1, 2026-12-11, t_59e177d9). ADD-KEEP: gpt-6.2-astra stays.

Measured facts the tables encode (2026-12-11):
- codex catalog: context_window 272,000, max_context_window 872,000, efforts low..ultra + persistent,
  default medium, speed tier ``priority`` only;
- codex responses endpoint: 918,028 input tokens accepted, 925,028 rejected -> verified window 900,000;
- models.dev: context 1,050,000; $8 / $40 / $0.40 / $10 per 1M, above 272K $16 / $60 / $0.80 / $20.
"""

import base64
import importlib
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from agent import model_metadata as mm
from agent.reasoning_effort import CODEX_ASTRA_EFFORTS, clamp_effort, codex_supported_efforts, is_astra_model
from agent.usage_pricing import CanonicalUsage, _OFFICIAL_DOCS_PRICING, estimate_usage_cost, get_pricing_entry

pytestmark = pytest.mark.real_codex_context_policy

_config_mod = importlib.import_module("hermes_cli.config")
ID = "gpt-6.3-astra"
CODEX_URL = "https://chatgpt.com/backend-api/codex"


def _use_policy(monkeypatch, tmp_path, policy):
    path = tmp_path / "config.yaml"
    path.write_text(f"model:\n  codex_context_policy: {policy}\n", encoding="utf-8")
    monkeypatch.setattr(_config_mod, "get_config_path", lambda: path)
    _config_mod._RAW_CONFIG_CACHE.clear()
    _config_mod._LOAD_CONFIG_CACHE.clear()


@pytest.fixture
def large(monkeypatch, tmp_path):
    _use_policy(monkeypatch, tmp_path, "large")


@pytest.fixture
def advertised(monkeypatch, tmp_path):
    _use_policy(monkeypatch, tmp_path, "advertised")


def _codex_ctx(model: str) -> int:
    """Context length on the Codex OAuth route with the live catalog unreachable (static tables)."""
    fake = MagicMock()
    fake.status_code = 401
    fake.json.return_value = {}
    mm._codex_oauth_context_cache = {}
    with patch("agent.model_metadata.model_metadata_http.get", return_value=fake), \
         patch("agent.model_metadata.get_cached_context_length", return_value=None), \
         patch("agent.model_metadata.save_context_length"):
        return mm.get_model_context_length(
            model=model, base_url=CODEX_URL, api_key="expired-token", provider="openai-codex",
        )


def _jwt(claims: dict) -> str:
    """Unsigned token shaped like a ChatGPT OAuth JWT: the catalog probe guard only decodes the claims."""
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


def _codex_ctx_live(model: str) -> int:
    """Context length on the Codex OAuth route read from an authenticated catalog response."""
    fake = MagicMock()
    fake.status_code = 200
    fake.json.return_value = {"models": [{"slug": ID, "context_window": 272_000, "max_context_window": 872_000}]}
    mm._codex_oauth_context_cache = {}
    with patch("agent.model_metadata.model_metadata_http.get", return_value=fake) as get, \
         patch("agent.model_metadata.get_cached_context_length", return_value=None), \
         patch("agent.model_metadata.save_context_length"):
        ctx = mm.get_model_context_length(
            model=model, base_url=CODEX_URL, api_key=_jwt({"sub": "user-1", "exp": 4_102_444_800}),
            provider="openai-codex",
        )
    assert get.called, "catalog probe never sent: the token was refused before the request"
    return ctx


@pytest.mark.parametrize("model", [ID, "cpa/gpt-6.3-astra", "gpt-6.3-astra-900k", "openai-codex/GPT-6.3-ASTRA-900K"])
def test_is_astra_model(model):
    assert is_astra_model(model)


def test_is_astra_model_exact_and_add_keep():
    assert not is_astra_model("gpt-6.3-astra-pro")
    assert not is_astra_model("gpt-6.3-sol")
    assert is_astra_model("gpt-6.2-astra") and is_astra_model("gpt-6-astra")


def test_api_context_length_row():
    assert mm.DEFAULT_CONTEXT_LENGTHS[ID] == 1_050_000
    assert mm.DEFAULT_CONTEXT_LENGTHS["gpt-6.2-astra"] == 1_050_000


def test_bare_slug_keeps_catalog_window_under_advertised(advertised):
    assert _codex_ctx(ID) == 272_000


def test_bare_slug_resolves_to_verified_window_under_large(large):
    assert mm.is_codex_900k_base(ID) is True
    assert mm._resolve_codex_oauth_context_length(ID) == 900_000
    assert _codex_ctx(ID) == 900_000 < 918_028


def test_900k_alias_resolves_to_verified_window(advertised):
    assert mm.is_codex_context_variant(f"openai-codex/{ID}-900k") is True
    assert _codex_ctx(f"{ID}-900k") == 900_000


def test_live_catalog_caps_the_large_window(large):
    """The catalog's own max_context_window (872,000) caps the verified 900,000 bump (#105443)."""
    assert _codex_ctx_live(ID) == 872_000


def test_live_catalog_caps_the_900k_alias(advertised):
    assert _codex_ctx_live(f"{ID}-900k") == 872_000


def test_live_catalog_keeps_advertised_window(advertised):
    assert _codex_ctx_live(ID) == 272_000


@pytest.mark.parametrize("slug", ["gpt-6.3-astra-pro", "gpt-6.3-astra-fast", "gpt-6.3", "gpt-6.3-sol"])
def test_no_prefix_leak(slug):
    assert mm.is_codex_900k_base(slug) is False


def test_pricing_row():
    entry = get_pricing_entry(ID, provider="openai")
    assert entry is not None and entry.tier_threshold_tokens == 272_000
    assert (entry.input_cost_per_million, entry.output_cost_per_million) == (Decimal("8.00"), Decimal("40.00"))
    assert (entry.cache_read_cost_per_million, entry.cache_write_cost_per_million) == (Decimal("0.40"), Decimal("10.00"))
    assert (entry.input_cost_per_million_above, entry.output_cost_per_million_above) == (Decimal("16.00"), Decimal("60.00"))
    assert (entry.cache_read_cost_per_million_above, entry.cache_write_cost_per_million_above) == (
        Decimal("0.80"), Decimal("20.00"))
    cost = estimate_usage_cost(ID, CanonicalUsage(input_tokens=100_000, output_tokens=100_000), provider="openai")
    assert cost.amount_usd == Decimal("4.8")
    assert get_pricing_entry(f"{ID}-900k", provider="openai") == entry
    assert (("openai", "gpt-6.2-astra")) in _OFFICIAL_DOCS_PRICING  # ADD-KEEP


@pytest.mark.parametrize("model", [ID, f"openai-codex/{ID}", f"{ID}-900k"])
def test_effort_ladder(model):
    assert codex_supported_efforts(model) == CODEX_ASTRA_EFFORTS
    assert clamp_effort("max", codex_supported_efforts(model)) == "max"
    assert clamp_effort("ultra", codex_supported_efforts(model)) == "max"
    assert clamp_effort("none", codex_supported_efforts(model)) == "low"


def test_relay_keeps_the_no_disable_ladder():
    """Like gpt-6.2-astra: a relay route must not get the legacy set (it carries ``none``)."""
    from agent.transports.codex import _codex_efforts_for_route

    assert _codex_efforts_for_route(ID, "http://127.0.0.1:18812/v1") == CODEX_ASTRA_EFFORTS


def test_native_compaction_on_official_codex_oauth():
    from agent.native_compaction import is_native_compaction_model

    assert is_native_compaction_model(ID, provider="openai-codex", base_url=CODEX_URL)
    assert not is_native_compaction_model(ID, provider="cpa", base_url="http://127.0.0.1:18812/v1")


def test_ultrafast_decision_is_declined():
    """The catalog lists only the ``priority`` tier and no Ultrafast turn has been measured on this id."""
    from hermes_cli.fast_mode_contracts import ULTRAFAST_CAPABILITY_CONTRACT, ULTRAFAST_NOT_SUPPORTED
    from hermes_cli.models import resolve_fast_mode_overrides
    from hermes_cli.models_catalog_static import _OPENAI_ULTRAFAST_MODELS

    assert ID not in ULTRAFAST_CAPABILITY_CONTRACT["models"] and ID not in _OPENAI_ULTRAFAST_MODELS
    assert str(ULTRAFAST_NOT_SUPPORTED.get(ID, "")).strip()
    assert resolve_fast_mode_overrides(ID, provider="openai-codex", tier="ultrafast") is None
    assert "gpt-6.2-astra" in ULTRAFAST_CAPABILITY_CONTRACT["models"]  # ADD-KEEP
