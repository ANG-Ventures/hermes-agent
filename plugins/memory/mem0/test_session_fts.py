"""Unit tests for the session-history full-text leg (t_1d8d5081).

The session store is a REAL LCM MessageStore in tmp_path (same schema, FTS5 table and
triggers as production); no production database is touched. Run from the repo root:
  python -m pytest plugins/memory/mem0/test_session_fts.py -q -o addopts=""
"""
import json

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, session_fts

EXACT = Mem0MemoryProvider._EXACT_TOKEN_RE
FULL_SHA = "f40fcfbfaf8e5e049645944f750cf73706303375"


@pytest.fixture
def lcm_db(tmp_path):
    from plugins.context_engine.lcm.store import MessageStore
    path = tmp_path / "lcm.db"
    store = MessageStore(str(path))
    add = lambda sid, role, text: store.append(sid, {"role": role, "content": text})
    add("sess-a", "user", "can you open a PR for the dns split")
    add("sess-a", "assistant", "Opened ANG-Ventures/hermes-agent#1320 for the dns split.")
    add("sess-a", "tool", "PR 1320 created (tool row must never surface)")
    add("sess-a", "user", "great, thanks")
    add("sess-b", "user", "unrelated chatter about lunch")
    add("sess-c", "assistant", f"Merged at {FULL_SHA}; card t_caf70ff0 closed.")
    add("sess-d", "assistant", "card t_caf70ff0 is still running")
    add("sess-e", "user", "## Mem0 Memory\nrecall echo of #1320")
    add("sess-f", "user", "x" * 5000 + " deploy of 9a8b7c6 failed " + "y" * 5000)
    store.close() if hasattr(store, "close") else None
    return path


def _store(tmp_path, rows, name="lcm.db"):
    from plugins.context_engine.lcm.store import MessageStore
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    store = MessageStore(str(path))
    for sid, role, text in rows:
        store.append(sid, {"role": role, "content": text})
    store.close() if hasattr(store, "close") else None
    return path


def _cfg(db, **kw):
    cfg = session_fts.load_session_fts_config({"enabled": True, "db_path": str(db)})
    cfg.update(kw)
    return cfg


# -- detector -----------------------------------------------------------------------------

@pytest.mark.parametrize("q,want", [
    ("what happened on PR #1320", "1320"),
    ("status of hermes-agent#1320", "1320"),
    ("pr 1320 review", "1320"),
    ("what did card t_caf70ff0 conclude", "t_caf70ff0"),
    ("which branch has commit f40fcfb", "f40fcfb"),
    (f"was {FULL_SHA[:12]} deployed", FULL_SHA[:12]),
    ("what lives on 192.168.1.208", "192.168.1.208"),
    ("which service listens on port 8443", "8443"),
])
def test_identifier_terms_positive(q, want):
    assert want in session_fts.identifier_terms(q, EXACT)


@pytest.mark.parametrize("q", [
    "where did we decide the local dns split",
    "what does Ace prefer for coffee",
    "yes please",
    "",
    "decaf or regular",          # 5 hex-ish letters, no digit
    "&#1234; entity",            # HTML entity is not an issue number
    "[Mon 2026-12-07 15:02 PST] what should we cook",   # gateway timestamp prefix
    "an end-to-end follow-up-card",                     # hyphenated words
    "run 10 times please",                              # plain count after run/build/card
    "build 2026 failed",                                # bare 4-digit year
    "why did build 4471 fail",                          # build numbers are not ids
    "card 12 and #12",                                  # under 3 digits
])
def test_identifier_terms_negative(q):
    assert session_fts.identifier_terms(q, EXACT) == []


def test_identifier_terms_dedup_and_cap():
    terms = session_fts.identifier_terms("t_caf70ff0 t_caf70ff0 #120 #130 #140 #150 #160", EXACT, 3)
    assert terms == ["t_caf70ff0", "120", "130"]


def test_dedupe_is_exact_token_only(tmp_path):
    # Prism 10cc7bee50d8: "320" is inside "1320" but is a different PR.
    assert session_fts.identifier_terms("Compare PR 1320 and PR 320", EXACT) == ["1320", "320"]
    db = _store(tmp_path, [("s1", "assistant", "PR 320 merged last week")])
    hits = session_fts.search_sessions("Compare PR 1320 and PR 320", exact_re=EXACT, cfg=_cfg(db))
    assert [h["session_id"] for h in hits] == ["s1"]


