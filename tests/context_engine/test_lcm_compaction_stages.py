"""Work LCM does after its summary returned is progress, is timed, and is what a timeout then names.

2026-12-28: the summary came back in about a minute, then matching the messages to a 67,000-row session took minutes
without a report. The host saw silence, blamed the summary model, dropped the attempt and ran the same work again.
"""

from __future__ import annotations

import functools
import logging
import re
import threading
import time
from types import SimpleNamespace

import pytest

from agent import auxiliary_client as aux
from agent.compression_facade import _run_under_progress_timeout, _CommitFenceRegistration
from agent.context_compressor import DETERMINISTIC_SUMMARY_ROUTE, pin_summary_route, take_deterministic_summary_pin
from agent.conversation_compression import CompressionCommitFence
from agent.conversation_compression_deadline import HostStages, compression_deadline_scope
from plugins.context_engine.lcm import reconcile
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from tests.waiting import wait_until

IDLE_SECONDS = 2.0
BACKUPS = tuple({"label": name, "model": name, "timeout": IDLE_SECONDS} for name in ("b1", "b2"))


def _answer(monkeypatch, before=lambda _prompt: None):
    """Every provider call answers with a short summary, after ``before(prompt)``."""
    def call_llm(**kw):
        kw.get("route_info", {}).update(provider="lane", model="summarizer")  # as call_llm does before it sends
        before(kw["messages"][0]["content"])
        message = SimpleNamespace(content="a finished summary")
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])

    monkeypatch.setattr(aux, "call_llm", call_llm)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    _answer(monkeypatch)
    config = LCMConfig(
        database_path=str(tmp_path / "lcm.db"), fresh_tail_count=4, leaf_chunk_tokens=100,
        fresh_tail_token_budget_enabled=False,
    )
    engine = LCMEngine(config=config, hermes_home=str(tmp_path))
    engine.on_session_start("s1", platform="cli", context_length=200_000)
    engine._summarize_leaf_chunk_with_rescue(_messages())  # first-use imports and tokenizer load are not under test
    engine.test_runs = []
    yield engine
    # An attempt the host dropped runs on. Left alone it asks the next test's model, so it ends under this test's.
    assert all(ended.wait(30) for ended in engine.test_runs), "a dropped attempt never ended"
    engine.shutdown()


def _messages(words=40):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "word " * words}
            for i in range(60)]


def _compress(engine, messages, monkeypatch, routes=BACKUPS):
    """One host attempt around ``engine.compress``: (result, attempts run, warnings shown)."""
    monkeypatch.setattr("agent.conversation_compression._stall_retry_routes", lambda _escalate: [dict(r) for r in routes])
    attempts, warnings = [], []
    agent = SimpleNamespace(context_compressor=engine, _emit_warning=warnings.append, _cached_system_prompt="kept")

    def run(fence, target_messages, same_turn_fallback_recovery=False):
        attempts.append(fence)
        ended = threading.Event()
        engine.test_runs.append(ended)
        stages = HostStages(fence)
        with aux.aux_progress_hook(fence.touch_progress), compression_deadline_scope(fence), \
                aux.aux_interrupt_protection(cancel_check=lambda: fence.is_cancelled):
            try:
                result = engine.compress(target_messages, current_tokens=190_000)
            finally:
                stages.finish("s1")
                ended.set()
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
    monkeypatch.setattr(reconcile, "match_rows_after", functools.partial(reconcile.match_rows_after, limit=5))
    _delay(monkeypatch, reconcile, "match_rows_after", lambda rows: 0.05 * len(rows))
    messages = _messages()
    started = time.monotonic()
    (result, prompt), attempts, warnings = _compress(engine, messages, monkeypatch)
    assert (prompt, len(attempts), warnings) == ("compacted", 1, [])
    assert time.monotonic() - started > IDLE_SECONDS, "the row map was not slow enough to prove anything"
    assert len(result) < len(messages)


@pytest.mark.parametrize("fails", [False, True])
def test_stored_row_identities_are_kept_for_one_compaction_only(engine, monkeypatch, fails):
    """One long chat kept 408 MB of them for as long as its engine lived (t_540bc1fe)."""
    kept_while_running = []

    def condense(**_kw):
        kept_while_running.append(len(engine._stored_row_identity_cache))
        if fails:
            raise RuntimeError("condense failed")

    monkeypatch.setattr(engine, "_maybe_condense", condense)
    engine.compress(_messages(), current_tokens=190_000)
    assert kept_while_running == [60], "a later map call of the same compaction has nothing to reuse"
    assert engine._last_compression_status == ("degraded_fail_open" if fails else "compacted")
    assert engine._stored_row_identity_cache == {}


def test_slow_steps_that_each_advance_commit_and_are_timed(engine, monkeypatch, caplog):
    for owner, name in ((engine._store, "get_time_bounds"), (engine._dag, "add_node"),
                        (engine, "_maybe_condense"), (engine, "_assemble_context")):
        _delay(monkeypatch, owner, name, lambda _result: 0.6 * IDLE_SECONDS)
    with caplog.at_level(logging.INFO, logger="agent.build_stage_clock"):
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    assert (prompt, len(attempts), warnings) == ("compacted", 1, [])
    [line] = [r.getMessage() for r in caplog.records if "PHASE=compression_stages" in r.getMessage()]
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
    assert "the gateway's own step 'condense' ran past the idle limit" in warning
    assert "no output from the summary model" not in warning
    assert "last=assemble" in caplog.text


