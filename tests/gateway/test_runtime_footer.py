"""Unit tests for gateway.runtime_footer — the opt-in runtime-metadata footer
appended to final gateway replies."""

from __future__ import annotations

import asyncio
import os

from types import SimpleNamespace

import pytest

from gateway.runtime_footer import (
    _home_relative_cwd,
    _humanize_tok,
    _model_short,
    _split_provider_model,
    build_footer_line,
    format_runtime_footer,
    resolve_footer_config,
)


# ---------------------------------------------------------------------------
# _model_short
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "model,expected",
    [
        ("openai/gpt-5.4", "gpt-5.4"),
        ("gpt-5.4", "gpt-5.4"),
        ("", ""),
        (None, ""),
    ],
)
def test_model_short_drops_vendor_prefix(model, expected):
    assert _model_short(model) == expected


# ---------------------------------------------------------------------------
# format_runtime_footer
# ---------------------------------------------------------------------------

def test_format_footer_all_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path / "projects" / "hermes"))
    (tmp_path / "projects" / "hermes").mkdir(parents=True)
    out = format_runtime_footer(
        model="openrouter/openai/gpt-5.4",
        context_tokens=68000,
        context_length=100000,
        cwd=None,  # falls back to TERMINAL_CWD env var
        fields=("model", "context_pct", "cwd"),
    )
    assert out == "gpt-5.4 · 68% · ~/projects/hermes"


def test_format_footer_skips_missing_context_length():
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=500,
        context_length=None,
        cwd="/tmp/wd",
        fields=("model", "context_pct", "cwd"),
    )
    # context_pct dropped silently; no "?%" artifact
    assert "%" not in out
    assert "gpt-5.4" in out
    assert "/tmp/wd" in out


# ---------------------------------------------------------------------------
# provider_model + context_full (new fields)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "provider,model,expected",
    [
        ("claude-bridge-f3", "claude-opus-4-8", ("claude-bridge-f3", "claude-opus-4-8")),
        # provider unset, model carries the prefix -> split it
        ("", "claude-bridge-f3/claude-opus-4-8", ("claude-bridge-f3", "claude-opus-4-8")),
        (None, "openai/gpt-5.4", ("openai", "gpt-5.4")),
        # bare model, no provider anywhere
        ("", "gpt-5.4", ("", "gpt-5.4")),
        (None, None, ("", "")),
        # provider given AND the model merely repeats it as a prefix -> de-dupe
        # (no ugly triple claude-app/claude-app/claude-opus-4-8)
        ("claude-app", "claude-app/claude-opus-4-8", ("claude-app", "claude-opus-4-8")),
        ("Claude-App", "claude-app/claude-opus-4-8", ("Claude-App", "claude-opus-4-8")),
        # AGGREGATOR vendor namespace: the slash is part of the MODEL id, and the
        # served provider (who actually billed the turn) must NOT be swallowed.
        # Regression: footer showed "moonshotai/kimi-k3" for an OpenRouter turn.
        ("openrouter", "moonshotai/kimi-k3", ("openrouter", "moonshotai/kimi-k3")),
        ("nous", "nousresearch/hermes-4-70b", ("nous", "nousresearch/hermes-4-70b")),
        # provider repeated AND aggregator namespace -> de-dupe once, keep vendor
        ("openrouter", "openrouter/moonshotai/kimi-k3", ("openrouter", "moonshotai/kimi-k3")),
    ],
)
def test_split_provider_model(provider, model, expected):
    assert _split_provider_model(provider, model) == expected


def test_footer_and_compaction_banner_share_one_provider_model_normalizer():
    """Contract: the footer must not carry its own copy of the split logic.

    Two copies (gateway/runtime_footer + agent/provider_model_util) drifted
    once and produced different provider/model strings for the same turn.
    """
    from agent.provider_model_util import split_provider_model

    for prov, mdl in [
        ("openrouter", "moonshotai/kimi-k3"),
        ("claude-app", "claude-app/claude-opus-4-8"),
        ("", "openai/gpt-5.4"),
        ("claude-bpr", "claude-fable-5-1"),
    ]:
        assert _split_provider_model(prov, mdl) == split_provider_model(prov, mdl)


