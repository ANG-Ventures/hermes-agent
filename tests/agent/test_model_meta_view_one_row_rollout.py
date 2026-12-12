"""One-row rollout: a new model id needs no runtime code edit.

The registry view (``<root>/config/model-meta.json``) already carried ``context`` and four price keys. This
extends the read to ``family``, ``pricing.tiers``, ``lane_context`` and ``speed_tiers``, so an id in no
built-in table (``gpt-9.1-astra`` below) behaves like a built-in Astra from its row alone. Ids with no row keep
the built-in answers. A row's ``efforts`` / ``default_effort`` are not read: every effort decision follows the
built-in tables, reached through ``family`` for a row-only Astra.
"""
import json
import os
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from agent import model_metadata as mm
from agent.reasoning_effort import CODEX_ASTRA_EFFORTS, CODEX_GPT56_EFFORTS, codex_supported_efforts, is_astra_model
from agent.usage_pricing import CanonicalUsage, estimate_usage_cost, get_pricing_entry

pytestmark = pytest.mark.real_codex_context_policy

ID = "gpt-9.1-astra"  # made up: in no built-in table
OTHER = "gpt-9.2-sol"  # made up: a row that keeps ``none`` and lists Ultrafast
CODEX_URL = "https://chatgpt.com/backend-api/codex"
API_URL = "https://api.openai.com/v1"

ROW = {
    "family": "astra",
    "context": 1050000,
    "lane_context": {"codex-oauth": {"advertised": 272000, "verified": 900000}},
    "pricing": {"input": 8, "output": 40, "cache_read": 0.4, "cache_write": 10,
                "tiers": [{"above_input_tokens": 272000, "input": 16, "output": 60, "cache_read": 0.8,
                           "cache_write": 20}]},
    "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"], "default_effort": "medium",
    "speed_tiers": ["priority"],
}
OTHER_ROW = {
    "efforts": ["none", "low", "medium", "high", "persistent"], "default_effort": "high",
    "speed_tiers": ["priority", "ultrafast"],
}


def _write(root, name, body):
    path = root / "config" / name
    path.write_text(json.dumps(body), encoding="utf-8")
    st = path.stat()  # same-size rewrites inside one mtime tick must still be seen
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    cfg = root / "config.yaml"
    cfg.write_text("model:\n  codex_context_policy: large\n", encoding="utf-8")
    import importlib

    config_mod = importlib.import_module("hermes_cli.config")
    monkeypatch.setattr(config_mod, "get_config_path", lambda: cfg)
    config_mod._RAW_CONFIG_CACHE.clear()
    config_mod._LOAD_CONFIG_CACHE.clear()
    return root


@pytest.fixture
def view(home):
    _write(home, "model-meta.json", {"_generated": "test", "models": {ID: ROW, OTHER: OTHER_ROW}})
    return home


def _codex_ctx(model, live=None):
    fake = MagicMock()
    fake.status_code = 200 if live else 401
    fake.json.return_value = {"models": live} if live else {}
    mm._codex_oauth_context_cache = {}
    token = "expired-token"
    if live:
        import base64

        body = base64.urlsafe_b64encode(json.dumps({"sub": "u", "exp": 4_102_444_800}).encode()).decode().rstrip("=")
        token = f"e30.{body}.sig"
    with patch("agent.model_metadata.model_metadata_http.get", return_value=fake), \
         patch("agent.model_metadata.get_cached_context_length", return_value=None), \
         patch("agent.model_metadata.save_context_length"):
        return mm.get_model_context_length(model=model, base_url=CODEX_URL, api_key=token, provider="openai-codex")


def _reasoning(model, effort=None, **params):
    from agent.transports.codex import _resolve_reasoning

    cfg = {"effort": effort} if effort else None
    return _resolve_reasoning(model, {"reasoning_config": cfg, "is_codex_backend": True, "base_url": CODEX_URL, **params})


