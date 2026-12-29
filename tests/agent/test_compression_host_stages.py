"""The host's own work around the summary restarts the idle limit, is timed, and is what a timeout names.

2026-12-28: stack samples of slow compactions stood in the memory hand-offs and in the system prompt rebuild. None of
them told the watchdog, so a slow hand-off before the summary was reported as a silent summary model and retried.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import math
import re
import threading
from types import SimpleNamespace

import pytest

from agent import build_stage_clock, conversation_compression as cc
from agent.compression_facade import _CommitFenceRegistration, _run_under_progress_timeout
from agent.context_compressor import take_deterministic_summary_pin
from agent.conversation_compression_deadline import HostStages
from tests.agent.test_compression_stall_interrupt import _build_agent, _messages
from tests.module_clock import ModuleClock

IDLE_SECONDS = 1.0


class HostClock(ModuleClock):
    """The watchdog's time. Only ``advance`` moves it, and the host's waits for the worker end on it, so a slow runner
    uses up no limit. A run that is stuck ends at the suite's wall-clock cap per test."""

    def __init__(self):
        super().__init__(1000.0)
        self._changed = threading.Condition()
        self._host_waits_until = math.inf  # no host is running

    def perf_counter(self):
        return self.now

    @contextlib.contextmanager
    def host(self):
        self._host_waits_until = 0.0
        try:
            yield
        finally:
            with self._changed:
                self._host_waits_until = math.inf
                self._changed.notify_all()

    def advance(self, seconds):
        """The worker's step took *seconds*. Returns once the host has acted on every limit that passed."""
        with self._changed:
            self.now += seconds
            self._changed.notify_all()
            self._changed.wait_for(lambda: self._host_waits_until > self.now)

    def submit(self, executor, *args):
        future = executor.submit(*args)
        future.add_done_callback(self._wake)
        return _ClockedFuture(future, self)

    def _wake(self, _future):
        with self._changed:
            self._changed.notify_all()

    def wait_for(self, future, timeout):
        with self._changed:
            self._host_waits_until = end = self.now + timeout
            self._changed.notify_all()
            self._changed.wait_for(lambda: future.done() or self.now >= end)
            self._host_waits_until = 0.0
        return future.done()


class _ClockedFuture:
    def __init__(self, future, clock):
        self._future, self._clock = future, clock

    def __getattr__(self, name):
        return getattr(self._future, name)

    def result(self, timeout=None):
        if timeout is not None and not self._clock.wait_for(self._future, timeout):
            raise concurrent.futures.TimeoutError
        return self._future.result()


@pytest.fixture
def clock(monkeypatch):
    clock, pool = HostClock(), cc._get_compress_timeout_executor
    monkeypatch.setattr(cc, "time", clock)
    monkeypatch.setattr(build_stage_clock, "time", clock)
    monkeypatch.setattr(cc, "_get_compress_timeout_executor",
                        lambda: SimpleNamespace(submit=lambda *args: clock.submit(pool(), *args)))
    return clock


@pytest.fixture
def agent(tmp_path, monkeypatch, clock):
    _db, agent = _build_agent(tmp_path, "HOST_STAGES")
    monkeypatch.setattr(cc, "resolve_compression_fallback_route",
                        lambda: {"label": "backup", "model": "backup", "timeout": IDLE_SECONDS})
    agent.context_compressor.compress = lambda messages, **_kw: [
        {"role": "user", "content": "[CONTEXT COMPACTION] summary"}, {"role": "assistant", "content": "tail"}]
    agent.warnings = []
    monkeypatch.setattr(agent, "_emit_warning", agent.warnings.append)
    return agent


def _compress(agent, clock, approx_tokens=50_000):
    attempts = []

    def run(fence, target_messages, same_turn_fallback_recovery=False):
        attempts.append(fence)
        return cc.compress_context(agent, target_messages, "sys", approx_tokens=approx_tokens, commit_fence=fence,
                                   bypass_cooldown=same_turn_fallback_recovery)

    fence = cc.CompressionCommitFence()
    messages = _messages()
    with clock.host():
        result, _prompt = _run_under_progress_timeout(
            agent, run, messages, "sys", active_fence=fence, registration=_CommitFenceRegistration(fence),
            fence_registration_lock=threading.RLock(), idle_timeout=IDLE_SECONDS, total_ceiling=60.0,
            approx_tokens=approx_tokens,
        )
    return result, attempts


def _slow(monkeypatch, clock, owner, name, seconds):
    original = getattr(owner, name)

    def slow(*args, **kwargs):
        clock.advance(seconds)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, slow)