def test_repo_qualified_pr_keeps_repo(tmp_path):
    # Prism f4c27bbca4c0: alpha/app#1320 must not be answered by beta/app#1320.
    assert session_fts.identifier_terms("what happened on alpha/app#1320", EXACT) == ["alpha/app#1320"]
    assert session_fts.fts_expression(["alpha/app#1320"]) == '("alpha/app" AND "1320")'
    db = _store(tmp_path, [("s-old", "assistant", "alpha/app#1320 merged"),
                           ("s-new", "assistant", "beta/app#1320 closed unmerged")])
    hits = session_fts.search_sessions("what happened on alpha/app#1320", exact_re=EXACT,
                                       cfg=_cfg(db, max_hits=1))
    assert [h["session_id"] for h in hits] == ["s-old"]
    # unqualified still finds both repos, newest first
    hits = session_fts.search_sessions("what happened on PR 1320", exact_re=EXACT, cfg=_cfg(db))
    assert [h["session_id"] for h in hits] == ["s-new", "s-old"]


def test_coverage_on_identifier_boundaries(tmp_path):
    # Prism 45c480905b01: a row with #13201 does not carry #1320, so the older row that carries
    # both ids wins max_hits=1. SHA prefixes still count.
    db = _store(tmp_path, [("s-both", "assistant", "PR #1320 and PR #2134 landed together"),
                           ("s-near", "assistant", "PR #13201 and PR #2134 landed together")])
    hits = session_fts.search_sessions("PR #1320 and PR #2134", exact_re=EXACT,
                                       cfg=_cfg(db, max_hits=1))
    assert [h["session_id"] for h in hits] == ["s-both"]
    pats = session_fts._term_patterns(["f40fcfb"])
    assert session_fts._coverage(f"merged at {FULL_SHA}", pats) == 1


def test_fts_expression_prefix_for_hex():
    assert session_fts.fts_expression(["f40fcfb", "1320", 'a"b']) == '"f40fcfb"* OR "1320" OR "ab"'


# -- search over a real LCM store -------------------------------------------------------------

def test_finds_window_with_neighbours_and_skips_tool_rows(lcm_db):
    hits = session_fts.search_sessions("what happened on PR #1320", exact_re=EXACT, cfg=_cfg(lcm_db))
    assert [h["session_id"] for h in hits] == ["sess-a"]
    text = hits[0]["text"]
    assert "hermes-agent#1320" in text
    assert "user: can you open a PR for the dns split" in text      # neighbour before
    assert "user: great, thanks" in text                            # neighbour after (tool row skipped)
    assert "tool row must never surface" not in text
    assert "recall echo" not in text                                # own recall block never re-found


def test_short_sha_prefix_finds_full_sha(lcm_db):
    hits = session_fts.search_sessions("is f40fcfb live", exact_re=EXACT, cfg=_cfg(lcm_db))
    assert hits and hits[0]["session_id"] == "sess-c"


def test_multi_identifier_coverage_ranks_first(lcm_db):
    # sess-d is newer and carries one id; sess-c carries both -> sess-c first
    hits = session_fts.search_sessions(f"card t_caf70ff0 and {FULL_SHA[:10]}", exact_re=EXACT,
                                       cfg=_cfg(lcm_db))
    assert [h["session_id"] for h in hits][:2] == ["sess-c", "sess-d"]


def test_excludes_current_session(lcm_db):
    hits = session_fts.search_sessions("PR #1320", exact_re=EXACT, cfg=_cfg(lcm_db),
                                       exclude_session_id="sess-a")
    assert hits == []


def test_char_budget_and_best_window(lcm_db):
    hits = session_fts.search_sessions("deploy 9a8b7c6", exact_re=EXACT,
                                       cfg=_cfg(lcm_db, window_chars=400, char_budget=400))
    assert len(hits) == 1
    assert "deploy of 9a8b7c6 failed" in hits[0]["text"]
    assert len(hits[0]["text"]) <= 402                              # window + ellipses


def test_max_hits(lcm_db):
    hits = session_fts.search_sessions("t_caf70ff0", exact_re=EXACT, cfg=_cfg(lcm_db, max_hits=1))
    assert len(hits) == 1


def test_non_identifier_query_never_opens_store(lcm_db, monkeypatch):
    monkeypatch.setattr(session_fts, "resolve_db_path", lambda *_: pytest.fail("store opened"))
    assert session_fts.search_sessions("local dns split", exact_re=EXACT, cfg=_cfg(lcm_db)) == []


# -- degraded-safe ------------------------------------------------------------------------

def test_no_store_is_silent(tmp_path, monkeypatch):
    monkeypatch.delenv("LCM_DATABASE_PATH", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))           # no lcm.db there
    cfg = session_fts.load_session_fts_config({"enabled": True})
    assert session_fts.resolve_db_path("") is None
    assert session_fts.search_sessions("PR #1320", exact_re=EXACT, cfg=cfg) == []