def _wire_reasoning(model, base_url, reasoning_config, provider=None, **params):
    from agent.transports.codex import ResponsesApiTransport

    kw = ResponsesApiTransport().build_kwargs(
        model=model, messages=[{"role": "user", "content": "Hi"}], tools=[], base_url=base_url,
        provider=provider, reasoning_config=reasoning_config, **params)
    return (kw.get("reasoning") or {}).get("effort")


# ── family ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", [ID, f"cpa/{ID}", f"{ID}-900k", f"openai-codex/{ID.upper()}-900K"])
def test_family_row_makes_an_astra(view, model):
    assert is_astra_model(model)


def test_sanitizer_applies_and_none_becomes_low(view):
    from agent.transports.codex import _sanitize_astra_request_kwargs

    kwargs = {"reasoning": {"effort": "none"}, "temperature": 0.2, "top_p": 1}
    _sanitize_astra_request_kwargs(kwargs, ID, API_URL)
    assert kwargs == {"reasoning": {"effort": "low"}}


def test_native_compaction_follows(view):
    from agent.native_compaction import is_native_compaction_model

    assert is_native_compaction_model(ID, provider="openai-codex", base_url=CODEX_URL)


# ── efforts: built-in tables only; ``family`` is the one row input ───────


@pytest.mark.parametrize("model", [ID, f"openai-codex/{ID}", f"{ID}-900k"])
def test_family_row_gets_the_builtin_astra_ladder(view, model):
    # Same ladder and sanitizer as gpt-6.2-astra: the row's ``efforts`` / ``default_effort`` play no part.
    assert codex_supported_efforts(model) == CODEX_ASTRA_EFFORTS
    assert codex_supported_efforts(model) == codex_supported_efforts("gpt-6.2-astra")
    assert _reasoning(model) == _reasoning("gpt-6.2-astra")
    assert _reasoning(model, "none") == _reasoning("gpt-6.2-astra", "none")


def _effort_decisions(model):
    from agent.transports.codex import _codex_efforts_for_route
    from hermes_cli.models import github_model_reasoning_efforts

    relay = "http://127.0.0.1:18812/v1"
    return (
        is_astra_model(model), codex_supported_efforts(model), _codex_efforts_for_route(model, relay),
        _reasoning(model), _reasoning(model, "xhigh"), _reasoning(model, "minimal"),
        _wire_reasoning(model, relay, {"enabled": False}, provider="custom:relay"),
        _wire_reasoning(model, relay, {"effort": "max"}, provider="custom:relay"),
        _wire_reasoning(model, CODEX_URL, {"effort": "minimal"}, is_codex_backend=True),
        github_model_reasoning_efforts(model),
        _wire_reasoning(model, "https://api.githubcopilot.com", {"effort": "high"}, is_github_responses=True,
                        github_reasoning_extra={"effort": "high"}),
    )


@pytest.mark.parametrize("model", [OTHER, "gpt-6.3-astra", "gpt-6-astra", "gpt-5.5"])
def test_row_efforts_and_default_effort_are_ignored(home, model):
    # A row with no ``family`` but with ``efforts`` / ``default_effort``: every effort decision is main's.
    before = _effort_decisions(model)  # no view file at all
    _write(home, "model-meta.json", {"models": {model: {
        "efforts": ["minimal", "low", "persistent"], "default_effort": "low", "context": 400000}}})
    assert _effort_decisions(model) == before


# ── pricing.tiers ────────────────────────────────────────────────────────


def test_row_price_tiers(view):
    entry = get_pricing_entry(ID, provider="openai")
    assert entry is not None and entry.tier_threshold_tokens == 272_000
    assert (entry.input_cost_per_million_above, entry.output_cost_per_million_above) == (Decimal("16"), Decimal("60"))
    assert (entry.cache_read_cost_per_million_above, entry.cache_write_cost_per_million_above) == (
        Decimal("0.8"), Decimal("20"))
    above = estimate_usage_cost(ID, CanonicalUsage(input_tokens=300_000, output_tokens=100_000), provider="openai")
    below = estimate_usage_cost(ID, CanonicalUsage(input_tokens=100_000, output_tokens=100_000), provider="openai")
    assert above.amount_usd == Decimal("10.8")  # 0.3M x $16 + 0.1M x $60
    assert below.amount_usd == Decimal("4.8")  # 0.1M x $8 + 0.1M x $40