def test_silence_around_the_summary_call_is_not_the_models(engine, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(engine, "_serialize_messages", lambda _messages: release.wait(10) and "text")
    try:
        _result, attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert len(attempts) == 1
    assert "own step 'prepare summary'" in warnings[0]


def _skips(caplog):
    return [r.getMessage() for r in caplog.records if "stall retry skipped" in r.getMessage()]


def test_silent_summary_call_blames_the_model_and_is_not_asked_again(engine, monkeypatch, caplog):
    """LCM does not read the route a retry pins, so the retry would ask the silent route again (t_5f4f39ef)."""
    release = threading.Event()
    asked = []
    _answer(monkeypatch, lambda prompt: asked.append(prompt) or release.wait(10))
    messages = _messages()
    try:
        (result, prompt), attempts, warnings = _compress(
            engine, messages, monkeypatch, (BACKUPS[0], DETERMINISTIC_SUMMARY_ROUTE))
        assert (len(asked), len(attempts)) == (1, 1)
    finally:
        release.set()
    assert result is messages and prompt == "kept"
    assert "no output from the summary model" in warnings[0]
    [skip] = _skips(caplog)
    assert "t_5f4f39ef" in skip and "engine=lcm" in skip and "stalled route=lane/summarizer" in skip


def test_lcm_asks_its_model_under_the_model_free_pin_too(engine, monkeypatch):
    """So the skipped retry loses no model-free summary. Once LCM honours this pin, the skip must let it through."""
    asked = []
    _answer(monkeypatch, asked.append)
    with pin_summary_route(dict(DETERMINISTIC_SUMMARY_ROUTE)):
        engine.compress(_messages(), current_tokens=190_000)
        assert asked and take_deterministic_summary_pin(), "LCM read the model-free pin"


def test_over_window_fail_open_still_gets_the_model_free_summary(engine, monkeypatch, caplog):
    """When LCM itself fails above the window, the built-in compressor stands in for it, and that one reads the pin."""
    release, asked = threading.Event(), []
    engine.context_length = 64_000
    monkeypatch.setattr(engine, "_compress_lossless", lambda *_a, **_kw: 1 / 0)
    monkeypatch.setattr("agent.context_compressor.call_llm", lambda **kw: asked.append(kw) or release.wait(10))
    messages = _messages(words=3_100)  # about the 190,000 tokens the request reports
    try:
        (result, prompt), attempts, warnings = _compress(
            engine, messages, monkeypatch, (BACKUPS[0], DETERMINISTIC_SUMMARY_ROUTE))
    finally:
        release.set()
    assert (len(asked), len(attempts), prompt, warnings) == (1, 2, "compacted", [])
    assert len(result) < len(messages) and not _skips(caplog)


def test_retry_that_got_its_summary_and_then_stalled_is_the_last_one(engine, monkeypatch):
    engine.reads_pinned_summary_route = True  # the retry loop's own rule, for an engine that is retried
    release = threading.Event()
    _silent_once(monkeypatch, release, lambda _prompt: True)
    monkeypatch.setattr(engine, "_maybe_condense", lambda **_kw: release.wait(10))
    try:
        _result, attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert len(attempts) == 2
    assert "own step 'condense'" in warnings[0]


def _silent_once(monkeypatch, release, is_silent):
    """Summaries answer at once, except the first call *is_silent* picks: it says nothing until *release*."""
    silent = []

    def before(prompt):
        if not silent and is_silent(prompt):
            silent.append(True)
            release.wait(10)

    _answer(monkeypatch, before)
    return silent


def test_silent_condensation_model_is_named_as_the_stall(engine, monkeypatch, caplog):
    for n in range(3):
        engine._dag.add_node(SummaryNode(session_id="s1", depth=0, summary=f"older {n}", token_count=5,
                                         source_token_count=50, source_ids=[], source_type="messages", created_at=1.0))
    release = threading.Event()
    silent = _silent_once(monkeypatch, release, lambda prompt: "arc-level outcomes" in prompt)
    try:
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert (silent, prompt, len(attempts)) == ([True], "kept", 1)
    assert "no output from the summary model" in warnings[0] and len(_skips(caplog)) == 1


def test_silent_model_in_a_later_leaf_pass_is_named_as_the_stall(engine, monkeypatch, caplog):
    engine._config.dynamic_leaf_chunk_enabled = True
    engine._config.dynamic_leaf_chunk_max = 1000
    engine.threshold_tokens = 1
    calls = []
    release = threading.Event()
    silent = _silent_once(monkeypatch, release, lambda prompt: calls.append(prompt) or len(calls) == 2)
    try:
        (_result, prompt), attempts, warnings = _compress(engine, _messages(), monkeypatch)
    finally:
        release.set()
    assert (silent, prompt, len(attempts)) == ([True], "kept", 1)
    assert "no output from the summary model" in warnings[0] and len(_skips(caplog)) == 1
