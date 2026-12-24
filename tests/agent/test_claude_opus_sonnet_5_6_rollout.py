"""claude-opus-5-6 / claude-sonnet-5-6 rollout (2026-12-21, t_87a1d18a). ADD-KEEP: 5-5 untouched.

Operator probe on 2026-12-21 (direct Messages API, subscription seat), both new ids:
- ``thinking: {"type": "disabled"}`` and ``{"type": "between_tools"}`` answer 400:
  '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" and
  to minimize thinking, set "output_config.effort" to "low".'
- ``thinking: {"type": "adaptive"}`` with ``output_config.effort`` low / xhigh / max answer 200.
- ``tool_choice`` ``any`` and ``tool`` answer 400.

Prices: announcement (https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6) for input/output,
models.dev ``anthropic.models.<id>.cost`` (fetched 2026-12-21) for cache read/write. Context 1M.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

from agent.anthropic_adapter import (
    _accepts_forced_tool_choice,
    _accepts_thinking_disable,
    _forbids_sampling_params,
    _get_anthropic_max_output,
    _supports_adaptive_thinking,
    _supports_xhigh_effort,
    build_anthropic_kwargs,
)
from hermes_constants import parse_reasoning_effort

NEW_IDS = ("claude-opus-5-6", "claude-sonnet-5-6")
# Every spelling a route can hand the adapter: bare, vendor/lane-prefixed, dotted.
NEW_SPELLINGS = (
    "claude-opus-5-6", "anthropic/claude-opus-5.6", "claude-alr/claude-opus-5-6", "claude-opus-5.6",
    "claude-sonnet-5-6", "anthropic/claude-sonnet-5.6", "claude-alr/claude-sonnet-5-6", "claude-sonnet-5.6",
)

MESSAGES = [{"role": "user", "content": "hello"}]
TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the weather",
        "parameters": {"type": "object", "properties": {"location": {"type": "string"}}, "required": ["location"]},
    },
}]


def _kwargs(model: str, *, reasoning_config=None, tools=None, tool_choice=None, **extra):
    return build_anthropic_kwargs(
        model=model, messages=MESSAGES, tools=tools, max_tokens=4096,
        reasoning_config=reasoning_config, tool_choice=tool_choice, **extra,
    )


# ── D-1: thinking is mandatory; "off" sends adaptive at effort low ─────────────────────────

@pytest.mark.parametrize("model", NEW_SPELLINGS)
@pytest.mark.parametrize("effort", ["none", "disabled", False])
def test_off_sends_adaptive_low_never_disabled(model, effort):
    reasoning_config = parse_reasoning_effort(effort)
    assert reasoning_config == {"enabled": False}, effort
    kwargs = _kwargs(model, reasoning_config=reasoning_config)
    assert kwargs["thinking"]["type"] == "adaptive", kwargs.get("thinking")
    assert kwargs["output_config"] == {"effort": "low"}
    assert kwargs["thinking"]["type"] not in ("disabled", "between_tools")


@pytest.mark.parametrize("model", NEW_SPELLINGS)
def test_new_ids_refuse_a_thinking_disable(model):
    assert _accepts_thinking_disable(model) is False


@pytest.mark.parametrize("model", NEW_SPELLINGS)
def test_off_with_preserved_thinking_keeps_the_binding_on_adaptive(model):
    kwargs = _kwargs(model, reasoning_config={"enabled": False}, preserve_thinking=True)
    assert kwargs["thinking"]["type"] == "adaptive"
    assert "block_binding" in kwargs["thinking"]


# ── D-2: forced tool choice is refused; the auto substitution applies ──────────────────────

@pytest.mark.parametrize("model", NEW_SPELLINGS)
def test_new_ids_refuse_forced_tool_choice(model):
    assert _accepts_forced_tool_choice(model) is False


@pytest.mark.parametrize("model", NEW_SPELLINGS)
@pytest.mark.parametrize("tool_choice", ["required", "get_weather"])
def test_forced_tool_choice_downgrades_to_auto(model, tool_choice):
    kwargs = _kwargs(model, tools=TOOLS, tool_choice=tool_choice)
    assert kwargs["tool_choice"] == {"type": "auto"}
    assert "strict" not in kwargs["tools"][0]  # the existing substitution: auto, no blanket strict


# ── D-3: effort ladder, context, output cap, prices, picker lists ──────────────────────────

@pytest.mark.parametrize("model", NEW_IDS)
@pytest.mark.parametrize("effort,wire", [("low", "low"), ("medium", "medium"), ("high", "high"),
                                         ("xhigh", "xhigh"), ("max", "max")])
def test_effort_ladder_reaches_the_wire(model, effort, wire):
    assert _supports_adaptive_thinking(model) and _supports_xhigh_effort(model)
    kwargs = _kwargs(model, reasoning_config={"enabled": True, "effort": effort})
    assert kwargs["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert kwargs["output_config"] == {"effort": wire}


@pytest.mark.parametrize("model", NEW_IDS)
def test_context_length_is_1m_from_the_explicit_row(model):
    from agent.model_metadata import ANTHROPIC_CONTEXT_FALLBACK, get_model_context_length

    assert (model, 1_000_000) in ANTHROPIC_CONTEXT_FALLBACK
    with patch("agent.model_metadata.get_cached_context_length", return_value=None), \
         patch("agent.model_metadata.fetch_model_metadata", return_value={}), \
         patch("agent.model_metadata.fetch_endpoint_model_metadata", return_value={}), \
         patch("agent.models_dev.lookup_models_dev_context", return_value=None):
        assert get_model_context_length(model) == 1_000_000


@pytest.mark.parametrize("model", NEW_IDS)
def test_output_cap_is_128k(model):
    assert _get_anthropic_max_output(model) == 128_000  # models.dev limit.output


@pytest.mark.parametrize("model,rates", [
    ("claude-opus-5-6", ("4.00", "20.00", "0.20", "5.00")),
    ("claude-sonnet-5-6", ("2.00", "10.00", "0.10", "2.50")),
])
def test_pricing_rows(model, rates):
    from agent.usage_pricing import get_pricing_entry

    entry = get_pricing_entry(model, provider="anthropic")
    assert entry is not None
    got = (entry.input_cost_per_million, entry.output_cost_per_million,
           entry.cache_read_cost_per_million, entry.cache_write_cost_per_million)
    assert got == tuple(Decimal(r) for r in rates)
    assert entry.pricing_version.endswith("5-6-2026-12")


@pytest.mark.parametrize("provider", ["anthropic", "claude-apr", "claude-alr", "claude-bpx-3", "", None])
def test_opus_5_6_turn_prices(provider):
    from agent.usage_pricing import CanonicalUsage, estimate_usage_cost, has_known_pricing

    usage = CanonicalUsage(input_tokens=100_000, output_tokens=10_000,
                           cache_read_tokens=200_000, cache_write_tokens=4_000)
    # 100000*4/1e6 + 10000*20/1e6 + 200000*0.20/1e6 + 4000*5/1e6 = 0.66
    result = estimate_usage_cost("claude-opus-5-6", usage, provider=provider)
    assert result.amount_usd is not None, provider
    assert float(result.amount_usd) == pytest.approx(0.66), (provider, result.amount_usd)
    assert has_known_pricing("claude-opus-5-6", provider=provider), provider


def test_model_lists_carry_5_6_beside_5_5():
    from hermes_cli.models import OPENROUTER_MODELS, _PROVIDER_MODELS

    anthropic = _PROVIDER_MODELS["anthropic"]
    assert "claude-opus-5-6" in anthropic and "claude-sonnet-5-6" in anthropic
    assert "claude-opus-5-5" in anthropic  # ADD-KEEP
    or_ids = [mid for mid, _ in OPENROUTER_MODELS]
    for mid in ("anthropic/claude-opus-5.6", "anthropic/claude-sonnet-5.6",
                "anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5"):
        assert mid in or_ids, mid


# ── D-4: existing ids are frozen at their base (dc2c8ec650e) values ────────────────────────

# model -> (accepts thinking disable, accepts forced tool choice, adaptive, xhigh, forbids sampling,
#           thinking kwargs for "off"). Read on base dc2c8ec650e before this change.
BASE = {
    "claude-opus-5-5": (False, False, True, True, True, {}),
    # v0.21.6 parity: probed on the claude-alr relay 2026-12-22, ``disabled`` answers 400, ``between_tools`` 200.
    "claude-sonnet-5-5": (False, True, True, True, True, {"thinking": {"type": "between_tools"}}),
    "claude-fable-5-2": (False, False, True, True, True, {}),
    "claude-haiku-5-5": (True, True, True, True, True, {"thinking": {"type": "disabled"}}),
}


@pytest.mark.parametrize("model", sorted(BASE))
def test_existing_ids_unchanged(model):
    from agent.anthropic_adapter import _thinking_kwargs

    got = (
        _accepts_thinking_disable(model), _accepts_forced_tool_choice(model),
        _supports_adaptive_thinking(model), _supports_xhigh_effort(model), _forbids_sampling_params(model),
        _thinking_kwargs({"enabled": False}, model, 4096),
    )
    assert got == BASE[model]
