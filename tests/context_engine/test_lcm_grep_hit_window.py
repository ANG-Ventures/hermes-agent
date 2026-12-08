"""Agent-facing lcm_grep any-term search with hit windows (t_35f51cdc, t_0bfb2615).

``lcm.grep_agent_window_chars`` (default 0) > 0: the advertised lcm_grep schema gains ``match`` and a usage
sentence, every call gets ``hit_window_chars`` of that size, and one result is capped at
``lcm.grep_agent_result_chars`` (default 12,000) by cutting whole hits from the end. Off, the schema object,
its description and every result are what main returns.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.tool_dispatch_helpers import mask_cards_for_tool
from plugins.context_engine.lcm import engine as engine_mod
from plugins.context_engine.lcm import tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.schemas import LCM_GREP, LCM_GREP_HISTORY_INSTRUCTION

CARD = "4539578763621486"  # Luhn-valid, not a well-known test number
KEY = "sk-" + "proj-" + "Zq7Xw2Lm9Pv4Rt8Ks1Hd6Jf3Nb5Cg0Ya"  # built at runtime: no key literal in the source
LONG = "filler words about nothing " * 200  # ~5,400 chars around the match
QUESTION = "which port did the marmoset relay move to"


def _engine(tmp_path: Path, **cfg) -> LCMEngine:
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), **cfg), hermes_home=str(tmp_path))
    eng._store.append_batch("old", [
        {"role": "user", "content": "first message, before the question"},
        {"role": "user", "content": "which port did the marmoset relay move to?"},
        {"role": "assistant", "content": "now on 18891 since tuesday; placeholder"},
        {"role": "user", "content": "thanks"},
    ])
    # The neighbour row holds a card number and an API key on disk (raw SQL: ingest redaction bypassed, as for
    # rows stored before it covered a shape).
    [(sid,)] = eng._store._conn.execute("SELECT store_id FROM messages WHERE content LIKE '%18891%'").fetchall()
    raw = f"now on 18891 since tuesday; card {CARD} on file, key {KEY}"
    eng._store._conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?", (raw, raw, sid))
    eng._store._conn.commit()
    eng._store.append_batch("long", [{"role": "assistant", "content": LONG + "the quokka zephyr verdict" + LONG}])
    for i in range(12):
        eng._store.append_batch(f"wide{i}", [{"role": "user", "content": f"marmoset relay note {i} " + LONG}])
    eng._session_id = "cur"
    return eng


@pytest.fixture
def engine(tmp_path):
    eng = _engine(tmp_path)
    yield eng
    eng.shutdown()


@pytest.fixture
def engine_on(tmp_path):
    eng = _engine(tmp_path, grep_agent_window_chars=6000)
    yield eng
    eng.shutdown()


def _grep(engine, **args) -> dict:
    return json.loads(tools._lcm_grep_full_text({"session_scope": "all", "match": "any", **args}, engine=engine))


def test_window_carries_the_neighbouring_answer(engine):
    hit = next(r for r in _grep(engine, query="which port marmoset relay", hit_window_chars=2000)["results"]
               if r["session_id"] == "old")
    assert "18891" in hit["window"] and "which port" in hit["window"] and "first message" in hit["window"]
    assert hit["window"].index("which port") < hit["window"].index("18891")  # session order


def test_window_is_bounded_and_centred_on_the_match(engine):
    hit = _grep(engine, query="quokka zephyr verdict", hit_window_chars=600)["results"][0]
    assert len(hit["window"]) <= 600
    assert "quokka zephyr verdict" in hit["window"]


def test_no_window_without_the_argument_or_outside_match_any(engine):
    assert all("window" not in r for r in _grep(engine, query="marmoset relay port")["results"])
    plain = json.loads(tools._lcm_grep_full_text(
        {"query": "marmoset", "session_scope": "all", "hit_window_chars": 2000}, engine=engine))
    assert plain["results"] and all("window" not in r for r in plain["results"])


def test_switch_off_schema_description_and_results_are_mains(engine):
    cfg = LCMConfig()
    assert cfg.grep_agent_window_chars == 0 and cfg.grep_agent_result_chars == 12_000
    grep = engine.get_tool_schemas()[0]["function"]
    assert grep is LCM_GREP and "match" not in grep["parameters"]["properties"]
    assert LCM_GREP_HISTORY_INSTRUCTION not in grep["description"]
    for args in ({"query": QUESTION, "session_scope": "all", "match": "any", "limit": 20},
                 {"query": "marmoset", "session_scope": "all"}):
        out = engine.handle_tool_call("lcm_grep", dict(args))
        # main's path: the handler, then the t_d3fd03ac secret mask; no window, no cap
        assert out == engine_mod._redact_lcm_tool_result(tools.lcm_grep(dict(args), engine=engine))
        decoded = json.loads(out)
        assert decoded["results"] and all("window" not in r for r in decoded["results"])
        assert "results_dropped_for_size" not in decoded


def test_switch_on_advertises_match_and_the_instruction(engine_on):
    grep = engine_on.get_tool_schemas()[0]["function"]
    assert grep["parameters"]["properties"]["match"]["enum"] == ["all", "any"]
    assert grep["description"].endswith(LCM_GREP_HISTORY_INSTRUCTION)
    assert "session_scope='all' and match='any'" in grep["description"]
    # the shared schema is not mutated
    assert "match" not in LCM_GREP["parameters"]["properties"]
    assert LCM_GREP_HISTORY_INSTRUCTION not in LCM_GREP["description"]


def test_switch_on_widens_hits_and_masks_the_neighbour_row(engine_on):
    out = engine_on.handle_tool_call("lcm_grep", {"query": QUESTION, "session_scope": "all", "match": "any"})
    model_bound = mask_cards_for_tool("lcm_grep", out)  # what the agent's tool-result message carries
    window = next(r["window"] for r in json.loads(model_bound)["results"] if r["session_id"] == "old")
    assert "18891" in window
    assert KEY not in model_bound and KEY[:12] not in model_bound
    assert CARD not in model_bound and CARD[-4:] in window



def test_switch_on_keeps_the_result_level_redaction(engine_on):
    """The key row is itself the hit: its snippet (not a window) is masked by the result-level redactor."""
    out = engine_on.handle_tool_call("lcm_grep", {"query": "18891 tuesday", "session_scope": "all", "match": "any"})
    hit = next(r for r in json.loads(out)["results"] if r["session_id"] == "old" and "18891" in r["snippet"])
    assert KEY[:12] not in hit["snippet"] and KEY not in out

def test_switch_on_caps_the_result_by_whole_hits(engine_on):
    args = {"query": "marmoset relay note", "session_scope": "all", "match": "any", "limit": 20}
    full = json.loads(engine_mod._redact_lcm_tool_result(tools.lcm_grep({**args, "hit_window_chars": 6000},
                                                                         engine=engine_on)))
    assert len(json.dumps(full)) > 12_000  # the uncapped result is over the cap
    out = engine_on.handle_tool_call("lcm_grep", dict(args))
    capped = json.loads(out)
    assert len(out) <= 12_000
    kept, dropped = len(capped["results"]), capped["results_dropped_for_size"]
    assert kept >= 1 and dropped >= 1 and kept + dropped == len(full["results"])
    assert capped["results"] == full["results"][:kept]  # whole hits, cut from the end


def test_switch_on_result_under_the_cap_is_untouched(tmp_path):
    eng = _engine(tmp_path, grep_agent_window_chars=600)
    try:
        out = eng.handle_tool_call("lcm_grep", {"query": "quokka zephyr verdict", "session_scope": "all",
                                                "match": "any", "limit": 1})
        assert len(out) <= 12_000 and "results_dropped_for_size" not in json.loads(out)
    finally:
        eng.shutdown()


def test_switch_reads_the_config_keys(monkeypatch):
    monkeypatch.setenv("LCM_GREP_AGENT_WINDOW_CHARS", "6000")
    monkeypatch.setenv("LCM_GREP_AGENT_RESULT_CHARS", "9000")
    cfg = LCMConfig.from_env()
    assert cfg.grep_agent_window_chars == 6000 and cfg.grep_agent_result_chars == 9000


def test_window_masks_the_whole_row_before_slicing(tmp_path):
    """Prism 3b95e777fdc4: a window edge between a credential's label and its value must not leak the value."""
    token = "abC123" * 5 + "defG"  # synthetic; built at runtime
    eng = _engine(tmp_path, grep_agent_window_chars=60)
    try:
        eng._store.append_batch("leg", [
            {"role": "assistant", "content": "placeholder header row"},
            {"role": "user", "content": "marmoset"},
        ])
        [(sid,)] = eng._store._conn.execute(
            "SELECT store_id FROM messages WHERE content = 'placeholder header row'").fetchall()
        raw = "Authorization: Bearer " + token  # raw SQL: a legacy row stored before ingest redaction covered it
        eng._store._conn.execute("UPDATE messages SET content = ?, search_content = ? WHERE store_id = ?",
                                 (raw, raw, sid))
        eng._store._conn.commit()
        out = eng.handle_tool_call("lcm_grep", {"query": "marmoset", "session_scope": "all", "match": "any"})
        hit = next(r for r in json.loads(out)["results"] if r["session_id"] == "leg")
        assert "marmoset" in hit["window"]
        assert token not in out and token[:12] not in out and token[-12:] not in out
    finally:
        eng.shutdown()


