"""Session-history leg of turn-start recall (t_0bfb2615): properties P1-P7 of the card.

Every test drives the real turn-start recall function (``turn_context._memory_turn_start_and_prefetch``) and reads
the model-bound bytes of the user turn (``compose_user_api_content``) over a real LCMEngine store in tmp_path.
"""
from __future__ import annotations

import ast
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import session_history_recall as shr
from agent.turn_context import _memory_turn_start_and_prefetch, compose_user_api_content
from plugins.context_engine.lcm import tools as lcm_tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

MEM0_TEXT = "## Mem0 Memory\n- Ace prefers short replies"
CARD = "4539148803436467"  # Luhn-valid, not a well-known test number (those are left unmasked on purpose)
API_KEY = "sk-proj-" + "Q7fakeKeyZ9x" * 4  # synthetic, built at runtime so no key literal is committed
ON = {"enabled": True, "max_hits": 4, "max_chars": 2000, "timeout_s": 5.0}


class _Manager:
    def __init__(self, text=MEM0_TEXT):
        self.text = text
        self.queries = []

    def on_turn_start(self, *a, **k):
        pass

    def prefetch_all(self, query, *, session_id=""):
        self.queries.append(query)
        return self.text

    def describe_recall(self):
        return ""


def _engine(home: Path, session_id: str = "cur", database_path: str | None = None) -> LCMEngine:
    home.mkdir(parents=True, exist_ok=True)
    cfg = LCMConfig(database_path=database_path) if database_path is not None else LCMConfig()
    eng = LCMEngine(config=cfg, hermes_home=str(home))
    eng._session_id = session_id
    return eng


def _agent(engine, cfg=ON, session_id="cur", manager=None):
    return SimpleNamespace(
        _memory_manager=manager or _Manager(), _user_turn_count=1, session_id=session_id,
        context_compressor=engine, _session_history_recall_cfg=dict(cfg) if cfg is not None else None,
        _emit_status=lambda *_a, **_k: None,
    )


def _turn(agent, message: str) -> str:
    """The model-bound content of a user turn carrying ``message``."""
    ext = _memory_turn_start_and_prefetch(agent, message)
    return compose_user_api_content(message, ext, "") or message


@pytest.fixture
def engine(tmp_path):
    eng = _engine(tmp_path / "home")
    yield eng
    eng.shutdown()


# P1 ---------------------------------------------------------------------------------------------------------------

def test_p1_leg_uses_the_lcm_grep_search_function(engine, monkeypatch):
    engine._store.append_batch("old", [{"role": "user", "content": "the marmoset gateway rollout failed twice"}])
    calls = []
    real = lcm_tools._lcm_grep_full_text

    def spy(args, **kwargs):
        calls.append(dict(args))
        return real(args, **kwargs)

    monkeypatch.setattr(lcm_tools, "_lcm_grep_full_text", spy)
    out = _turn(_agent(engine), "what about the marmoset gateway rollout?")
    assert calls and calls[0]["session_scope"] == "all" and calls[0]["match"] == "any"
    assert calls[0]["query"] == "what about the marmoset gateway rollout?"  # term choice is lcm_grep's own
    # The snippet in the block is the lcm_grep tool's own snippet for the same query, byte for byte.
    tool = __import__("json").loads(engine.handle_tool_call(
        "lcm_grep", {"query": calls[0]["query"], "session_scope": "all", "match": "any"}))
    assert tool["results"] and tool["results"][0]["snippet"] in out


