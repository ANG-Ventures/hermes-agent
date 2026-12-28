"""Unit tests for the memory_search identifier detector plus lcm_grep hint (t_1d8d5081).

No store or network is touched. Run from the repo root:
  python -m pytest plugins/memory/mem0/test_history_hint.py -q -o addopts=""
"""
import json

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, history_hint

EXACT = Mem0MemoryProvider._EXACT_TOKEN_RE
FULL_SHA = "f40fcfbfaf8e5e049645944f750cf73706303375"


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
    assert want in history_hint.identifier_terms(q, EXACT)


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
    assert history_hint.identifier_terms(q, EXACT) == []


def test_identifier_terms_dedup_and_cap():
    terms = history_hint.identifier_terms("t_caf70ff0 t_caf70ff0 #120 #130 #140 #150 #160", EXACT, 3)
    assert terms == ["t_caf70ff0", "120", "130"]


def test_dedupe_is_exact_token_only():
    assert history_hint.identifier_terms("Compare PR 1320 and PR 320", EXACT) == ["1320", "320"]


def test_repo_qualified_pr_kept_whole():
    assert history_hint.identifier_terms("what happened on alpha/app#1320", EXACT) == ["alpha/app#1320"]


def test_config_defaults_off():
    assert history_hint.load_history_hint_config(None)["enabled"] is False
    assert history_hint.load_history_hint_config({"bogus": 1, "max_terms": None}) == \
        history_hint.HISTORY_HINT_DEFAULTS


def test_config_schema_knows_block():
    from plugins.memory.mem0 import config_schema
    issues = config_schema.validate({"mem0_history_hint": {"enabled": False, "max_terms": 4}})
    assert not [i for i in issues if i[1].startswith("mem0_history_hint")]


def test_hint_text_names_terms_and_lcm_grep():
    assert history_hint.history_hint([]) == ""
    h = history_hint.history_hint(["1320", "t_caf70ff0"])
    assert '"1320"' in h and '"t_caf70ff0"' in h and "lcm_grep" in h and "session_scope='all'" in h
    assert "match='any'" not in h  # t_0bfb2615: off unless lcm.grep_agent_window_chars > 0
    h = history_hint.history_hint(["1320", "t_caf70ff0"], match_any=True)
    assert "session_scope='all' and match='any'" in h  # the any-term search for plain-words questions


@pytest.mark.parametrize("term,query", [
    ("f40fcfb", "f40fcfb*"),                 # short SHA -> FTS prefix, finds the full hash
    (FULL_SHA[:12], FULL_SHA[:12] + "*"),
    ("1320", '"1320"'),                      # all digits: not a SHA, quoted
    ("t_caf70ff0", '"t_caf70ff0"'),
    ("192.168.1.208", '"192.168.1.208"'),
])
def test_lcm_query_prefix_for_shas(term, query):
    # Prism 68cbbb95a852: a quoted short SHA never matches the stored full hash token.
    assert history_hint.lcm_query(term) == query
    assert repr(query) in history_hint.history_hint([term])


# -- provider wiring ----------------------------------------------------------------------

def _provider(enabled, mem0_rows=None):
    p = Mem0MemoryProvider()
    p._config = {}
    p._rerank = False
    p._keyword_search = None
    p._temporal_search = False
    p._consecutive_failures = 0
    p._breaker_open_until = 0
    p._history_hint_cfg = history_hint.load_history_hint_config({"enabled": enabled})
    p._history_hint_enabled = enabled

    class _Stub:
        def search(self, **kw):
            return list(mem0_rows or [])
    p._get_client = lambda: _Stub()
    p._drop_forgotten = lambda rows: rows
    p._read_filters = lambda: {}
    return p


ROWS = [{"memory": "m", "score": 0.9}]


@pytest.mark.parametrize("rows", [ROWS, []])
def test_hint_present_with_switch_on(rows):
    reply = json.loads(_provider(True, rows).handle_tool_call(
        "memory_search", {"query": "what happened on PR #1320"}))
    assert "1320" in reply["history_hint"] and "lcm_grep" in reply["history_hint"]
    if rows:
        assert reply["results"][0]["memory"] == "m" and reply["count"] == 1
    else:
        assert reply["result"] == "No relevant memories found."
    assert set(reply) - {"history_hint"} == ({"results", "count"} if rows else {"result"})


@pytest.mark.parametrize("rows", [ROWS, []])
def test_no_hint_without_identifier(rows):
    reply = json.loads(_provider(True, rows).handle_tool_call(
        "memory_search", {"query": "where did we decide the local dns split"}))
    assert "history_hint" not in reply


@pytest.mark.parametrize("rows", [ROWS, []])
@pytest.mark.parametrize("q", ["what happened on PR #1320", "where did we decide the dns split"])
def test_switch_off_byte_identical_to_main(rows, q):
    # Switch off = the switch-on reply minus history_hint, byte for byte (docs leg off).
    # Derived from the live reply so a new result field does not make this stale.
    on = json.loads(_provider(True, rows).handle_tool_call("memory_search", {"query": q}))
    on.pop("history_hint", None)
    assert _provider(False, rows).handle_tool_call("memory_search", {"query": q}) == json.dumps(on)


def test_initialize_reads_block(monkeypatch, tmp_path):
    import plugins.memory.mem0 as mod
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mod, "_load_config", lambda: {"mem0_history_hint": {"enabled": True,
                                                                           "max_terms": 2}})
    p = Mem0MemoryProvider()
    try:
        p.initialize(session_id="s")
    except Exception:
        pass   # later init steps may need a live store; the block is read before them
    assert p._history_hint_enabled is True and p._history_hint_cfg["max_terms"] == 2


def test_hint_match_any_sentence_is_gated_on_the_lcm_switch(monkeypatch):
    """Independent read (deleg_fe1e1031): the match='any' sentence ships only with lcm.grep_agent_window_chars > 0,
    so merging changes nothing live; off, the text is main's."""
    main = ("Memory does not keep work identifiers. For exact session history, call lcm_grep "
            "once per identifier with these queries: '\"1320\"', "
            "e.g. lcm_grep(query='\"1320\"', session_scope='all').")
    assert history_hint.history_hint(["1320"]) == main
    assert history_hint.history_hint(["1320"], match_any=True).startswith(main[:-1])
    assert "match='any'" in history_hint.history_hint(["1320"], match_any=True)
    monkeypatch.setenv("LCM_GREP_AGENT_WINDOW_CHARS", "0")
    assert history_hint.lcm_grep_match_any_advertised() is False
    monkeypatch.setenv("LCM_GREP_AGENT_WINDOW_CHARS", "6000")
    assert history_hint.lcm_grep_match_any_advertised() is True