def test_format_footer_provider_model_aggregator_keeps_served_provider():
    line = format_runtime_footer(
        model="moonshotai/kimi-k3",
        provider="openrouter",
        context_tokens=127_500,
        context_length=1_048_576,
        fields=("provider_model", "context_full"),
    )
    # Exact live shape from the Discord report (2026-09-25), with the fix:
    # "moonshotai/kimi-k3 · 127.5k/1.0M (12%)" -> served provider in front.
    assert line == "openrouter/moonshotai/kimi-k3 · 127.5k/1.0M (12%)"


@pytest.mark.parametrize(
    "n,expected",
    [
        (50_000, "50k"),
        (1_500, "1.5k"),
        (1_000_000, "1M"),
        (1_048_576, "1.0M"),
        (500, "500"),
        (0, "0"),
        (None, "0"),
    ],
)
def test_humanize_tok(n, expected):
    assert _humanize_tok(n) == expected


def test_format_footer_provider_model_explicit():
    out = format_runtime_footer(
        model="claude-opus-4-8",
        provider="claude-bridge-f3",
        context_tokens=0, context_length=None,
        cwd="",
        fields=("provider_model",),
    )
    assert out == "claude-bridge-f3/claude-opus-4-8"


def test_format_footer_provider_model_split_from_prefixed_model():
    # provider unset; model carries the prefix
    out = format_runtime_footer(
        model="claude-bridge-f3/claude-opus-4-8",
        provider=None,
        context_tokens=0, context_length=None,
        cwd="",
        fields=("provider_model",),
    )
    assert out == "claude-bridge-f3/claude-opus-4-8"


def test_format_footer_provider_model_bare_model_only():
    # no provider anywhere -> just the model, no leading slash
    out = format_runtime_footer(
        model="gpt-5.4",
        provider="",
        context_tokens=0, context_length=None,
        cwd="",
        fields=("provider_model",),
    )
    assert out == "gpt-5.4"


def test_format_footer_context_full():
    # both used and window humanized (50.2k/1M)
    out = format_runtime_footer(
        model="m",
        context_tokens=50_247,
        context_length=1_000_000,
        cwd="",
        fields=("context_full",),
    )
    assert out == "50.2k/1M (5%)"


def test_format_footer_context_full_no_window_shows_used_only():
    out = format_runtime_footer(
        model="m",
        context_tokens=50_247,
        context_length=None,
        cwd="",
        fields=("context_full",),
    )
    assert out == "50.2k"


def test_format_footer_context_full_no_data_dropped():
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        fields=("context_full",),
    )
    assert out == ""


def test_format_footer_aces_target_layout(monkeypatch, tmp_path):
    # The exact footer Ace asked for — both counts humanized:
    #   claude-bridge-f3/claude-opus-4-8 · 50.2k/1M (5%) · ~
    monkeypatch.setenv("HOME", str(tmp_path))
    out = format_runtime_footer(
        model="claude-opus-4-8",
        provider="claude-bridge-f3",
        context_tokens=50_247,
        context_length=1_000_000,
        cwd=str(tmp_path),
        fields=("provider_model", "context_full", "cwd"),
    )
    assert out == "claude-bridge-f3/claude-opus-4-8 · 50.2k/1M (5%) · ~"


# ---------------------------------------------------------------------------
# reasoning field
# ---------------------------------------------------------------------------

def test_format_footer_reasoning_renders_with_prefix():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        reasoning="xhigh",
        fields=("reasoning",),
    )
    assert out == "r:xhigh"


def test_format_footer_reasoning_skipped_when_empty():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        reasoning="",
        fields=("reasoning",),
    )
    assert out == ""


def test_build_footer_reasoning_resolved_from_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    # agent.reasoning_effort is the canonical source /reasoning writes to
    out = build_footer_line(
        user_config={
            "display": {"runtime_footer": {"enabled": True, "fields": ["reasoning"]}},
            "agent": {"reasoning_effort": "high"},
        },
        platform_key="discord",
        model="claude-opus-4-8",
        provider="claude-bridge-f3",
        context_tokens=0, context_length=None,
        cwd="",
    )
    assert out == "r:high"