def test_cap_keeps_the_top_hit_when_it_alone_is_over_budget(tmp_path):
    """Prism 8dccb4de52ae: a successful search never comes back empty; the top hit's window shrinks to fit."""
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), grep_agent_window_chars=6000),
                    hermes_home=str(tmp_path))
    eng._session_id = "cur"
    try:
        eng._store.append_batch("cjk", [{"role": "user", "content": "marmoset " + "\u5b57 " * 2300}])
        [(sid,)] = eng._store._conn.execute(
            "SELECT store_id FROM messages WHERE session_id = 'cjk'").fetchall()
        out = eng.handle_tool_call("lcm_grep", {"query": "marmoset", "session_scope": "all", "match": "any",
                                                "limit": 1})
        assert len(out) <= 12_000  # measured on the serialized result, escaping included
        decoded = json.loads(out)
        assert len(decoded["results"]) == 1
        top = decoded["results"][0]
        assert top["store_id"] is not None
        assert "results_dropped_for_size" not in decoded
        assert top["session_id"] == "cjk" and top["store_id"] == sid
        assert "marmoset" in top["window"] and len(top["window"]) < 6000
    finally:
        eng.shutdown()


def test_cap_falls_back_to_snippet_and_id_then_drops():
    hit = {"type": "message", "store_id": 7, "session_id": "s", "snippet": "the marmoset", "window": "w" * 5000,
           "role": "user"}
    base = {"query": "marmoset", "results": [hit]}
    # window shrunk to fit
    out = json.loads(engine_mod._cap_lcm_grep_result(json.dumps(base), 1000))
    assert out["results"][0]["store_id"] == 7 and 0 < len(out["results"][0]["window"]) < 5000
    # no room for any window: snippet and id survive
    tight = len(json.dumps({**base, "results": [{k: v for k, v in hit.items() if k != "window"}]})) + 2
    out = json.loads(engine_mod._cap_lcm_grep_result(json.dumps(base), tight))
    assert out["results"][0]["store_id"] == 7 and out["results"][0]["snippet"] == "the marmoset"
    # no room even for that: the hit's identity survives (independent read case B2: never zero hits)
    out = json.loads(engine_mod._cap_lcm_grep_result(json.dumps(base), 60))
    assert out["results"] == [{"type": "message", "store_id": 7, "session_id": "s"}]