def test_p1_leg_module_has_no_search_implementation_of_its_own():
    src = Path(shr.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names} | {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "sqlite3" not in imported
    for needle in ("MATCH", "bm25", "snippet(", "ORDER BY", "messages_fts", "STOP"):
        assert needle not in src, needle


# P2 ---------------------------------------------------------------------------------------------------------------

def test_p2_card_number_and_api_key_never_reach_the_model(engine):
    engine._store.append_batch("old", [{"role": "user", "content": f"walrus billing card {CARD} key {API_KEY} done"}])
    out = _turn(_agent(engine), "which card did the walrus billing use?")
    assert "walrus" in out  # the hit was injected
    assert CARD not in out and CARD[:4] + " " not in out
    assert "XXXXXXXXXXXX6467" in out  # masked by the tool-result masker, last four kept
    assert API_KEY not in out and API_KEY[8:] not in out


def test_p2_block_is_exactly_the_tool_result_masker_output(engine, monkeypatch):
    engine._store.append_batch("old", [{"role": "user", "content": f"walrus billing card {CARD} done"}])
    seen = []
    import agent.tool_dispatch_helpers as tdh
    real = tdh.mask_cards_for_tool

    def spy(name, content):
        out = real(name, content)
        seen.append((name, content, out))
        return out

    monkeypatch.setattr(tdh, "mask_cards_for_tool", spy)
    out = _turn(_agent(engine), "walrus billing card")
    assert len(seen) == 1 and seen[0][0] == "lcm_grep"
    assert CARD in seen[0][1] and seen[0][2] in out and CARD not in out


def test_p2_mask_failure_drops_the_block(engine, monkeypatch):
    engine._store.append_batch("old", [{"role": "user", "content": f"walrus billing card {CARD} done"}])
    import agent.tool_dispatch_helpers as tdh

    def boom(name, content):
        raise RuntimeError("mask down")

    monkeypatch.setattr(tdh, "mask_cards_for_tool", boom)
    agent = _agent(engine)
    out = _turn(agent, "walrus billing card")
    assert "walrus" not in out.split("walrus billing card", 1)[1]
    assert agent._session_history_recall_counts == {"mask_error": 1}


# P3 ---------------------------------------------------------------------------------------------------------------

def test_p3_each_turn_searches_its_own_message(engine):
    engine._store.append_batch("old1", [{"role": "user", "content": "zanzibar ferry booked for the offsite"}])
    engine._store.append_batch("old2", [{"role": "user", "content": "quixotic dashboard redesign was shelved"}])
    agent = _agent(engine)
    first = _turn(agent, "the zanzibar ferry?")
    second = _turn(agent, "and the quixotic dashboard?")
    assert "booked for the offsite" in first and "quixotic" not in first
    assert "redesign was shelved" in second and "zanzibar" not in second


# P4 ---------------------------------------------------------------------------------------------------------------

def test_p4_store_is_the_bound_profiles_not_the_launch_environment(tmp_path, monkeypatch):
    eng_a = _engine(tmp_path / "profiles" / "a")
    eng_b = _engine(tmp_path / "profiles" / "b")
    try:
        assert Path(eng_a._store.db_path) != Path(eng_b._store.db_path)
        eng_a._store.append_batch("old", [{"role": "user", "content": "pelican note for profile alpha"}])
        eng_b._store.append_batch("old", [{"role": "user", "content": "pelican note for profile bravo"}])
        # The launch process points at profile b; the agent is bound to profile a.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "b"))
        monkeypatch.setenv("LCM_DATABASE_PATH", str(eng_b._store.db_path))
        out_a = _turn(_agent(eng_a), "pelican note")
        out_b = _turn(_agent(eng_b), "pelican note")
        assert "profile alpha" in out_a and "bravo" not in out_a
        assert "profile bravo" in out_b and "alpha" not in out_b
    finally:
        eng_a.shutdown()
        eng_b.shutdown()


# P5 ---------------------------------------------------------------------------------------------------------------

def test_p5_current_session_messages_are_excluded(engine):
    engine._store.append_batch("cur", [{"role": "user", "content": "ocelot rota from this very session"}])
    engine._store.append_batch("old", [{"role": "user", "content": "ocelot rota agreed last week"}])
    out = _turn(_agent(engine, session_id="cur"), "ocelot rota")
    assert "agreed last week" in out
    assert "this very session" not in out



def test_p5_current_session_rows_never_take_the_hit_budget(engine):
    # Prism 4068d8fa721a: the current session's better-ranked rows used to fill the search LIMIT first.
    engine._store.append_batch("cur", [
        {"role": "user", "content": f"ibis ledger ibis ledger ibis ledger {i}"} for i in range(20)
    ])
    engine._store.append_batch("old", [{"role": "user", "content": "the ibis ledger was signed off in march by finance"}])
    out = _turn(_agent(engine, cfg=dict(ON, max_hits=4), session_id="cur"), "ibis ledger")
    assert "signed off in march" in out


def test_p5_exclusion_is_refused_outside_the_any_term_all_sessions_search(engine):
    out = __import__("json").loads(engine.handle_tool_call(
        "lcm_grep", {"query": "ibis", "session_scope": "current", "exclude_session_id": "cur"}))
    assert "exclude_session_id requires" in out["error"]


# P6 ---------------------------------------------------------------------------------------------------------------

def _block_lines(out: str) -> list:
    block = out.split(shr._HEADER, 1)[1].split("</memory-context>", 1)[0]
    return [l for l in block.splitlines() if l.startswith("- [")]


def test_p6_block_respects_hit_budget(engine):
    for i in range(12):
        engine._store.append_batch(f"old{i}", [{"role": "user", "content": f"heron budget row {i}"}])
    out = _turn(_agent(engine, cfg=dict(ON, max_hits=3, max_chars=5000)), "heron budget")
    assert len(_block_lines(out)) == 3


def test_p6_block_respects_char_budget(engine):
    for i in range(12):
        engine._store.append_batch(f"old{i}", [{"role": "user", "content": f"heron budget row {i} " + "pad " * 30}])
    out = _turn(_agent(engine, cfg=dict(ON, max_hits=10, max_chars=700)), "heron budget")
    lines = _block_lines(out)
    assert 1 <= len(lines) < 10
    assert len(shr._HEADER) + sum(1 + len(l) for l in lines) <= 700


@pytest.mark.parametrize("fault", ["timeout", "error", "unreadable"])
def test_p6_fault_leaves_todays_recall_and_counts(engine, monkeypatch, tmp_path, fault):
    engine._store.append_batch("old", [{"role": "user", "content": "kestrel fault row"}])
    cfg = dict(ON, timeout_s=0.3)
    if fault == "timeout":
        monkeypatch.setattr(engine, "search_history", lambda *a, **k: time.sleep(3))
    elif fault == "error":
        def boom(*a, **k):
            raise RuntimeError("store exploded")
        monkeypatch.setattr(engine, "search_history", boom)
    else:
        monkeypatch.setattr(engine._store, "db_path", tmp_path / "missing" / "lcm.db")
    agent = _agent(engine, cfg=cfg)
    t0 = time.monotonic()
    ext = _memory_turn_start_and_prefetch(agent, "kestrel fault")
    elapsed = time.monotonic() - t0
    assert ext == MEM0_TEXT
    assert elapsed < 0.3 + 0.25
    assert agent._session_history_recall_counts == {"timeout" if fault == "timeout" else "error": 1}


# P7 ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cfg", [None, {}, {"enabled": False}, {"enabled": "true"}])
def test_p7_switch_off_is_byte_identical_and_never_searches(engine, monkeypatch, cfg):
    engine._store.append_batch("old", [{"role": "user", "content": "lynx off-switch row"}])
    called = []
    monkeypatch.setattr(engine, "search_history", lambda *a, **k: called.append(1) or {})
    message = "lynx off-switch"
    out = _turn(_agent(engine, cfg=cfg), message)
    # main: the turn carries exactly the provider text.
    assert out == compose_user_api_content(message, MEM0_TEXT, "")
    assert called == []


def test_p7_default_config_ships_the_switch_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["memory"]["session_history_recall"]["enabled"] is False


def test_leg_start_failure_keeps_the_provider_prefetch(engine, monkeypatch):
    # Prism 11f0c2571fb5: a leg failure must not skip the provider's recall.
    def boom(*a, **k):
        raise RuntimeError("leg down")

    monkeypatch.setattr(shr, "begin", boom)
    agent = _agent(engine)
    assert _memory_turn_start_and_prefetch(agent, "kestrel provider row") == MEM0_TEXT
    assert agent._memory_manager.queries == ["kestrel provider row"]