def test_env_override_path(lcm_db, monkeypatch):
    monkeypatch.setenv("LCM_DATABASE_PATH", str(lcm_db))
    assert session_fts.resolve_db_path("") == lcm_db


def test_store_path_follows_bound_profile_not_launch_env(tmp_path, monkeypatch):
    # Prism 8527820b6717: the launch profile A sets LCM_DATABASE_PATH; a routed profile B
    # (multiplex binds B through the home contextvar, not os.environ) must search B's store.
    import plugins.memory.mem0 as mod
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    a = _store(tmp_path / "A", [("sa", "assistant", "PR #1320 private note of profile A")])
    b = _store(tmp_path / "B", [("sb", "assistant", "PR #1320 note of profile B")])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "A"))
    monkeypatch.setenv("LCM_DATABASE_PATH", str(a))
    cfg = session_fts.load_session_fts_config({"enabled": True})
    assert session_fts.bound_db_path("") == a                    # the launch profile itself
    tok = set_hermes_home_override(str(tmp_path / "B"))
    try:
        assert session_fts.bound_db_path("") == b
        hits = session_fts.search_sessions("PR #1320", exact_re=EXACT, cfg=cfg)
        assert [h["session_id"] for h in hits] == ["sb"]
        # the provider pins B's store at initialize() and keeps it outside the scope
        monkeypatch.setattr(mod, "_load_config", lambda: {"mem0_session_fts": {"enabled": True}})
        p = Mem0MemoryProvider()
        try:
            p.initialize(session_id="sess-x")
        except Exception:
            pass
    finally:
        reset_hermes_home_override(tok)
    assert p._session_fts_db == b
    assert [h["session_id"] for h in p._session_hits("PR #1320")] == ["sb"]


@pytest.mark.parametrize("content", [b"not a sqlite file" * 100, None])
def test_bad_store_returns_empty(tmp_path, content):
    db = tmp_path / "lcm.db"
    if content is None:
        import sqlite3
        sqlite3.connect(db).execute("CREATE TABLE messages(store_id INTEGER)").connection.close()
    else:
        db.write_bytes(content)
    assert session_fts.search_sessions("PR #1320", exact_re=EXACT, cfg=_cfg(db)) == []


def test_deadline_interrupts_query(lcm_db, monkeypatch):
    clock = iter([0.0] + [1000.0] * 10000)                        # deadline already passed on first tick
    monkeypatch.setattr(session_fts.time, "monotonic", lambda: next(clock))
    assert session_fts.search_sessions("PR #1320", exact_re=EXACT,
                                       cfg=_cfg(lcm_db, deadline_s=0.5)) == []


def test_deadline_after_window_assembly(lcm_db, monkeypatch):
    # The FTS query finishes in time; the neighbour reads overrun -> nothing is returned.
    real = session_fts.time.monotonic
    state = {"late": False}
    monkeypatch.setattr(session_fts.time, "monotonic", lambda: real() + (1000.0 if state["late"] else 0.0))
    real_best = session_fts.best_window
    calls = []
    monkeypatch.setattr(session_fts, "best_window", lambda *a: calls.append(1) or real_best(*a))

    class _Conn:
        def __init__(self, c):
            self._c = c
        def __getattr__(self, n):
            return getattr(self._c, n)
        def execute(self, sql, *a):
            if sql.startswith("SELECT store_id, role, search_content FROM messages WHERE store_id=?"):
                state["late"] = True        # the last neighbour read of the window loop
            return self._c.execute(sql, *a)
    real_connect = session_fts.sqlite3.connect
    monkeypatch.setattr(session_fts.sqlite3, "connect", lambda *a, **k: _Conn(real_connect(*a, **k)))
    assert session_fts.search_sessions("PR #1320", exact_re=EXACT, cfg=_cfg(lcm_db, max_hits=1)) == []
    assert calls == []


def test_config_defaults_off():
    assert session_fts.load_session_fts_config(None)["enabled"] is False
    assert session_fts.load_session_fts_config({"bogus": 1, "max_hits": None}) == session_fts.SESSION_FTS_DEFAULTS


def test_config_schema_knows_block():
    from plugins.memory.mem0 import config_schema
    issues = config_schema.validate({"mem0_session_fts": {"enabled": False, "deadline_s": 1.0,
                                                          "db_path": "/x/lcm.db"}})
    assert not [i for i in issues if i[1].startswith("mem0_session_fts")]


# -- provider wiring ----------------------------------------------------------------------

