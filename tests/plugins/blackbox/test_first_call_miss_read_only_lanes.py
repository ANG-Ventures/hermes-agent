"""first_call_cache_miss is lane-aware: read-only lanes classify by read share.

xai-oauth (and any OpenAI-shaped usage carrying only
prompt_tokens_details.cached_tokens) never reports a cache write, so the
Anthropic write rule (cache_write*5 >= 4*total) is structurally 0 there.
"""
import sqlite3
from types import SimpleNamespace

import pytest

from plugins import blackbox
from plugins.blackbox import store
from plugins.blackbox.record import TurnRecord
from scripts.backfill_blackbox_cache_monitoring import recheck_cache_blind_turns


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {"enabled": True})
    with store._connect():
        pass
    return store._db_path()


def _record(turn, provider, usage, api_mode):
    blackbox.record_api_call(turn_id=turn, seq=0, ts=1, provider=provider, model="m",
                             usage=usage, api_mode=api_mode, sub_key=None,
                             attribution="wire", http_status=200,
                             relay_synthetic=False, route_id=None)
    store.insert_turn(TurnRecord(turn_id=turn, chat_id=turn, ts_start=1, ts_end=2))


def _openai_usage(prompt, cached):
    """Parsed through the real OpenAI SDK model, as the chat transport does."""
    from openai.types import CompletionUsage
    return CompletionUsage.model_validate({
        "prompt_tokens": prompt, "completion_tokens": 50, "total_tokens": prompt + 50,
        "prompt_tokens_details": {"cached_tokens": cached}})


def _miss(db, turn):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT first_call_cache_miss FROM turns WHERE turn_id=?",
                            (turn,)).fetchone()[0]


def test_xai_cold_first_call_flags_miss(db):
    # Live case (t_f77c412e): xai-oauth call 0 read 1,152 of 356k; flag read 0.
    _record("xai_cold", "xai-oauth", _openai_usage(356_000, 1_152), "chat_completions")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT lane_family, cache_write FROM turn_api_calls "
                            "WHERE turn_id='xai_cold'").fetchone() == ("xai", 0)
    assert _miss(db, "xai_cold") == 1


def test_xai_warm_first_call_is_not_a_miss(db):
    _record("xai_warm", "xai-oauth", _openai_usage(356_000, 355_000), "chat_completions")
    assert _miss(db, "xai_warm") == 0


def test_codex_cached_tokens_only_lane_is_read_share_classified(db):
    _record("codex_cold", "openai-codex", _openai_usage(100_000, 0), "chat_completions")
    _record("codex_warm", "openai-codex", _openai_usage(100_000, 90_000), "chat_completions")
    assert (_miss(db, "codex_cold"), _miss(db, "codex_warm")) == (1, 0)


def _anthropic(inp, read, write):
    return SimpleNamespace(input_tokens=inp, output_tokens=5,
                           cache_read_input_tokens=read,
                           cache_creation_input_tokens=write)


@pytest.mark.parametrize("usage,expected", [
    (_anthropic(100, 0, 50_000), 1),     # cold write: miss (unchanged)
    (_anthropic(100, 90_000, 500), 0),   # warm read: not a miss (unchanged)
    (_anthropic(100, 0, 0), 0),          # no read, no write: write rule says 0
])
def test_anthropic_lanes_keep_the_write_rule(db, usage, expected):
    for provider in ("claude-apr", "claude-bpr", "claude-cpr"):
        turn = f"{provider}-{expected}-{usage.cache_read_input_tokens}"
        _record(turn, provider, usage, "anthropic_messages")
        assert _miss(db, turn) == expected, provider


def test_unknown_cache_bucket_is_not_classified_as_a_miss(db):
    """k117: an unmeasured cache_read is not a measured 0 read -> no verdict."""
    from agent.usage_pricing import CanonicalUsage

    usage = CanonicalUsage(input_tokens=100_000, output_tokens=5,
                           cache_read_tokens=0, cache_read_tokens_unknown=True)
    _record("unk", "openai-codex", usage, "chat_completions")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT input_tokens, cache_read FROM turn_api_calls "
                            "WHERE turn_id='unk'").fetchone() == (100_000, None)
    assert _miss(db, "unk") is None


def test_aggregate_only_unknown_keeps_measured_buckets(db):
    """usage_unknown alone (total missing) must not NULL buckets the provider reported."""
    from agent.usage_pricing import normalize_usage

    usage = normalize_usage({"prompt_tokens": 140, "total_tokens": None,
                             "prompt_tokens_details": {"cached_tokens": 40}},
                            api_mode="chat_completions")
    assert usage.usage_unknown and not usage.cache_read_tokens_unknown
    _record("agg", "openai-codex", usage, "chat_completions")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT input_tokens, cache_read FROM turn_api_calls "
                            "WHERE turn_id='agg'").fetchone() == (100, 40)


def _duet_usage():
    """The Duet shim's shape: a prompt count and no cache field at all."""
    from openai.types import CompletionUsage
    return CompletionUsage.model_validate(
        {"prompt_tokens": 330_000, "completion_tokens": 50, "total_tokens": 330_050})


def test_lane_that_reports_no_cache_fields_is_unknown_not_a_miss(db):
    _record("duet", "claude-duet", _duet_usage(), "chat_completions")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT input_tokens, cache_read, cache_write FROM turn_api_calls "
                            "WHERE turn_id='duet'").fetchone() == (330_000, 0, 0)
    assert _miss(db, "duet") is None
    # The same shape on a lane that does report reads is how a cold call looks there.
    _record("cpa_cold", "cpa", _duet_usage(), "chat_completions")
    assert _miss(db, "cpa_cold") == 1
    # Once the lane sends counts, they are judged.
    _record("duet_cold", "claude-duet", _openai_usage(330_000, 1_000), "chat_completions")
    _record("duet_warm", "claude-duet", _openai_usage(330_000, 320_000), "chat_completions")
    assert (_miss(db, "duet_cold"), _miss(db, "duet_warm")) == (1, 0)


def test_recheck_clears_old_duet_misses_and_keeps_real_ones(db):
    _record("old", "claude-duet", _duet_usage(), "chat_completions")
    # A real cold write, then a fallback to Duet inside the same turn.
    _record("mixed", "claude-apr", _anthropic(100, 0, 50_000), "anthropic_messages")
    blackbox.record_api_call(turn_id="mixed", seq=1, ts=2, provider="claude-duet", model="m",
                             usage=_duet_usage(), api_mode="chat_completions", sub_key=None,
                             attribution="wire", http_status=200, relay_synthetic=False, route_id=None)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE turns SET first_call_cache_miss=1 WHERE turn_id='old'")
    assert recheck_cache_blind_turns() == 2
    assert (_miss(db, "old"), _miss(db, "mixed")) == (None, 1)
    assert recheck_cache_blind_turns() == 1
