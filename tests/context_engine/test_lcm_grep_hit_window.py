"""Wider per-hit text for lcm_grep ``match="any"`` (t_35f51cdc): shape A (turn-start leg ``window_chars``) and
shape B (``lcm.grep_agent_window_chars``: the tool schema advertises ``match`` and hits carry ``window``).

Both default off; off, the tool schema and every result are what they were.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.turn_context import _memory_turn_start_and_prefetch
from plugins.context_engine.lcm import tools
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.schemas import LCM_GREP

CARD = "4539148803436467"  # Luhn-valid, not a well-known test number
LONG = "filler words about nothing " * 200  # ~5,400 chars around the match


def _engine(tmp_path: Path, **cfg) -> LCMEngine:
    eng = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), **cfg), hermes_home=str(tmp_path))
    eng._store.append_batch("old", [
        {"role": "user", "content": "first message, before the question"},
        {"role": "user", "content": "which port did the marmoset relay move to?"},
        {"role": "assistant", "content": f"now on 18891 since tuesday; card {CARD} on file"},
        {"role": "user", "content": "thanks"},
    ])
    eng._store.append_batch("long", [{"role": "assistant", "content": LONG + "the quokka zephyr verdict" + LONG}])
    eng._session_id = "cur"
    return eng


@pytest.fixture
def engine(tmp_path):
    eng = _engine(tmp_path)
    yield eng
    eng.shutdown()


def _grep(engine, **args) -> dict:
    return json.loads(tools._lcm_grep_full_text({"session_scope": "all", "match": "any", **args}, engine=engine))


def test_window_carries_the_neighbouring_answer(engine):
    [hit] = _grep(engine, query="marmoset relay port", hit_window_chars=2000)["results"]  # only the question row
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


def test_switch_off_keeps_the_advertised_schema_and_results(engine):
    assert LCMConfig().grep_agent_window_chars == 0
    grep = engine.get_tool_schemas()[0]["function"]
    assert grep is LCM_GREP and "match" not in grep["parameters"]["properties"]
    out = json.loads(engine.handle_tool_call("lcm_grep", {"query": "marmoset", "session_scope": "all", "match": "any"}))
    assert out["results"] and all("window" not in r for r in out["results"])


def test_switch_on_advertises_match_and_widens_tool_hits(tmp_path):
    eng = _engine(tmp_path, grep_agent_window_chars=3000)
    try:
        grep = eng.get_tool_schemas()[0]["function"]
        assert grep["parameters"]["properties"]["match"]["enum"] == ["all", "any"]
        assert "match" not in LCM_GREP["parameters"]["properties"]  # the shared schema is not mutated
        out = json.loads(eng.handle_tool_call(
            "lcm_grep", {"query": "which port did the marmoset relay move to", "session_scope": "all", "match": "any"}))
        assert any("18891" in r.get("window", "") for r in out["results"])
    finally:
        eng.shutdown()


def test_switch_on_reads_the_config_key(monkeypatch):
    monkeypatch.setenv("LCM_GREP_AGENT_WINDOW_CHARS", "6000")
    assert LCMConfig.from_env().grep_agent_window_chars == 6000


def _leg_block(engine, cfg) -> str:
    class M:
        def on_turn_start(self, *a, **k):
            pass

        def prefetch_all(self, *a, **k):
            return "## Mem0 Memory\n- x"

        def describe_recall(self):
            return ""

    agent = SimpleNamespace(_memory_manager=M(), _user_turn_count=1, session_id="cur", context_compressor=engine,
                            _session_history_recall_cfg=cfg, _emit_status=lambda *a, **k: None)
    return _memory_turn_start_and_prefetch(agent, "which port did the marmoset relay move to?")


def test_leg_window_chars_injects_the_window_masked(engine):
    base = {"enabled": True, "max_hits": 2, "timeout_s": 5.0}
    narrow = _leg_block(engine, {**base, "max_chars": 2000})
    wide = _leg_block(engine, {**base, "max_chars": 6000, "window_chars": 2000})
    assert "18891" not in narrow  # the snippet of the question row does not reach the answer row
    assert "18891" in wide
    assert CARD not in wide  # the window passes the same masking as the snippets
