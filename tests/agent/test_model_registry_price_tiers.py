"""One-row rollout PR2 (t_7864c5a1, design t_c8bc2df3): a registry row's ``pricing.tiers`` prices a NEW id
with the same whole-request tier as a built-in tiered entry. Built-in ids never read a row price.

On main the row's ``tiers`` were dropped, so a turn above the threshold was priced at the base rates.
"""
import json
import logging
import os
from decimal import Decimal

import pytest

from agent.model_identity import model_identity
from agent.usage_pricing import CanonicalUsage, estimate_usage_cost, get_pricing_entry
from hermes_cli import model_registry

NEW = "gpt-9.1-astra"  # in no built-in table
BUILTIN = "gpt-6.3-astra"  # built-in: $8/$40/$0.40/$10, above 272K $16/$60/$0.80/$20

TIERED = {
    "input": 8, "output": 40, "cache_read": 0.4, "cache_write": 10,
    "tiers": [{"above_input_tokens": 272_000, "input": 16, "output": 60, "cache_read": 0.8, "cache_write": 20}],
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(model_registry, "_pricing_logged", set(), raising=False)
    return root


def _meta(root, rows):
    path = root / "config" / "model-meta.json"
    path.write_text(json.dumps({"_generated": "test", "rendered_from": "x", "models": rows}), encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


USAGES = [
    CanonicalUsage(input_tokens=100_000, output_tokens=100_000),
    CanonicalUsage(input_tokens=272_000, output_tokens=100_000),  # at the threshold: base
    CanonicalUsage(input_tokens=200_000, cache_read_tokens=80_000, cache_write_tokens=20_000,
                   output_tokens=100_000),  # 300K prompt: above
]


@pytest.mark.parametrize("usage", USAGES)
def test_row_tier_prices_new_id_like_the_builtin(home, usage):
    assert not model_identity(NEW).builtin and model_identity(BUILTIN).builtin
    _meta(home, {NEW: {"pricing": TIERED}})
    got = estimate_usage_cost(NEW, usage, provider="openai")
    want = estimate_usage_cost(BUILTIN, usage, provider="openai")
    assert want.amount_usd is not None
    assert got.amount_usd == want.amount_usd
    assert (got.cost_input_usd, got.cost_output_usd, got.cost_cache_read_usd, got.cost_cache_write_usd) == (
        want.cost_input_usd, want.cost_output_usd, want.cost_cache_read_usd, want.cost_cache_write_usd)


def test_row_tier_amounts(home):
    _meta(home, {NEW: {"pricing": TIERED}})
    cost = lambda n: estimate_usage_cost(  # noqa: E731
        NEW, CanonicalUsage(input_tokens=n, output_tokens=100_000), provider="openai").amount_usd
    assert (cost(100_000), cost(272_000), cost(300_000)) == (Decimal("4.8"), Decimal("6.176"), Decimal("10.8"))
    entry = get_pricing_entry(NEW, provider="openai")
    assert entry.tier_threshold_tokens == 272_000
    assert entry.input_cost_per_million_above == Decimal("16")


def test_builtin_id_ignores_contradicting_row_price(home):
    usage = CanonicalUsage(input_tokens=300_000, output_tokens=100_000)
    want = estimate_usage_cost(BUILTIN, usage, provider="openai").amount_usd
    want_entry = get_pricing_entry(BUILTIN, provider="openai")
    _meta(home, {BUILTIN: {"pricing": {"input": 1, "output": 1,
                                       "tiers": [{"above_input_tokens": 1000, "input": 1, "output": 1}]}}})
    assert estimate_usage_cost(BUILTIN, usage, provider="openai").amount_usd == want == Decimal("10.8")
    assert get_pricing_entry(BUILTIN, provider="openai") == want_entry


@pytest.mark.parametrize("pricing", [
    {"input": 8, "tiers": TIERED["tiers"]},  # no base output
    {**TIERED, "tiers": "above-272k"},
    {**TIERED, "tiers": [{"above_input_tokens": 272_000, "input": 16}]},  # tier with no output
    {**TIERED, "tiers": [{"above_input_tokens": 0, "input": 16, "output": 60}]},
    {**TIERED, "tiers": [{"above_input_tokens": True, "input": 16, "output": 60}]},
    {**TIERED, "tiers": [{"above_input_tokens": 272_000, "input": -1, "output": 60}]},
    {**TIERED, "tiers": [TIERED["tiers"][0], {"above_input_tokens": 500_000, "input": 32, "output": 90}]},
])
def test_invalid_row_price_is_ignored_whole_with_one_log_line(home, caplog, pricing):
    no_row = get_pricing_entry(NEW, provider="openai")
    _meta(home, {NEW: {"pricing": pricing}})
    with caplog.at_level(logging.WARNING, logger="hermes_cli.model_registry"):
        for _ in range(3):
            assert model_registry.registry_pricing(NEW) is None
            assert get_pricing_entry(NEW, provider="openai") == no_row
    lines = [r for r in caplog.records if "ignoring the pricing row" in r.getMessage()]
    assert len(lines) == 1 and NEW in lines[0].getMessage()


def test_empty_tiers_is_flat_price(home):
    _meta(home, {NEW: {"pricing": {"input": 8, "output": 40, "tiers": []}}})
    entry = get_pricing_entry(NEW, provider="openai")
    assert entry.tier_threshold_tokens is None and entry.input_cost_per_million == Decimal("8")