def test_slow_host_steps_commit_and_are_timed(agent, clock, monkeypatch, caplog):
    slow = 0.6 * IDLE_SECONDS
    _slow(monkeypatch, clock, cc, "_pre_compress_memory_context", slow)
    _slow(monkeypatch, clock, agent.context_compressor, "compress", slow)
    _slow(monkeypatch, clock, cc, "_rebuild_system_prompt_at_boundary", slow)
    _slow(monkeypatch, clock, agent, "commit_memory_session", slow)
    with caplog.at_level(logging.INFO, logger="agent.build_stage_clock"):
        result, attempts = _compress(agent, clock)
    assert (len(result), len(attempts), agent.warnings) == (2, 1, [])
    [line] = [r.getMessage() for r in caplog.records if "PHASE=compression_stages" in r.getMessage()]
    wall = {name: int(ms) for name, ms in re.findall(r"([a-z -]+):wall=(\d+),cpu=\d+", line)}
    for stage in ("memory hand-off before the summary", "engine", "system prompt rebuild", "commit memory hand-off"):
        assert wall[stage] == 600, line


def test_stall_before_the_summary_was_asked_for_does_not_blame_or_retry_a_model(agent, clock, monkeypatch):
    _slow(monkeypatch, clock, cc, "_pre_compress_memory_context", 1.3 * IDLE_SECONDS)
    result, attempts = _compress(agent, clock)
    assert len(result) == len(_messages())
    assert len(attempts) == 1
    [warning] = agent.warnings
    assert "own step 'memory hand-off before the summary'" in warning


def test_over_window_request_still_gets_the_model_free_summary_after_a_timeout_in_local_work(agent, clock, monkeypatch):
    """The ceiling can pass while the gateway checks a finished summary. No model is asked again, but a request that
    does not fit the window cannot go out uncompressed either."""
    agent.context_compressor.context_length = 64_000
    compress, reject = agent.context_compressor.compress, cc._candidate_rejected
    model_free = []

    def compress_noting_the_route(messages, **kwargs):
        model_free.append(take_deterministic_summary_pin())
        return compress(messages, **kwargs)

    def first_check_outlasts_the_ceiling(*args, **kwargs):
        if len(model_free) == 1:
            clock.advance(1.3 * IDLE_SECONDS)
        return reject(*args, **kwargs)

    agent.context_compressor.compress = compress_noting_the_route
    monkeypatch.setattr(cc, "_candidate_rejected", first_check_outlasts_the_ceiling)
    result, _attempts = _compress(agent, clock, approx_tokens=70_000)
    assert model_free == [False, True], "the configured backup model was asked, or nothing was"
    assert (len(result), agent.warnings) == (2, [])


def test_attempt_that_raises_is_timed(agent, clock, monkeypatch, caplog):
    def failing(_messages, **_kwargs):
        raise RuntimeError("engine broke")

    agent.context_compressor.compress = failing
    _slow(monkeypatch, clock, cc, "_pre_compress_memory_context", 1.2)
    with caplog.at_level(logging.INFO, logger="agent.build_stage_clock"), pytest.raises(RuntimeError, match="engine broke"):
        cc.compress_context(agent, _messages(), "sys", approx_tokens=50_000)
    [line] = [r.getMessage() for r in caplog.records if "PHASE=compression_stages" in r.getMessage()]
    assert "memory hand-off before the summary:wall=" in line and "engine:wall=" in line


def test_retry_that_ends_without_a_summary_does_not_skip_the_next_route(clock, monkeypatch):
    monkeypatch.setattr(cc, "_stall_retry_routes",
                        lambda _escalate: [{"label": name, "model": name, "timeout": IDLE_SECONDS} for name in ("b1", "b2")])
    messages, summary = _messages(), [{"role": "user", "content": "summary"}]
    fences = []

    def worker(fence):
        fences.append(fence)
        if len(fences) == 1:
            clock.advance(1.3 * IDLE_SECONDS)
        fence.touch_local_progress("commit preparation")
        return (messages if len(fences) < 3 else summary), "prompt"

    with clock.host():
        result, _prompt = cc.run_compress_context_with_progress_timeout(
            worker=worker, messages=messages, system_prompt_fallback="kept",
            idle_timeout_seconds=IDLE_SECONDS, total_ceiling_seconds=60.0,
        )
    assert (len(fences), result) == (3, summary)


def test_attempt_waits_for_a_model_until_the_last_parallel_summary_call_returns():
    fence = cc.CompressionCommitFence()
    stages = HostStages(fence)
    stages.enter("prepare summary")
    first, second = stages.waiting_for_model(), stages.waiting_for_model()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    assert fence.local_step == "", "a call that is still silent was taken for the gateway's own work"
    second.__exit__(None, None, None)
    assert fence.local_step == "prepare summary"