# ── lane_context ─────────────────────────────────────────────────────────


def test_row_codex_window(view):
    assert mm.is_codex_900k_base(ID) and mm.is_codex_context_variant(f"{ID}-900k")
    assert _codex_ctx(ID) == 900_000
    assert _codex_ctx(f"{ID}-900k") == 900_000


def test_row_codex_window_under_advertised(view, monkeypatch):
    monkeypatch.setattr(mm, "codex_context_policy", lambda: mm.CODEX_CONTEXT_POLICY_ADVERTISED)
    assert _codex_ctx(ID) == 272_000
    assert _codex_ctx(f"{ID}-900k") == 900_000


def test_live_catalog_still_caps_the_row_window(view):
    live = [{"slug": ID, "context_window": 272_000, "max_context_window": 872_000}]
    assert _codex_ctx(ID, live=live) == 872_000


# ── speed_tiers ──────────────────────────────────────────────────────────


def test_row_speed_tiers(view):
    from hermes_cli.models import model_supports_ultrafast, resolve_fast_mode_capability, resolve_fast_mode_overrides

    assert resolve_fast_mode_overrides(ID, provider="openai-codex") == {"service_tier": "priority"}
    assert resolve_fast_mode_overrides(ID, provider="openai-codex", tier="ultrafast") is None
    assert not model_supports_ultrafast(ID)
    cap = resolve_fast_mode_capability(model=ID, provider="openai-codex", api_mode="codex_responses")
    assert cap.supported and cap.request_overrides == {"service_tier": "fast"}
    # A row's ``ultrafast`` is ignored: Ultrafast stays with the built-in tables, which carry its tariff.
    assert not model_supports_ultrafast(OTHER)
    assert resolve_fast_mode_overrides(OTHER, provider="openai-codex", tier="ultrafast") is None


def test_empty_speed_tiers_offers_no_fast(home):
    _write(home, "model-meta.json", {"models": {ID: {**ROW, "speed_tiers": []}}})
    from hermes_cli.models import resolve_fast_mode_overrides

    assert resolve_fast_mode_overrides(ID, provider="openai-codex") is None


# ── no row: the built-in answers ─────────────────────────────────────────


def _snapshot(model):
    from hermes_cli.models import model_supports_ultrafast, resolve_fast_mode_capability, resolve_fast_mode_overrides

    entry = get_pricing_entry(model, provider="openai")
    return (
        is_astra_model(model), is_astra_model(f"{model}-900k"), codex_supported_efforts(model), _reasoning(model),
        entry, mm.is_codex_900k_base(model), _codex_ctx(model),
        resolve_fast_mode_overrides(model, provider="openai-codex"), model_supports_ultrafast(model),
        resolve_fast_mode_capability(model=model, provider="openai-codex", api_mode="codex_responses"),
        estimate_usage_cost(model, CanonicalUsage(input_tokens=300_000, output_tokens=1), provider="openai").amount_usd,
    )