def test_build_footer_reasoning_absent_config_drops_field(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = build_footer_line(
        user_config={"display": {"runtime_footer": {"enabled": True, "fields": ["reasoning"]}}},
        platform_key="discord",
        model="m",
        context_tokens=0, context_length=None,
        cwd="",
    )
    # no agent.reasoning_effort -> field silently dropped -> empty footer
    assert out == ""


def test_format_footer_full_layout_with_reasoning(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = format_runtime_footer(
        model="claude-opus-4-8",
        provider="claude-bridge-f3",
        context_tokens=50_247,
        context_length=1_000_000,
        cwd=str(tmp_path),
        reasoning="xhigh",
        fields=("provider_model", "context_full", "reasoning", "cwd"),
    )
    assert out == "claude-bridge-f3/claude-opus-4-8 · 50.2k/1M (5%) · r:xhigh · ~"


# ---------------------------------------------------------------------------
# messages field (count / limit)
# ---------------------------------------------------------------------------

def test_format_footer_messages_count_and_limit():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        message_count=326, message_limit=600,
        fields=("messages",),
    )
    assert out == "326/600msgs"


def test_format_footer_messages_count_only_when_no_limit():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        message_count=326, message_limit=None,
        fields=("messages",),
    )
    assert out == "326msgs"


def test_format_footer_messages_hidden_when_count_missing():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        message_count=None, message_limit=600,
        fields=("messages",),
    )
    # no count -> field silently dropped (no "/600msgs" artifact)
    assert out == ""


def test_format_footer_messages_zero_count_is_valid():
    # 0 is a real count (fresh session), not falsy-skipped
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        message_count=0, message_limit=600,
        fields=("messages",),
    )
    assert out == "0/600msgs"


def test_format_footer_messages_over_limit_shows_overage():
    out = format_runtime_footer(
        model="m", context_tokens=0, context_length=None, cwd="",
        message_count=612, message_limit=600,
        fields=("messages",),
    )
    assert out == "612/600msgs"


def test_format_footer_messages_position_in_full_layout(monkeypatch, tmp_path):
    # Ace's target: provider/model · reasoning · context · msgs · cwd
    monkeypatch.setenv("HOME", str(tmp_path))
    out = format_runtime_footer(
        model="claude-opus-4-8",
        provider="claude-app",
        context_tokens=45_400,
        context_length=1_000_000,
        cwd=str(tmp_path),
        reasoning="xhigh",
        message_count=326,
        message_limit=600,
        fields=("provider_model", "reasoning", "context_full", "messages", "cwd"),
    )
    assert out == "claude-app/claude-opus-4-8 · r:xhigh · 45.4k/1M (5%) · 326/600msgs · ~"


def test_format_footer_messages_omitted_field_no_regression():
    # back-compat: callers that don't list "messages" are unaffected even
    # though the kwargs default to None.
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=50, context_length=100,
        cwd="/opt/project",
        fields=("model", "context_pct"),
    )
    assert out == "gpt-5.4 · 50%"


def test_build_footer_threads_message_count_and_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = build_footer_line(
        user_config={
            "display": {"runtime_footer": {"enabled": True, "fields": ["messages"]}},
        },
        platform_key="discord",
        model="claude-opus-4-8",
        provider="claude-app",
        context_tokens=0, context_length=None,
        cwd="",
        message_count=326,
        message_limit=600,
    )
    assert out == "326/600msgs"


# ---------------------------------------------------------------------------
# resolve_footer_config
# ---------------------------------------------------------------------------

def test_resolve_defaults_off_empty_config():
    cfg = resolve_footer_config({}, "telegram")
    assert cfg == {
        "enabled": False,
        "fields": ["provider_model", "context_full", "reasoning", "cwd"],
    }


def test_resolve_global_enable():
    user = {"display": {"runtime_footer": {"enabled": True}}}
    cfg = resolve_footer_config(user, "telegram")
    assert cfg["enabled"] is True
    assert cfg["fields"] == ["provider_model", "context_full", "reasoning", "cwd"]


def test_resolve_platform_can_add_fields_only():
    user = {
        "display": {
            "runtime_footer": {"enabled": True},
            "platforms": {
                "discord": {"runtime_footer": {"fields": ["context_pct"]}},
            },
        },
    }
    tg = resolve_footer_config(user, "telegram")
    assert tg["enabled"] is True
    assert tg["fields"] == ["provider_model", "context_full", "reasoning", "cwd"]
    dc = resolve_footer_config(user, "discord")
    assert dc["enabled"] is True
    assert dc["fields"] == ["context_pct"]