# --- independent read deleg_fe1e1031 (operator send-back at b8a17539): cases A, B, B2, bounded work, C ---------


def test_case_a_switch_off_drops_a_caller_hit_window(engine):
    """Case A: switch at default, the model passes hit_window_chars itself -> exactly what main returns."""
    args = {"query": "which port marmoset relay", "session_scope": "all", "match": "any", "limit": 13}
    out = engine.handle_tool_call("lcm_grep", {**args, "hit_window_chars": 12000, "hit_window_budget": 10**9})
    assert out == engine_mod._redact_lcm_tool_result(tools.lcm_grep(dict(args), engine=engine))
    assert all("window" not in r for r in json.loads(out)["results"])


def test_switch_on_ignores_caller_window_args(engine_on):
    """On, the window size and budget come from config only: a caller value is dropped."""
    args = {"query": "quokka zephyr verdict", "session_scope": "all", "match": "any", "limit": 1}
    out = json.loads(engine_on.handle_tool_call("lcm_grep", {**args, "hit_window_chars": 50}))
    assert len(out["results"][0]["window"]) > 50


def test_case_b_long_query_keeps_hits_and_cuts_the_echo(engine_on):
    """Case B: a 13,439-char plain-words query; the echoed query is cut, never the last hit."""
    words = ("marmoset relay port " + "lorem ipsum dolor sit amet consectetur " * 400)
    query = (words * 2)[:13_439]
    assert len(query) == 13_439
    out = engine_on.handle_tool_call("lcm_grep", {"query": query, "session_scope": "all", "match": "any"})
    decoded = json.loads(out)
    assert len(out) <= 12_000
    assert decoded["results"] and decoded["results"][0]["store_id"] is not None
    assert decoded["query_truncated"] is True and query.startswith(decoded["query"])


