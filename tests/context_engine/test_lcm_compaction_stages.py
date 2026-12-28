"""Work LCM does after its summary returned is progress, is timed, and is what a timeout then names.

2026-12-28: the summary came back in about a minute, then matching the messages to a 67,000-row session took minutes
without a report. The host saw silence, blamed the summary model, dropped the attempt and ran the same work again.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from types import SimpleNamespace

import pytest

from agent import auxiliary_client as aux
from agent.compression_facade import _run_under_progress_timeout, _CommitFenceRegistration
from agent.conversation_compression import CompressionCommitFence
from agent.conversation_compression_deadline import compression_deadline_scope
from plugins.context_engine.lcm import engine as lcm_engine
from plugins.context_engine.lcm import reconcile
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from tests.waiting import wait_until

IDLE_SECONDS = 1.0


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(reconcile, "_ROW_MAP_PROGRESS_ROWS", 5, raising=False)
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda **_kw: ("a finished summary", 1))
    config = LCMConfig(
        database_path=str(tmp_path / "lcm.db"), fresh_tail_count=4, leaf_chunk_tokens=100,
        fresh_tail_token_budget_enabled=False,
    )
    engine = LCMEngine(config=config, hermes_home=str(tmp_path))
    engine.on_session_start("s1", platform="cli", context_length=200_000)
    yield engine
    engine.shutdown()


def _messages():
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "word " * 40}
            for i in range(60)]


def _compress(engine, messages, monkeypatch):
    """One host attempt around ``engine.compress``: (result, attempts run, warnings shown)."""
    monkeypatch.setattr("agent.conversation_compression.resolve_compression_fallback_routes",
                        lambda: [{"label": name, "model": name, "timeout": IDLE_SECONDS} for name in ("b1", "b2")],
                        raising=False)
    attempts, warnings = [], []
    agent = SimpleNamespace(context_compressor=engine, _emit_warning=warnings.append, _cached_system_prompt="kept")

    def run(fence, target_messages, same_turn_fallback_recovery=False):
        attempts.append(fence)
        with aux.aux_progress_hook(fence.touch_progress), compression_deadline_scope(fence), \
                aux.aux_interrupt_protection(cancel_check=lambda: fence.is_cancelled):
            result = engine.compress(target_messages, current_tokens=190_000)
        if not fence.begin_commit():
            return target_messages, "refused"
        fence.finish_commit()
        return result, "compacted"

    fence = CompressionCommitFence()
    result = _run_under_progress_timeout(
        agent, run, messages, "kept", active_fence=fence, registration=_CommitFenceRegistration(fence),
        fence_registration_lock=threading.RLock(), idle_timeout=IDLE_SECONDS, total_ceiling=60.0,
    )
    return result, attempts, warnings


def _delay(monkeypatch, owner, name, seconds):
    """Make *owner.name* take ``seconds(result)`` longer."""
    original = getattr(owner, name)

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(seconds(result))  # health: allow HX013 -- slow local work is the behaviour under test
        return result

    monkeypatch.setattr(owner, name, slow)


def test_long_row_map_after_the_summary_is_not_a_stall(engine, monkeypatch):
    _delay(monkeypatch, engine._store, "get_session_messages_after", lambda rows: 0.03 * len(rows))
    messages = _messages()
    started = time.monotonic()
    (result, prompt), attempts, warnings = _compress(engine, messages, monkeypatch)
    assert (prompt, len(attempts), warnings) == ("compacted", 1, [])
    assert time.monotonic() - started > IDLE_SECONDS, "the row map was not slow enough to prove anything"
    assert len(result) < len(messages)


def test_slow_steps_that_each_advance_commit_and_are_timed(engine, monkeypatch, caplog):
    for owner, name in ((engine._store, "get_time_bounds"), (engine, "_maybe_gc_compacted_tool_results"),
                        (engine, "_maybe_condense"), (engine, "_assemble_context")):
        _delay(monkeypatch, owner, name, lambda _result: 0.6 * IDLE_SECONDS)
    with caplog.at_level(logging.INFO, logger="agent.build_stage_clock"):
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    assert (prompt, len(attempts), warnings) == ("compacted", 1, [])
    [line] = [r.getMessage() for r in caplog.records if "PHASE=lcm_compaction_stages" in r.getMessage()]
    assert "session=s1 status=compacted" in line
    wall = {name: int(ms) for name, ms in re.findall(r"([a-z ]+):wall=(\d+),cpu=\d+", line)}
    assert all(wall[stage] >= 500 for stage in ("row map", "store node", "condense", "assemble")), line


def test_stall_after_the_summary_names_the_step_and_does_not_retry_a_model(engine, monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(engine, "_maybe_condense", lambda **_kw: release.wait(10))
    messages = _messages()
    with caplog.at_level(logging.INFO, logger="agent.build_stage_clock"):
        try:
            (result, _prompt), attempts, warnings = _compress(engine, messages, monkeypatch)
        finally:
            release.set()
        wait_until(lambda: "PHASE=" in caplog.text, timeout=5)
    assert result is messages
    assert len(attempts) == 1, "another summary model was asked although the summary was ready"
    [warning] = warnings
    assert "at this step: condense, after the summary was ready" in warning
    assert "no output from the summary model" not in warning
    assert "status=raised last=condense" in caplog.text


def test_stall_before_the_summary_still_blames_the_model_and_retries(engine, monkeypatch):
    release = threading.Event()

    def silent(**_kw):
        release.wait(10)
        return "late", 1

    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", silent)
    try:
        _result, attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert len(attempts) == 3
    assert "no output from the summary model" in warnings[0]


def test_retry_that_got_its_summary_and_then_stalled_is_the_last_one(engine, monkeypatch):
    release = threading.Event()
    calls = []

    def first_is_silent(**_kw):
        calls.append(True)
        if len(calls) == 1:
            release.wait(10)
        return "a summary", 1

    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", first_is_silent)
    monkeypatch.setattr(engine, "_maybe_condense", lambda **_kw: release.wait(10))
    try:
        _result, attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert len(attempts) == 2
    assert "at this step: condense, after the summary was ready" in warnings[0]


def _silent_once(monkeypatch, release, is_silent):
    """Summaries answer at once, except the first call *is_silent* picks: it says nothing until *release*."""
    silent = []

    def summarize(**kw):
        if not silent and is_silent(kw):
            silent.append(True)
            release.wait(10)
        return "a summary", 1

    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", summarize)
    return silent


def _leaf_sources(engine):
    return [node.source_ids for node in engine._dag.get_session_nodes("s1") if node.depth == 0]


def test_silent_condensation_model_is_retried_and_the_first_leaf_is_not_kept_twice(engine, monkeypatch):
    for n in range(3):
        engine._dag.add_node(SummaryNode(session_id="s1", depth=0, summary=f"older {n}", token_count=5,
                                         source_token_count=50, source_ids=[], source_type="messages", created_at=1.0))
    release = threading.Event()
    silent = _silent_once(monkeypatch, release, lambda kw: kw["depth"] == 1)
    try:
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert (silent, prompt, len(attempts), warnings) == ([True], "compacted", 2, [])
    nodes = engine._dag.get_session_nodes("s1")
    assert sorted(node.depth for node in nodes) == [0, 0, 0, 0, 1]
    assert len(_leaf_sources(engine)[-1]) == 56, "the retry lost the source rows of its summary"


def test_silent_model_in_a_later_leaf_pass_is_retried_with_every_row_covered_once(engine, monkeypatch):
    engine._config.dynamic_leaf_chunk_enabled = True
    engine._config.dynamic_leaf_chunk_max = 1000
    engine.threshold_tokens = 1
    calls = []
    release = threading.Event()
    _silent_once(monkeypatch, release, lambda kw: calls.append(kw) or len(calls) == 2)
    try:
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert (prompt, len(attempts), warnings) == ("compacted", 2, [])
    sources = _leaf_sources(engine)
    assert len(sources) > 1 and all(sources)
    covered = [row for ids in sources for row in ids]
    assert covered == sorted(set(covered))
    assert covered[0] == 1 and engine._last_compacted_store_id == covered[-1]


def test_cancelled_attempt_stores_no_node_and_keeps_the_frontier(engine, monkeypatch):
    cancelled = []
    monkeypatch.setattr(reconcile, "note_progress", lambda *_a: None, raising=False)
    _delay(monkeypatch, engine._store, "get_time_bounds", lambda _result: cancelled.append(True) or 0)
    with aux.aux_interrupt_protection(cancel_check=lambda: bool(cancelled)):
        with pytest.raises(aux.AuxiliaryExplicitCancellation):
            engine.compress(_messages(), current_tokens=190_000)
    assert engine._dag.get_session_nodes("s1") == []
    assert engine._last_compacted_store_id == 0
