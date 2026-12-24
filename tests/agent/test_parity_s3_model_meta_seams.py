"""Slice 3 parity (lane 36): places where the fork's pricing and context rules were joined to upstream's."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

import agent.model_metadata as mm
from agent import usage_pricing as up

M = 1_000_000


def _usage(write=M, one_hour=0, **kw):
    return up.CanonicalUsage(cache_write_tokens=write, cache_write_by_ttl=(("1h", one_hour),) if one_hour else (), **kw)


def test_one_hour_writes_cost_2x_input_and_stay_one_cost_class():
    result = up.estimate_usage_cost("claude-opus-5-6", _usage(one_hour=400_000), provider="anthropic")
    # 600K at $5 (5m rate) + 400K at 2 x $4 input
    assert result.cost_cache_write_usd == result.amount_usd == Decimal("6.2")


def test_missing_write_rate_still_falls_back_to_input():
    entry = up.PricingEntry(input_cost_per_million=Decimal(2), source="official_docs_snapshot")
    notes: list[str] = []
    assert up._price_buckets(entry, _usage(), False, notes) == [0, 0, 0, Decimal(2)]
    assert notes == ["cache-write priced at input rate (no separate cache-write rate published)"]


def test_split_relay_bill_keeps_the_write_tier_per_request():
    entry = up.PricingEntry(
        input_cost_per_million=Decimal(1), output_cost_per_million=Decimal(1), cache_read_cost_per_million=Decimal(1),
        cache_write_cost_per_million=Decimal(1), tier_threshold_tokens=500_000,
        input_cost_per_million_above=Decimal(10), cache_write_cost_per_million_above=Decimal(10), source="official_docs_snapshot")
    last = _usage(600_000, 600_000)
    parts = up._multi_request_tier_parts(entry, _usage(700_000, 700_000), [], last_prompt=600_000, last_usage=last, requests=2)
    # earlier 100K at 2 x $1, last 600K above the tier at 2 x $10
    assert parts[3] == Decimal("0.2") + Decimal(12)


def test_unknown_flags_survive_a_sum_with_ttl_detail():
    total = _usage(10, 10) + up.CanonicalUsage.fully_unknown()
    assert total.total_tokens_unknown and total.cache_write_by_ttl == () and total.cache_write_tokens == 10


@pytest.mark.parametrize("at,factor", [(datetime(2027, 3, 1, 7, 59, tzinfo=UTC), 3), (datetime(2027, 3, 1, 8, tzinfo=UTC), 6)])
def test_ultrafast_is_priced_at_the_turns_own_time(at, factor):
    usage = up.CanonicalUsage(input_tokens=100_000, raw_usage={"service_tier": "ultrafast"})
    cost = up.estimate_usage_cost("gpt-6.2-sol", usage, provider="openai-api", at=at)
    assert cost.amount_usd == Decimal("0.2") * factor


def test_relay_lane_uses_its_cached_window_without_a_probe(monkeypatch):
    probes = []
    monkeypatch.setattr(mm, "_query_local_context_length", lambda *a, **k: probes.append(a) or 200_000)
    monkeypatch.setattr(mm, "_invalidate_cached_context_length", lambda *a: None)
    monkeypatch.setattr(mm, "save_context_length", lambda *a, **k: None)
    url = "http://127.0.0.1:18811/anthropic"
    assert mm._validate_cached_context_length("claude-opus-5-5", url, M, provider="claude-alr") == M
    assert probes == []
    assert mm._validate_cached_context_length("claude-opus-5-5", url, M, provider="custom") == 200_000
    assert probes


def test_drop_rules_still_apply_to_a_relay_lane(monkeypatch):
    dropped = []
    monkeypatch.setattr(mm, "_invalidate_cached_context_length", lambda *a: dropped.append(a))
    assert mm._validate_cached_context_length("claude-opus-5-5", "http://127.0.0.1:18811/anthropic", 0, provider="claude-alr") is None
    assert dropped


def test_offline_cross_provider_lookup_never_fetches(monkeypatch):
    from agent import model_metadata_http, models_dev
    calls = []
    monkeypatch.setattr(model_metadata_http, "is_offline", lambda: True)
    monkeypatch.setattr(models_dev, "fetch_models_dev", lambda **kw: calls.append(kw) or {})
    assert models_dev.lookup_models_dev_context_any_provider("some-model") is None
    assert calls == [{"allow_network": False}]


@pytest.mark.parametrize("cached,answer", [(200_000, M), (0, None)])
def test_an_offline_read_never_rewrites_a_cached_window(monkeypatch, cached, answer):
    """The status bar resolves offline. A stale aggregator row is answered from the registry, an invalid one is
    refused, and the cache file stays as it was until a live turn resolves the model."""
    from agent import model_metadata_http, models_dev
    url = "https://aggregator.example/v1"
    monkeypatch.setattr(models_dev, "lookup_models_dev_context_any_provider", lambda _model: M)
    path = mm._get_context_cache_path()
    mm._write_context_cache({mm._context_cache_key("some-model", url): cached}, {})
    before = path.read_bytes()
    with model_metadata_http.offline():
        assert mm._validate_cached_context_length("some-model", url, cached, provider="some-aggregator") == answer
    assert path.read_bytes() == before
    assert mm._validate_cached_context_length("some-model", url, cached, provider="some-aggregator") == answer
    assert path.read_bytes() != before


def test_family_rows_survive_the_anthropic_catalog_sync(monkeypatch):
    from agent import anthropic_limits
    monkeypatch.setattr(anthropic_limits, "load_catalog", lambda: {"probe": 1})
    monkeypatch.setattr(anthropic_limits, "context_rows", lambda _cat: {"claude-opus-9": M})
    monkeypatch.setitem(mm._anthropic_rows_applied, "catalog", None)
    monkeypatch.setattr(mm, "DEFAULT_CONTEXT_LENGTHS", dict(mm.DEFAULT_CONTEXT_LENGTHS))
    assert mm._longest_key_match(mm.DEFAULT_CONTEXT_LENGTHS, "claude-haiku-5") == ("claude-haiku-5", M)
    assert mm._longest_key_match(mm.DEFAULT_CONTEXT_LENGTHS, "claude-mythos-6") == ("claude-mythos", M)
    assert mm._longest_key_match(mm.DEFAULT_CONTEXT_LENGTHS, "claude-haiku-4-5") == ("claude", 200_000)


def test_only_the_catch_all_value_is_a_stale_haiku_5_row():
    assert mm._stale_pre_catalog_cache_entry("claude-haiku-5-5", 200_000)
    assert not mm._stale_pre_catalog_cache_entry("claude-haiku-5-5", 500_000)  # a provider-imposed window stays
