"""The insufficient-progress check compares like numbers (t_4fe02f89).

Before a pre-API compaction the pressure figure is usually ANCHORED (provider usage + delta);
right after it the anchor is gone and the figure is a ROUGH local estimate. Measured on the
c60 arm at a 300K window (scratch home, fake bridge): anchored 198,930 before, rough 197,993
after, so the compaction was judged useless and preflight was blocked for the rest of the turn,
although the rough estimate of the same request fell from 225,226 to 197,988 (-12%).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import agent.conversation_loop as conversation_loop
import agent.turn_preflight_gate as gate_mod

THRESHOLD = 195_000


@pytest.fixture(autouse=True)
def _stub_downstream(monkeypatch):
    monkeypatch.setattr(conversation_loop, "_ollama_context_limit_error", lambda *_a, **_k: None)
    monkeypatch.setattr(gate_mod, "run_preflight_compression", lambda _agent, v, **_k: v)


def _agent(*, anchored_now: bool, rough_now: int, basis=None):
    a = SimpleNamespace(
        context_compressor=SimpleNamespace(threshold_tokens=THRESHOLD),
        _request_pressure_anchored=anchored_now,
        _request_pressure_rough=rough_now,
    )
    if basis is not None:
        a._last_preflight_basis = basis
    return a


def _blocked(agent, *, last: int, now: int) -> bool:
    v = gate_mod.run_preflight_gate(
        agent, request_pressure_tokens=now, _moa_prepared_request=None,
        pending_moa_prepared_request=None, messages=[], system_message=None, user_message="",
        active_system_prompt=None, conversation_history=None, api_call_count=1,
        compression_attempts=1, max_compression_attempts=3, effective_task_id="t",
        final_response=None, failed=False, _turn_exit_reason=None,
        _compression_timeout_exhausted=False, _preflight_compression_blocked=False,
        _provider_overflow_recovery_pending=False, _last_preflight_pressure=last,
    )
    return v._preflight_compression_blocked


def test_measured_case_anchored_before_rough_after_does_not_block():
    a = _agent(anchored_now=False, rough_now=197_993, basis=(True, 225_226))
    assert not _blocked(a, last=198_930, now=197_993)


def test_real_noop_still_blocks():
    # Same estimator on both sides and under 5% cut: the compaction freed nothing.
    a = _agent(anchored_now=False, rough_now=224_000, basis=(True, 225_226))
    assert _blocked(a, last=198_930, now=224_000)


def test_rough_before_and_after_noop_blocks():
    a = _agent(anchored_now=False, rough_now=203_000, basis=(False, 204_000))
    assert _blocked(a, last=204_000, now=203_000)


def test_anchored_both_sides_compares_anchored_figures():
    # Rough figures would show progress; the anchored ones (like with like) do not.
    a = _agent(anchored_now=True, rough_now=150_000, basis=(True, 230_000))
    assert _blocked(a, last=200_000, now=199_000)
    a = _agent(anchored_now=True, rough_now=229_000, basis=(True, 230_000))
    assert not _blocked(a, last=210_000, now=196_000)


def test_under_threshold_after_never_blocks():
    a = _agent(anchored_now=False, rough_now=180_000, basis=(True, 181_000))
    assert not _blocked(a, last=190_000, now=180_000)
