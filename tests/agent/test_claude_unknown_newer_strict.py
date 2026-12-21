"""An unknown Claude id NEWER than every id its family knows gets the strictest known request shape.

Opus 5.5 (2026-09) and Opus/Sonnet 5.6 (2026-12-21) each answered 400 to a thinking disable, to
``between_tools`` and to a forced ``tool_choice`` while the adapter's predicates said all three
were fine, so each release needed a runtime PR. A too-strict guess costs adaptive/low where off was
wanted and ``auto`` where a forced call was wanted; a too-loose guess costs a failed turn.

Kill switch: ``HERMES_CLAUDE_UNKNOWN_NEWER_STRICT=0`` restores base behaviour for unknown ids.
"""

from __future__ import annotations

import pytest

from agent import anthropic_adapter as aa
from agent.anthropic_adapter import (
    _accepts_forced_tool_choice,
    _accepts_thinking_disable,
    _thinking_kwargs,
    build_anthropic_kwargs,
    off_reasoning_wire_effort,
)

KILL = "HERMES_CLAUDE_UNKNOWN_NEWER_STRICT"

# Made-up ids: in no built-in table, newer than the family's newest known id.
UNKNOWN_NEWER = (
    "claude-opus-5-7", "claude-opus-5.7", "anthropic/claude-opus-5.7", "claude-alr/claude-opus-5-7",
    "claude-opus-5-7-20270101", "claude-opus-5-7:1m", "claude-opus-6",
    "claude-sonnet-6", "claude-sonnet-5-7", "anthropic/claude-sonnet-6",
    "claude-fable-5-3", "claude-fable-5.3", "claude-fable-6",
    "claude-mythos-5-3", "claude-mythos-6-0",
)

MESSAGES = [{"role": "user", "content": "hello"}]
TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather", "description": "Get the weather",
        "parameters": {"type": "object", "properties": {"location": {"type": "string"}}},
    },
}]


def _kwargs(model, **kw):
    return build_anthropic_kwargs(model=model, messages=MESSAGES, max_tokens=4096, **kw)


# ── D-1: the property ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("model", ("claude-opus-5-7", "claude-sonnet-6", "claude-fable-5-3"))
def test_card_ids_off_never_disabled_and_forced_tool_downgrades(model, monkeypatch):
    monkeypatch.delenv(KILL, raising=False)
    off = _kwargs(model, tools=None, reasoning_config={"enabled": False})
    assert (off.get("thinking") or {}).get("type") not in ("disabled", "between_tools"), off
    for choice in ("required", "get_weather"):
        kw = _kwargs(model, tools=TOOLS, reasoning_config=None, tool_choice=choice)
        assert kw["tool_choice"] == {"type": "auto"}, (choice, kw["tool_choice"])


@pytest.mark.parametrize("model", UNKNOWN_NEWER)
def test_unknown_newer_takes_the_strict_shape(model, monkeypatch):
    monkeypatch.delenv(KILL, raising=False)
    assert _accepts_thinking_disable(model) is False
    assert _accepts_forced_tool_choice(model) is False
    assert off_reasoning_wire_effort(model) == "low"
    assert _thinking_kwargs({"enabled": False}, model, 4096) == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"},
    }


def test_turn_record_says_low_for_an_unknown_newer_off_turn(monkeypatch):
    from types import SimpleNamespace

    from agent.turn_finalizer import turn_reasoning_effort

    monkeypatch.delenv(KILL, raising=False)
    agent = SimpleNamespace(model="claude-opus-5-7", api_mode="anthropic_messages",
                            reasoning_config={"enabled": False})
    assert turn_reasoning_effort(agent, [object()]) == "low"


# ── D-3: kill switch restores base for unknown ids ─────────────────────────────────────────

@pytest.mark.parametrize("value", ["0", "false", "off", "no"])
@pytest.mark.parametrize("model", ("claude-opus-5-7", "claude-sonnet-6"))
def test_kill_switch_restores_base(model, value, monkeypatch):
    monkeypatch.setenv(KILL, value)
    assert _accepts_thinking_disable(model) is True
    assert _accepts_forced_tool_choice(model) is True
    assert off_reasoning_wire_effort(model) is None
    assert _thinking_kwargs({"enabled": False}, model, 4096) == {"thinking": {"type": "disabled"}}


def test_kill_switch_fable_restores_base(monkeypatch):
    monkeypatch.setenv(KILL, "0")
    # fable is family-wide mandatory on base: off is an omission, forced tools are kept.
    assert _thinking_kwargs({"enabled": False}, "claude-fable-5-3", 4096) == {}
    assert _accepts_forced_tool_choice("claude-fable-5-3") is True


# ── D-2 freeze: every id the tables name today, older/unparseable ids, haiku, non-Claude ──

def _table_ids():
    ids = set(aa._LEGACY_MANUAL_THINKING_CLAUDE_SUBSTRINGS) | set(aa._NO_XHIGH_CLAUDE_SUBSTRINGS)
    ids |= set(aa._MANDATORY_THINKING_CLAUDE_SUBSTRINGS) | set(aa._ANTHROPIC_OUTPUT_LIMITS)
    from hermes_cli.models import OPENROUTER_MODELS, _PROVIDER_MODELS

    ids |= set(_PROVIDER_MODELS.get("anthropic", ()))
    ids |= {mid for mid, _ in OPENROUTER_MODELS if "claude" in mid}
    return sorted(ids)


FROZEN = _table_ids() + [
    # older or unparseable unknown Claude ids
    "claude-opus-4-9", "claude-opus-5-4", "claude-sonnet-5-5", "claude-fable-5", "claude-mythos-5",
    "claude-opus-4-20250514", "claude-3-7-sonnet-20250219", "claude-mythos", "claude-fable",
    "claude-opus", "claude-next", "claude",
    # haiku, including a made-up newer one
    "claude-haiku-5-5", "claude-haiku-6", "claude-haiku-9-9",
    # non-Claude
    "gpt-6-astra", "kimi-k3", "minimax-m3", "qwen3-max", "glm-5", "opus-5-7", "sonnet-6",
]


def _verdicts(model):
    return (
        _accepts_thinking_disable(model), _accepts_forced_tool_choice(model),
        off_reasoning_wire_effort(model), _thinking_kwargs({"enabled": False}, model, 4096),
    )


@pytest.mark.parametrize("model", FROZEN)
def test_known_older_haiku_and_non_claude_ids_unchanged(model, monkeypatch):
    monkeypatch.setenv(KILL, "0")
    base = _verdicts(model)
    monkeypatch.delenv(KILL, raising=False)
    assert _verdicts(model) == base
    assert aa._is_unknown_newer_claude(model) is False


def test_frozen_set_covers_the_tables():
    # The freeze must actually see the strict 5.6 ids and the legacy list.
    assert "claude-opus-5-6" in FROZEN and "claude-sonnet-5-6" in FROZEN
    assert "claude-fable-5-2" in FROZEN and "claude-mythos-5-2" in FROZEN
    assert len(FROZEN) > 40


def test_newest_known_per_family_is_read_from_the_tables():
    newest = {fam: max(vers) for fam, vers in aa._known_claude_family_versions().items()}
    assert newest["opus"] == (5, 6) and newest["sonnet"] == (5, 6)
    assert newest["fable"] == (5, 2) and newest["mythos"] == (5, 2)
    assert "haiku" not in newest
