"""lcm_grep ``match="any"``: any-term, bm25-ranked, bounded message search (t_f73a3e8d).

Why: a whole natural-language message as an lcm_grep query ANDs every term (5 of 120 bench questions got a hit)
and, on the Studio's 24.9 GB store, took 1.8 s p50 / >5 s p95. The cost was bm25's per-term document counts
over hundreds of terms plus snippet() on every matched row, not the MATCH (card t_f73a3e8d DESIGN.md). The new
mode keeps the rarest few terms (document frequency counted only up to a cap), ORs them, ranks by bm25 and
snippets only the returned rows. Every call without ``match="any"`` must behave exactly as before: the golden
file was written by this module's ``_golden_outputs()`` at the base commit (d56b216be2) and is compared byte for
byte.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from plugins.context_engine.lcm import search_query, tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

GOLDEN = Path(__file__).parent / "fixtures" / "lcm_grep_match_all_golden.json"

_ROWS = [
    ("s1", "user", "the gateway restart drained the queue before shutdown", 1_700_000_000.0),
    ("s1", "assistant", "restart finished; the queue spool had 3 items", 1_700_000_010.0),
    ("s2", "user", "plex library scan is slow on the media box", 1_700_000_100.0),
    ("s2", "assistant", "the plex scan reads every file; quokka zephyr notes attached", 1_700_000_110.0),
    ("s3", "user", "quokka sighting at the zoo, nothing about zephyr", 1_700_000_200.0),
    ("s3", "tool", '{"result": "quokka", "zephyr": 1}', 1_700_000_210.0),
    ("s4", "user", "kanban card blocked on the gateway restart window", 1_700_000_300.0),
    ("s4", "assistant", "alpha bravo charlie delta", 1_700_000_310.0),
    ("s5", "user", "emoji launch 🚀 tomorrow", 1_700_000_400.0),
]

_GOLDEN_ARGS = [
    {"query": "gateway restart", "session_scope": "all"},
    {"query": "gateway restart", "session_scope": "all", "sort": "relevance"},
    {"query": "gateway restart", "session_scope": "all", "sort": "hybrid", "limit": 3},
    {"query": "quokka zephyr", "session_scope": "all", "sort": "relevance"},
    {"query": "quokka zephyr plex", "session_scope": "all"},
    {"query": "restart", "session_scope": "current"},
    {"query": "plex", "session_scope": "session", "session_id": "s2"},
    {"query": "queue", "session_scope": "all", "role": "assistant"},
    {"query": "queue", "session_scope": "all", "time_from": 1_700_000_005},
    {"query": "launch 🚀", "session_scope": "all"},
    {"query": '"plex scan"', "session_scope": "all"},
    {"query": "nothingmatcheshere", "session_scope": "all"},
]


def _engine(tmp_path: Path, rows=_ROWS) -> LCMEngine:
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    for sid in dict.fromkeys(r[0] for r in rows):
        eng._store.append_batch(
            sid, [{"role": role, "content": text, "timestamp": ts} for s, role, text, ts in rows if s == sid])
    eng._session_id = "s1"
    return eng


def _golden_outputs(tmp_path: Path) -> list[str]:
    eng = _engine(tmp_path)
    try:
        return [tools._lcm_grep_full_text(dict(args), engine=eng) for args in _GOLDEN_ARGS]
    finally:
        eng.shutdown()


@pytest.fixture
def engine(tmp_path):
    eng = _engine(tmp_path)
    yield eng
    eng.shutdown()


def _grep(engine, **args) -> dict:
    return json.loads(tools._lcm_grep_full_text({"session_scope": "all", **args}, engine=engine))


def _contents(engine, payload) -> list[str]:
    conn = engine._store.connection
    return [conn.execute("SELECT content FROM messages WHERE store_id=?", (r["store_id"],)).fetchone()[0]
            for r in payload["results"] if r.get("type") == "message"]


# -- existing modes unchanged ----------------------------------------------------------------------------------

def test_existing_modes_byte_identical_to_base(tmp_path):
    assert _golden_outputs(tmp_path) == json.loads(GOLDEN.read_text(encoding="utf-8"))


@pytest.mark.parametrize("match", ["all", "ALL", "bogus", None, ""])
def test_match_all_and_unknown_values_are_todays_behaviour(tmp_path, match):
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    eng = _engine(tmp_path)
    try:
        got = [tools._lcm_grep_full_text({**args, "match": match}, engine=eng) for args in _GOLDEN_ARGS]
    finally:
        eng.shutdown()
    assert got == golden


# -- any-term matching -----------------------------------------------------------------------------------------

def test_and_mode_misses_a_partial_match(engine):
    """The premise: today's default ANDs every term, so a message holding only some of them is not found."""
    assert _grep(engine, query="alpha charlie nonexistentword")["results"] == []


