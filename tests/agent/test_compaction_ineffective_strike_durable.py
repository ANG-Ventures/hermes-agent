"""The request-level anti-thrash strike must reach the session row.

``record_compaction_effectiveness`` counted a useless pass in memory only. Every automatic
compaction re-reads the row before it starts (and a rebuilt agent re-reads it on bind), so the
strike was replaced by the stored 0 and the breaker never tripped on this verdict. A pass refused
for growing the transcript did write its strike, but counted from the in-memory 0 that the
pre-commit session-end hook leaves, so the row stayed at 1. The passes
here run through the real ``_compress_context`` on a real ``SessionDB``, each on a freshly built
agent; only the summary model call is stubbed.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from agent.model_metadata import estimate_request_tokens_rough
from hermes_state import SessionDB

SID = "THRASH"


def _turn_agent(db: SessionDB, threshold_tokens: int, summary: str):
    """A fresh agent bound to the stored session, as after a restart or cache eviction."""
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        from run_agent import AIAgent

        agent = AIAgent(
            api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model",
            quiet_mode=True, session_db=db, session_id=SID, skip_context_files=True, skip_memory=True,
        )
    agent.compression_in_place = True
    cc = agent.context_compressor
    cc.protect_last_n = 2
    cc.threshold_tokens = threshold_tokens
    # A healthy summary: only the ineffective-pass verdict can trip the breaker, not the fallback streak.
    cc._generate_summary = lambda *a, **k: summary
    return agent


def _transcript(tail_words: int = 20_000) -> list:
    """A small compressible middle and a final exchange that always stays in the tail."""
    msgs = []
    for i in range(10):
        msgs.append({"role": "user", "content": f"mid {i} " + "word " * 500})
        msgs.append({"role": "assistant", "content": "ok"})
    msgs.append({"role": "user", "content": "recent " * tail_words})
    msgs.append({"role": "assistant", "content": "reply " * tail_words})
    return msgs


def _pass(db: SessionDB, messages: list, threshold_tokens: int, deferred: bool = False,
          summary: str = "short summary of the middle"):
    """One turn: load the session fresh, ask the trigger, compact if it says so."""
    agent = _turn_agent(db, threshold_tokens, summary)
    tokens = estimate_request_tokens_rough(messages, system_prompt="system prompt", tools=agent.tools or None)
    allowed = agent.context_compressor.should_compress(tokens)
    if allowed:
        agent._compress_context(messages, "system prompt", approx_tokens=tokens, defer_context_engine_notification=deferred)
    return agent, allowed


@pytest.fixture
def db(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(SID, source="discord")
    return db


@pytest.mark.parametrize("summary, refused", [("short summary", False), ("longer than the middle " * 5_000, True)],
                         ids=["committed", "refused_growth"])
def test_repeated_useless_passes_on_fresh_loads_are_stopped(db, summary, refused):
    seen = []
    for _ in range(4):
        agent, allowed = _pass(db, _transcript(), threshold_tokens=20_000, summary=summary)
        cc = agent.context_compressor
        if allowed:
            assert cc._last_compress_refused_would_grow is refused
        seen.append((allowed, cc._ineffective_compression_count, db.get_compression_ineffective_count(SID)))
    print("(should_compress, count in memory, count on the row) per pass:", seen)
    assert seen == [(True, 1, 1), (True, 2, 2), (False, 2, 2), (False, 2, 2)]


@pytest.mark.parametrize("deferred", [False, True], ids=["notified", "deferred_notification"])
def test_effective_pass_clears_the_strike_on_the_row(db, deferred):
    db.set_compression_ineffective_count(SID, 1)
    middle = [
        {"role": role, "content": "middle " * 3_000} for _ in range(10) for role in ("user", "assistant")
    ]
    agent, allowed = _pass(db, middle + _transcript(tail_words=10), threshold_tokens=45_000, deferred=deferred)
    cc = agent.context_compressor
    assert allowed and cc._last_compression_savings_pct >= 10
    assert (cc._ineffective_compression_count, db.get_compression_ineffective_count(SID)) == (0, 0)