def _provider(lcm_db, enabled, mem0_rows=None):
    p = Mem0MemoryProvider()
    p._config = {}
    p._rerank = False
    p._keyword_search = None
    p._temporal_search = False
    p._consecutive_failures = 0
    p._breaker_open_until = 0
    p._session_fts_cfg = _cfg(lcm_db)
    p._session_fts_enabled = enabled

    class _Stub:
        def search(self, **kw):
            return list(mem0_rows or [])
    p._get_client = lambda: _Stub()
    p._drop_forgotten = lambda rows: rows
    p._read_filters = lambda: {}
    return p


def _run_prefetch(p, query, session_id=""):
    p.queue_prefetch(query, session_id=session_id)
    if p._prefetch_future:
        p._prefetch_future.result(timeout=5)
    return p.prefetch(query)


def test_flag_off_is_inert(lcm_db, monkeypatch):
    calls = []
    monkeypatch.setattr(session_fts, "search_sessions", lambda *a, **k: calls.append(1) or [])
    p = _provider(lcm_db, enabled=False, mem0_rows=[{"memory": "fact one"}])
    assert _run_prefetch(p, "what happened on PR #1320") == "## Mem0 Memory\n- fact one"
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    assert "sessions" not in reply
    assert calls == []


def test_flag_on_prefetch_never_runs_the_leg(lcm_db, monkeypatch):
    # Operator ruling 2: no automatic prefetch leg; the leg is reachable only via mem0_search.
    calls = []
    monkeypatch.setattr(session_fts, "search_sessions", lambda *a, **k: calls.append(1) or [])
    p = _provider(lcm_db, enabled=True, mem0_rows=[{"memory": "fact one"}])
    assert _run_prefetch(p, "what happened on PR #1320", session_id="sess-z") == "## Mem0 Memory\n- fact one"
    assert calls == []


def test_flag_on_non_identifier_query_skips_leg(lcm_db, monkeypatch):
    calls = []
    real = session_fts.resolve_db_path
    monkeypatch.setattr(session_fts, "resolve_db_path", lambda *a: calls.append(1) or real(*a))
    p = _provider(lcm_db, enabled=True, mem0_rows=[{"memory": "m", "score": 0.9}])
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "where did we decide the local dns split"}))
    assert "sessions" not in reply and calls == []


def test_flag_on_search_sessions_key(lcm_db):
    p = _provider(lcm_db, enabled=True, mem0_rows=[{"memory": "m", "score": 0.9}])
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    assert reply["results"][0]["memory"] == "m"
    assert reply["sessions"][0]["session_id"] == "sess-a"
    empty = json.loads(_provider(lcm_db, enabled=True).handle_tool_call(
        "mem0_search", {"query": "PR #1320"}))
    assert empty["result"] == "No relevant memories found." and empty["sessions"]


def test_search_excludes_current_session_from_initialize(lcm_db):
    p = _provider(lcm_db, enabled=True, mem0_rows=[{"memory": "m", "score": 0.9}])
    p._session_id = "sess-a"       # what initialize(session_id="sess-a") records
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    assert "sessions" not in reply
    p.on_session_switch("sess-new")
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    assert reply["sessions"][0]["session_id"] == "sess-a"


def test_initialize_records_session_id(lcm_db, monkeypatch, tmp_path):
    import plugins.memory.mem0 as mod
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mod, "_load_config", lambda: {"mem0_session_fts": {"enabled": True,
                                                                            "db_path": str(lcm_db)}})
    p = Mem0MemoryProvider()
    try:
        p.initialize(session_id="sess-a")
    except Exception:
        pass   # later init steps may need a live store; the id is bound with the leg config
    assert p._session_id == "sess-a"
    assert p._session_fts_enabled is True and p._session_fts_db == lcm_db


def _luhn_card(body="453201511283036"):
    """A made-up Luhn-valid Visa-shaped number (not a published test number, which the masker
    leaves alone as a placeholder)."""
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch) * (2 if i % 2 == 0 else 1)
        total += d - 9 if d > 9 else d
    return body + str((10 - total % 10) % 10)


CARD = _luhn_card()


def test_session_windows_are_card_masked(tmp_path, monkeypatch):
    from agent import redact_cards
    assert redact_cards.luhn(CARD)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"security": {}})
    db = _store(tmp_path, [("s1", "assistant", f"PR #1320 checkout used {CARD} ok")])
    p = _provider(db, enabled=True, mem0_rows=[{"memory": "m", "score": 0.9}])
    raw = json.dumps(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    text = reply["sessions"][0]["text"]
    assert CARD not in text and CARD not in raw and CARD[-4:] in text and "PR #1320" in text
    # knob off -> unmasked (same knob the recall query uses)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda: {"security": {"mask_card_numbers_memory_capture": False}})
    reply = json.loads(p.handle_tool_call("mem0_search", {"query": "PR #1320"}))
    assert CARD in reply["sessions"][0]["text"]