def test_any_returns_message_with_only_some_terms(engine):
    payload = _grep(engine, query="alpha charlie nonexistentword", match="any")
    assert payload["match"] == "any"
    assert _contents(engine, payload) == ["alpha bravo charlie delta"]


def test_any_takes_a_whole_natural_language_message(engine):
    msg = "Hey, do you remember what we found when the Plex library scan was slow on the media box last week?"
    got = _contents(engine, _grep(engine, query=msg, match="any"))
    assert got and got[0] == "plex library scan is slow on the media box"


# -- ranking ---------------------------------------------------------------------------------------------------

def test_any_ranks_more_rare_terms_first(engine):
    got = _contents(engine, _grep(engine, query="quokka zephyr", match="any"))
    # Both rows below hold both terms; the s3 user row holds both too, the bare 'quokka'-only rows rank lower.
    assert set(got[:3]) == {
        "the plex scan reads every file; quokka zephyr notes attached",
        "quokka sighting at the zoo, nothing about zephyr",
        '{"result": "quokka", "zephyr": 1}',
    }


def test_any_more_rare_terms_beat_one(tmp_path):
    rows = [("a", "user", f"filler common words number {i}", 1_700_000_000.0 + i) for i in range(30)]
    rows += [("b", "user", "rareone only", 1_700_001_000.0),
             ("c", "user", "rareone raretwo together", 1_700_000_500.0)]
    eng = _engine(tmp_path, rows)
    try:
        got = _contents(eng, _grep(eng, query="rareone raretwo", match="any"))
    finally:
        eng.shutdown()
    assert got[:2] == ["rareone raretwo together", "rareone only"]


def test_any_defaults_to_relevance_but_honours_an_explicit_sort(tmp_path):
    rows = [("b", "user", "rareone only", 1_700_001_000.0),
            ("c", "user", "rareone raretwo together", 1_700_000_500.0)]
    eng = _engine(tmp_path, rows)
    try:
        assert _grep(eng, query="rareone raretwo", match="any")["sort"] == "relevance"
        newest_first = _contents(eng, _grep(eng, query="rareone raretwo", match="any", sort="recency"))
    finally:
        eng.shutdown()
    assert newest_first == ["rareone only", "rareone raretwo together"]


def test_any_keeps_scope_and_filters(engine):
    assert {r["session_id"] for r in _grep(engine, query="quokka zephyr", match="any",
                                           session_scope="session", session_id="s3")["results"]} == {"s3"}
    assert {r["role"] for r in _grep(engine, query="quokka zephyr", match="any", role="user")["results"]} == {"user"}
    cur = _grep(engine, query="queue restart", match="any", session_scope="current")
    assert cur["results"] and {r["session_id"] for r in cur["results"]} == {"s1"}


def test_any_snippet_marks_the_terms(engine):
    hit = _grep(engine, query="zoo sighting", match="any")["results"][0]
    assert ">>>" in hit["snippet"] and "<<<" in hit["snippet"]


def test_any_no_match_is_empty_not_error(engine):
    payload = _grep(engine, query="xyzzy plugh", match="any")
    assert "error" not in payload and payload["results"] == []


# -- the bound ---------------------------------------------------------------------------------------------------