# ---------------------------------------------------------------------------
# build_footer_line — top-level entry point used by gateway/run.py
# ---------------------------------------------------------------------------


def test_build_footer_per_platform_off_suppresses():
    user = {
        "display": {
            "runtime_footer": {"enabled": True},
            "platforms": {"slack": {"runtime_footer": {"enabled": False}}},
        },
    }
    out = build_footer_line(
        user_config=user,
        platform_key="slack",
        model="openai/gpt-5.4",
        context_tokens=10, context_length=100,
        cwd="/tmp",
    )
    assert out == ""


# ---------------------------------------------------------------------------
# latency — opt-in wall-clock turn duration
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# gateway wiring — _resolve_footer_message_stats (raw count + hard-limit)
# ---------------------------------------------------------------------------

class _FakeSessionDB:
    """Minimal stand-in for the storage handle's awaitable sessions view."""

    def __init__(self, counts):
        # counts: {session_id: message_count, None (no row), or an Exception to raise}
        self._counts = counts
        self.aio = self.sessions = self

    async def get(self, session_id):
        val = self._counts.get(session_id)
        if isinstance(val, Exception):
            raise val
        return None if val is None else SimpleNamespace(message_count=val)


def test_resolve_footer_stats_count_and_default_limit():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 326})
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", {}))
    assert count == 326
    assert limit == 400  # code default when config doesn't override


def test_resolve_footer_stats_limit_from_config():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 326})
    cfg = {"compression": {"hygiene_hard_message_limit": 600}}
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", cfg))
    assert (count, limit) == (326, 600)


def test_resolve_footer_stats_limit_none_when_compression_disabled():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 50})
    cfg = {"compression": {"enabled": False, "hygiene_hard_message_limit": 600}}
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", cfg))
    assert count == 50
    assert limit is None  # count-only "50msgs"


def test_resolve_footer_stats_count_none_when_no_db():
    from gateway.run import _resolve_footer_message_stats

    count, limit = asyncio.run(_resolve_footer_message_stats(None, "s1", {}))
    assert count is None
    assert limit == 400


def test_resolve_footer_stats_count_none_when_no_session_id():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 326})
    count, limit = asyncio.run(_resolve_footer_message_stats(db, None, {}))
    assert count is None


def test_resolve_footer_stats_failsafe_on_db_error():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": RuntimeError("db boom")})
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", {"compression": {"hygiene_hard_message_limit": 600}}))
    # DB error -> count hidden, but limit still resolves; footer still renders
    assert count is None
    assert limit == 600


def test_resolve_footer_stats_missing_row():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": None})
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", {}))
    assert count is None
    assert limit == 400


def test_resolve_footer_stats_bad_limit_value_falls_back_to_default():
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 10})
    cfg = {"compression": {"hygiene_hard_message_limit": "garbage"}}
    count, limit = asyncio.run(_resolve_footer_message_stats(db, "s1", cfg))
    assert count == 10
    assert limit == 400  # unparseable -> default, not a crash


def test_resolve_footer_stats_end_to_end_render():
    # The helper output threaded into build_footer_line produces "326/600msgs".
    from gateway.run import _resolve_footer_message_stats

    db = _FakeSessionDB({"s1": 326})
    count, limit = asyncio.run(_resolve_footer_message_stats(
        db, "s1", {"compression": {"hygiene_hard_message_limit": 600}}
    ))
    out = build_footer_line(
        user_config={"display": {"runtime_footer": {"enabled": True, "fields": ["messages"]}}},
        platform_key="discord",
        model="claude-opus-4-8",
        provider="claude-app",
        context_tokens=0, context_length=None,
        cwd="",
        message_count=count,
        message_limit=limit,
    )
    assert out == "326/600msgs"