@pytest.mark.parametrize("model", ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-5.5", "gpt-9.9-unknown"])
def test_ids_without_a_row_are_unchanged(home, model):
    before = _snapshot(model)  # no view file at all
    _write(home, "model-meta.json", {"models": {ID: ROW, OTHER: OTHER_ROW}})
    assert _snapshot(model) == before


def test_builtin_astra_without_row_keeps_its_tables(view):
    assert is_astra_model("gpt-6.3-astra") and codex_supported_efforts("gpt-6.3-astra") == CODEX_ASTRA_EFFORTS
    assert codex_supported_efforts("gpt-6-sol") == CODEX_GPT56_EFFORTS
    assert not is_astra_model("gpt-9.2-sol")


# ── Prism round 1 ────────────────────────────────────────────────────────


def test_verified_only_row_is_the_last_codex_fallback(home):
    _write(home, "model-meta.json", {"models": {ID: {"family": "astra", "context": 1050000,
                                                     "lane_context": {"codex-oauth": {"verified": 900000}}}}})
    assert mm._resolve_codex_oauth_context_length_with_source(ID) == (900_000, "fallback")


def test_row_bump_never_lowers_a_larger_catalog_window(home):
    _write(home, "model-meta.json", {"models": {ID: {**ROW, "lane_context": {"codex-oauth": {
        "advertised": 1_000_000, "verified": 900_000}}}}})
    live = [{"slug": ID, "context_window": 1_000_000, "max_context_window": 1_000_000}]
    assert _codex_ctx(ID, live=live) == 1_000_000


@pytest.mark.parametrize("tiers,expect", [([], frozenset()), ([1, None, " "], None), (["Priority"], frozenset({"priority"}))])
def test_speed_tiers_parsing(home, tiers, expect):
    from hermes_cli.model_registry import registry_speed_tiers

    _write(home, "model-meta.json", {"models": {ID: {**ROW, "speed_tiers": tiers}}})
    assert registry_speed_tiers(ID) == expect


def test_auto_provider_fast_honours_the_row(view):
    from hermes_cli.models import resolve_fast_mode_capability_for_configured_route

    cap = resolve_fast_mode_capability_for_configured_route(model=ID, provider="auto", api_mode="chat_completions")
    assert cap.supported


# ── operator ruling 2026-12-11 19:10: a row adds a new id, never changes a built-in one ──


def _codex_resolve(model, live_ctx=None, live_max=None):
    if live_ctx is None:
        return mm._resolve_codex_oauth_context_length_with_source(model)
    with patch.object(mm, "_fetch_codex_oauth_context_lengths_with_source", return_value=({model: live_ctx}, True)), \
         patch.object(mm, "_codex_oauth_max_context_cache", {"f": {model: live_max}}), \
         patch.object(mm, "_codex_oauth_token_fingerprint", return_value="f"):
        return mm._resolve_codex_oauth_context_length_with_source(model, "test-token")


def _codex_windows(model):
    return (mm.is_codex_900k_base(model), _codex_resolve(model), _codex_resolve(f"{model}-900k"),
            _codex_resolve(model, 272_000, 872_000), _codex_resolve(model, 500_000, 872_000))


@pytest.mark.parametrize("window", [
    {"advertised": 200000}, {"advertised": 272000}, {"advertised": 500000}, {"verified": 300000},
    {"verified": 900000}, {"verified": 950000}, {"advertised": 500000, "verified": 900000},
])
@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-5.4", "gpt-5.5"])
def test_row_never_changes_a_builtin_codex_window(home, model, window):
    before = _codex_windows(model)
    _write(home, "model-meta.json", {"models": {model: {"lane_context": {"codex-oauth": window}}}})
    assert _codex_windows(model) == before


def test_row_bump_never_lowers_the_live_catalog_window(home):
    _write(home, "model-meta.json", {"models": {ID: {"lane_context": {"codex-oauth": {
        "advertised": 500000, "verified": 900000}}}}})
    assert _codex_resolve(ID, 500_000, 400_000) == (500_000, "live")


def _costs(model):
    return tuple(
        estimate_usage_cost(model, CanonicalUsage(input_tokens=i, output_tokens=100_000), provider=p).amount_usd
        for i in (100_000, 300_000) for p in ("openai", "openrouter"))


@pytest.mark.parametrize("pricing", [
    {"input": 8, "output": 40, "tiers": [{"above_input_tokens": 272000, "input": 1, "output": 1}]},
    {"input": 1, "output": 1},
])
@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-5.4"])
def test_row_never_changes_a_builtin_price(home, model, pricing):
    with patch("agent.usage_pricing._trusted_models_dev_pricing_entry", return_value=None), \
         patch("agent.usage_pricing._external_pricing_entry", return_value=None):
        before = (get_pricing_entry(model, provider="openai"), _costs(model))
        _write(home, "model-meta.json", {"models": {model: {"pricing": pricing}}})
        assert (get_pricing_entry(model, provider="openai"), _costs(model)) == before


def _fast(model, provider, mode):
    from hermes_cli.models import model_supports_fast_mode, resolve_fast_mode_capability, resolve_fast_mode_overrides

    return (resolve_fast_mode_capability(model=model, provider=provider, api_mode=mode),
            resolve_fast_mode_overrides(model, provider=provider), model_supports_fast_mode(model))


@pytest.mark.parametrize("tiers", [[], [1, None, " "], ["ultrafast"], ["priority"]])
@pytest.mark.parametrize("model,provider,mode", [
    ("gpt-5.4", "openai", "codex_responses"), ("gpt-5.4", "openai-codex", "codex_responses"),
    ("claude-opus-4-8", "anthropic", "anthropic_messages"), ("gpt-4o", "openai", "chat_completions"),
])
def test_row_never_changes_a_builtin_fast_tier(home, model, provider, mode, tiers):
    before = _fast(model, provider, mode)
    _write(home, "model-meta.json", {"models": {model: {"speed_tiers": tiers, "pricing": {"input": 1, "output": 1}}}})
    assert _fast(model, provider, mode) == before


@pytest.mark.parametrize("model", ["gpt-5.4", "gpt-5.5", "gpt-6-sol"])
def test_row_never_changes_a_builtin_family(home, model):
    before = (is_astra_model(model), codex_supported_efforts(model), _reasoning(model, "none"))
    _write(home, "model-meta.json", {"models": {model: {"family": "astra"}}})
    assert (is_astra_model(model), codex_supported_efforts(model), _reasoning(model, "none")) == before


def test_row_astra_gets_the_builtin_no_disable_treatment_on_a_relay(view):
    relay = "http://127.0.0.1:18812/v1"
    for cfg in ({"effort": "none"}, {"enabled": False}, {"effort": "minimal"}, {"effort": "max"}):
        assert _wire_reasoning(ID, relay, cfg, provider="custom:relay") == _wire_reasoning(
            "gpt-6.2-astra", relay, cfg, provider="custom:relay"), cfg
    from agent.reasoning_effort import is_no_disable_model

    assert is_no_disable_model(ID) and is_no_disable_model(f"{ID}-900k") and is_no_disable_model("gpt-6.2-astra")
    assert not is_no_disable_model("gpt-6-astra") and not is_no_disable_model("gpt-9.9-unknown")


def test_price_tier_reads_one_snapshot_of_the_row(view):
    import itertools

    from hermes_cli import model_registry

    # The outside read's sequence: a valid row on the first two reads, ``pricing: []`` after (a rewrite mid-call).
    good = {"pricing": {"input": 1, "output": 1}}
    with patch.object(model_registry, "_meta_row", side_effect=itertools.chain([good, good], itertools.repeat({"pricing": []}))):
        cost = estimate_usage_cost(ID, CanonicalUsage(input_tokens=1_000_000, output_tokens=0), provider="openai")
    assert cost.amount_usd == Decimal("1")


def test_row_priority_needs_a_row_price(home):
    from hermes_cli.model_registry import registry_speed_tiers
    from hermes_cli.models import resolve_fast_mode_capability, resolve_fast_mode_capability_for_configured_route

    before = (resolve_fast_mode_capability(model=ID, provider="openai", api_mode="codex_responses"),
              resolve_fast_mode_capability_for_configured_route(model=ID, provider="auto", api_mode="chat_completions"))
    _write(home, "model-meta.json", {"models": {ID: {"family": "astra", "speed_tiers": ["priority"]}}})
    assert registry_speed_tiers(ID) is None
    after = (resolve_fast_mode_capability(model=ID, provider="openai", api_mode="codex_responses"),
             resolve_fast_mode_capability_for_configured_route(model=ID, provider="auto", api_mode="chat_completions"))
    assert after == before and not after[0].supported
