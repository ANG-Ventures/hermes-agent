"""After a provider overflow, a rebuilt request the raw estimate holds back is compacted again.

The forced preflight tests the RAW estimate against the threshold, the compaction gate the
skew-calibrated one. When only the raw figure was over, no pass ran and the turn ended
"compression exhausted" with attempts left (measured: raw 12,508 over a 12,000 threshold after
one of three passes)."""
from types import SimpleNamespace

import pytest

import agent.turn_preflight as preflight
import agent.turn_preflight_gate as gate_mod

THRESHOLD = 12_000


class _Compacted(Exception):
    pass


def _run(monkeypatch, *, overflow_pending: bool):
    monkeypatch.setattr("agent.conversation_loop._ollama_context_limit_error", lambda *_a, **_k: None)
    monkeypatch.setattr("agent.conversation_loop._maybe_grow_local_window", lambda *_a, **_k: None)
    monkeypatch.setattr(preflight, "ensure_compression_feasibility_checked", lambda *_a, **_k: None)
    # The calibrated verdict: the rebuilt request fits.
    monkeypatch.setattr(preflight, "_should_compress_request", lambda *_a, **_k: False)
    monkeypatch.setattr(preflight, "_trigger_compare_tokens_for", lambda *_a, **_k: 8_700)

    def compact(*_a, **_k):
        raise _Compacted

    agent = SimpleNamespace(
        compression_enabled=True, model="m", _compress_context=compact, _emit_status=lambda *_a: None,
        context_compressor=SimpleNamespace(
            threshold_tokens=THRESHOLD, context_length=64_000, should_compress=lambda t: t >= THRESHOLD),
    )
    return gate_mod.run_preflight_gate(
        agent, request_pressure_tokens=12_508, _moa_prepared_request=None,
        pending_moa_prepared_request=None, messages=[{"role": "user", "content": "a"}] * 7,
        system_message=None, user_message="", active_system_prompt=None, conversation_history=None,
        api_call_count=1, compression_attempts=1, max_compression_attempts=3, effective_task_id="t",
        final_response=None, failed=False, _turn_exit_reason=None, _compression_timeout_exhausted=False,
        _preflight_compression_blocked=False, _provider_overflow_recovery_pending=overflow_pending,
        _last_preflight_pressure=None,
    )


def test_overflow_recovery_compacts_again_while_attempts_remain(monkeypatch):
    with pytest.raises(_Compacted):
        _run(monkeypatch, overflow_pending=True)


def test_without_an_overflow_the_calibrated_verdict_stands(monkeypatch):
    assert _run(monkeypatch, overflow_pending=False).action == "fallthrough"