class TestLatencyField:
    """2026-07-14: `latency` field — wall-clock turn duration (`22s`, `1m05s`)."""

    def test_format_latency_shapes(self):
        from gateway.runtime_footer import _format_latency

        assert _format_latency(0.4) == "<1s"
        assert _format_latency(22.4) == "22s"
        assert _format_latency(65) == "1m05s"
        assert _format_latency(3600) == "60m00s"

    def test_latency_in_footer_line(self):
        from gateway.runtime_footer import format_runtime_footer

        line = format_runtime_footer(
            model="claude-fable-5",
            provider="claude-apr",
            context_tokens=65_900,
            context_length=1_000_000,
            reasoning="medium",
            turn_seconds=22,
            cwd="~",
            fields=("provider_model", "context_full", "reasoning", "latency", "cwd"),
        )
        assert "· 22s ·" in line
        assert line.index("22s") > line.index("r:medium")  # ordered after reasoning

    def test_latency_skipped_when_none(self):
        from gateway.runtime_footer import format_runtime_footer

        line = format_runtime_footer(
            model="m", provider="p", context_tokens=10, context_length=100,
            turn_seconds=None, fields=("provider_model", "latency"),
        )
        assert line.count("·") == 0  # only provider_model rendered

    def test_build_footer_line_threads_turn_seconds(self):
        from gateway.runtime_footer import build_footer_line

        cfg = {"display": {"runtime_footer": {"enabled": True, "fields": ["latency"]}}}
        line = build_footer_line(
            user_config=cfg, platform_key=None, model="m",
            context_tokens=0, context_length=None, turn_seconds=5,
        )
        assert "5s" in line


def test_build_footer_line_threads_turn_seconds(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = build_footer_line(
        user_config={
            "display": {
                "runtime_footer": {
                    "enabled": True,
                    "fields": ["model", "latency"],
                }
            }
        },
        platform_key="discord",
        model="gpt-5.4",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=22.0,
    )
    assert out == "gpt-5.4 · 22s"


# ---------------------------------------------------------------------------
# Byte-stability: `latency` is opt-in, so the DEFAULT footer is unchanged.
#
# Upstream doctrine: a system prompt / rendered surface must be byte-stable for
# the life of a conversation.  Adding a field to _DEFAULT_FIELDS would silently
# change the footer text of every user who already enabled it.  The test below
# checks default-config output is unaffected by turn timing.
# ---------------------------------------------------------------------------

_LEGACY_DEFAULT_FIELDS = ["model", "context_pct", "cwd"]


def test_format_footer_served_model_is_opt_in_and_skips_same_model():
    """#54864: `served_model` renders `alias → served` only when listed AND the served model
    differs from the requested one; the default field set never shows it."""
    # Default fields: served model is invisible.
    assert "→" not in format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20")
    line = format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20", fields=["served_model"])
    assert line == "hermes-router → gpt-4o-2024-11-20"
    # Hermes fallback route: requested primary → active model.
    line = format_runtime_footer(
        model="qwen/qwen3.8-max", context_tokens=0, context_length=None, cwd="/x",
        requested_model="gpt-5.6-sol", served_model="qwen/qwen3.8-max", fields=["served_model"])
    assert line == "gpt-5.6-sol → qwen/qwen3.8-max"
    # Served == requested (no header, no fallback): field skipped, nothing empty rendered.
    assert format_runtime_footer(
        model="gpt-5.4", context_tokens=0, context_length=None, cwd="/x",
        served_model=None, fields=["served_model"]) == ""


@pytest.mark.parametrize("fields,line", [
    (["provider_model", "cwd"], "claude-duet/fable-t → claude-opus-5-6 · /x"),
    (["cwd", "model"], "/x · fable-t → claude-opus-5-6"),
    (["cwd"], "fable-t → claude-opus-5-6 · /x"),
    (["provider_model", "served_model"], "claude-duet/fable-t · fable-t → claude-opus-5-6"),   # listed: said once
])
def test_a_duet_turn_another_model_answered_says_so_whatever_the_fields(fields, line):
    def render(**kw):
        return format_runtime_footer(**{"model": "fable-t", "provider": "claude-duet", "context_tokens": 0,
                                        "context_length": None, "cwd": "/x", "fields": fields, **kw})
    assert render(served_model="claude-opus-5-6") == line
    unchanged = render()
    assert "→" not in unchanged
    assert render(served_model="fable-t") == unchanged
    # Hermes' own fallback onto Duet: the footer already names the model that answered.
    if "served_model" not in fields:
        assert render(requested_model="gpt-6", served_model="fable-t") == unchanged
        assert "→" not in render(provider="openrouter", served_model="claude-opus-5-6")