def test_common_terms_are_dropped_from_the_match(tmp_path, monkeypatch):
    """A term found in at least the cap's worth of rows never reaches the ranked MATCH."""
    monkeypatch.setattr(search_query, "ANY_TERM_DF_CAP", 50)
    rows = [("a", "user", f"common padding row {i}", 1_700_000_000.0 + i) for i in range(200)]
    rows.append(("b", "user", "common rarething here", 1_700_001_000.0))
    eng = _engine(tmp_path, rows)
    seen: list[str] = []
    eng._store._conn.set_trace_callback(seen.append)
    try:
        got = _contents(eng, _grep(eng, query="common rarething", match="any"))
    finally:
        eng._store._conn.set_trace_callback(None)
        eng.shutdown()
    assert got == ["common rarething here"]
    ranked = [s for s in seen if "ORDER BY" in s and "messages_fts MATCH" in s]
    assert ranked and all("common" not in s for s in ranked), ranked


def test_all_common_terms_fall_back_to_recent_and_match(tmp_path, monkeypatch):
    monkeypatch.setattr(search_query, "ANY_TERM_DF_CAP", 10)
    rows = [("a", "user", f"alpha beta row {i}", 1_700_000_000.0 + i) for i in range(40)]
    rows += [("a", "user", f"alpha only {i}", 1_700_000_100.0 + i) for i in range(40)]
    eng = _engine(tmp_path, rows)
    try:
        got = _contents(eng, _grep(eng, query="alpha beta", match="any", limit=3))
    finally:
        eng.shutdown()
    assert got == ["alpha beta row 39", "alpha beta row 38", "alpha beta row 37"]


def test_probe_count_is_bounded(tmp_path, monkeypatch):
    """A very long message probes at most ANY_TERM_PROBE_MAX tokens' document counts."""
    monkeypatch.setattr(search_query, "ANY_TERM_PROBE_MAX", 8)
    eng = _engine(tmp_path)
    seen: list[str] = []
    eng._store._conn.set_trace_callback(seen.append)
    try:
        _grep(eng, query=" ".join(f"word{i:03d}" for i in range(300)), match="any")
    finally:
        eng._store._conn.set_trace_callback(None)
        eng.shutdown()
    assert len([s for s in seen if "count(*)" in s.lower() and "messages_fts MATCH" in s]) <= 8


def test_long_query_on_a_large_store_finishes_inside_the_deadline(tmp_path):
    """20k rows sharing common words plus a 300-word query: today's AND+bm25 shape pays a doclist walk per
    term; the any mode is bounded by the probe and the cap and answers well inside lcm_grep's deadline."""
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    try:
        words = [f"vocab{i}" for i in range(400)]
        for b in range(20):
            eng._store.append_batch(f"s{b}", [
                {"role": "user", "content": " ".join(words[(b * 1000 + i + k) % 400] for k in range(25)) + " shared",
                 "timestamp": 1_700_000_000.0 + b * 1000 + i} for i in range(1000)])
        eng._store.append_batch("needle", [{"role": "user", "content": "uniqueneedle shared", "timestamp": 1.0}])
        query = " ".join(words[:299] + ["uniqueneedle"])
        start = time.monotonic()
        payload = tools._lcm_grep_full_text_with_deadline(
            {"query": query, "session_scope": "all", "limit": 8, "match": "any"},
            engine=eng, deadline=time.monotonic() + 5.0)
        elapsed = time.monotonic() - start
    finally:
        eng.shutdown()
    assert "error" not in payload and not payload.get("timeout"), payload
    assert payload["results"][0]["session_id"] == "needle"
    assert elapsed < 5.0


def test_any_emoji_query_stays_on_the_index(engine):
    """An emoji sends today's search to the full-table LIKE scan (5 s timeouts on 2 of 50 Studio turns);
    the any mode drops the unindexable character and answers from the index."""
    seen: list[str] = []
    engine._store._conn.set_trace_callback(seen.append)
    try:
        got = _contents(engine, _grep(engine, query="launch 🚀 tomorrow", match="any"))
    finally:
        engine._store._conn.set_trace_callback(None)
    assert got == ["emoji launch 🚀 tomorrow"]
    assert not [s for s in seen if " LIKE " in s], seen