def test_case_b2_tiny_cap_keeps_the_top_hit_id(tmp_path):
    """Case B2: grep_agent_result_chars=300 -> the top hit's id survives, never an empty result."""
    eng = _engine(tmp_path, grep_agent_window_chars=6000, grep_agent_result_chars=300)
    try:
        uncapped = json.loads(engine_mod._redact_lcm_tool_result(tools.lcm_grep(
            {"query": QUESTION, "session_scope": "all", "match": "any"}, engine=eng)))
        out = eng.handle_tool_call("lcm_grep", {"query": QUESTION, "session_scope": "all", "match": "any"})
        decoded = json.loads(out)
        assert len(out) <= 300
        assert len(decoded["results"]) == 1
        assert decoded["results"][0]["store_id"] == uncapped["results"][0]["store_id"]
        assert decoded["results_dropped_for_size"] == len(uncapped["results"]) - 1
    finally:
        eng.shutdown()


def test_bounded_work_limit_200_on_big_rows_within_the_deadline(tmp_path, monkeypatch):
    """limit 200 over ~205 KB rows: windows are built only while the cap can still hold them, in rank order,
    and the call finishes inside lcm_grep's deadline (lcm.embedding_query_timeout_s)."""
    import time as _time

    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), grep_agent_window_chars=6000),
                    hermes_home=str(tmp_path))
    eng._session_id = "cur"
    big = "tool output line about nothing in particular\n" * 4600  # ~205 KB
    try:
        for i in range(200):
            eng._store.append_batch(f"s{i}", [
                {"role": "tool", "content": big},
                {"role": "user", "content": f"marmoset relay {i}"},
                {"role": "tool", "content": big},
            ])
        built = []
        real = tools._message_hit_window
        monkeypatch.setattr(tools, "_message_hit_window",
                            lambda *a, **k: built.append(1) or real(*a, **k))
        started = _time.monotonic()
        out = eng.handle_tool_call("lcm_grep", {"query": "marmoset relay", "session_scope": "all",
                                                "match": "any", "limit": 200})
        elapsed = _time.monotonic() - started
        decoded = json.loads(out)
        assert decoded["results"] and len(out) <= 12_000
        assert len(built) <= 3  # 12,000-char budget / 6,000-char windows, not 200
        assert elapsed < eng._config.embedding_query_timeout_s
    finally:
        eng.shutdown()


def test_window_reads_stop_at_the_deadline(engine_on, monkeypatch):
    """Past the deadline no further window is read; the hits come back without one."""
    engine_on._config.embedding_query_timeout_s = 0.0
    out = json.loads(engine_on.handle_tool_call("lcm_grep", {"query": QUESTION, "session_scope": "all",
                                                             "match": "any"}))
    assert out["results"] and all("window" not in r for r in out["results"])
    assert out["hit_window_stop"] == "deadline"


def test_case_c_neighbours_obey_the_call_filters(tmp_path):
    """Case C: a window never carries a row the call's role / time / source / conversation filters exclude."""
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), grep_agent_window_chars=6000),
                    hermes_home=str(tmp_path))
    eng._session_id = "cur"
    try:
        eng._store.append_batch("c", [
            {"role": "user", "content": "early user note", "timestamp": 100.0},
            {"role": "user", "content": "where is the marmoset relay", "timestamp": 200.0},
            {"role": "assistant", "content": "assistant reply ocelot", "timestamp": 300.0},
            {"role": "user", "content": "later user note", "timestamp": 400.0},
        ], source="discord", conversation_id="conv-a")
        eng._store.append_batch("c", [{"role": "user", "content": "other lane wombat", "timestamp": 250.0}],
                                source="telegram", conversation_id="conv-b")

        def window(**filters):
            out = json.loads(eng.handle_tool_call("lcm_grep", {"query": "marmoset relay", "session_scope": "all",
                                                                "match": "any", **filters}))
            return next(r["window"] for r in out["results"] if "marmoset" in r["snippet"])

        assert "ocelot" in window() and "wombat" in window()  # unfiltered: the neighbours are there
        w = window(role="user")
        assert "ocelot" not in w and "later user note" in w
        w = window(time_to=200.0)
        assert "ocelot" not in w and "later user note" not in w and "early user note" in w
        w = window(time_from=200.0)
        assert "early user note" not in w and "ocelot" in w
        assert "wombat" not in window(source="discord")
        assert "wombat" not in window(conversation_id="conv-a")
    finally:
        eng.shutdown()
