"""PR-B: a person's unread mid-turn steer is held on /stop and on a busy /queue run, and counted when
/new or /reset drops it (owner's ruling, Discord 1578843603524919358; card t_1eb0a176).

Table-driven: each behaviour row runs under every busy mode and every release mode. Every cell drives
the real GatewayRunner turn loop (``_run_agent``), the real ``_interrupt_and_clear_session``, the real
busy steer resolver and the real queue_mgmt hold, release and reset functions. The agent is a stub
whose steer buffer is the real ``InterruptControlMixin`` (steer, drain, drain-and-close, open), with
the gateway's provenance wrapper installed by the real steer path. Its exits model the two agent
exits that meet an unread steer: the finalizer's drain-and-close handoff (``result["pending_steer"]``)
and the abort path's buffer wipe (``clear_interrupt(hard_cancel=True)``).

Every cell checks the bar: each person item that enters runs exactly once, or sits in held exactly
once, or is counted in the reset note; and a person's own items keep arrival order.

Busy modes set how the person's OTHER traffic (items A and C around the steer X) arrives while the
turn runs: ``steer`` through the real busy steer resolver (it steers into the same buffer, or queues
behind a queued person item), ``queue`` through ``/queue``. An ``interrupt`` mode is not a third column:
the rig could only make its slot write, which is the ``queue`` shape, and the real interrupt-mode handler
is not driven, so the column was collapsed (independent read F3). Release modes are
``display.queue_release_mode`` per_item and merged.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import sys
import threading
from pathlib import Path

import pytest

from agent.interrupt_control import InterruptControlMixin
from gateway import queue_mgmt as qm
from tests.gateway.test_queue_release_real_adapter import KEY, _msg, _Rig, _source, _wait

BUSY_MODES = ("steer", "queue")
RELEASE_MODES = ("per_item", "merged")
TOKENS = ("alpha", "xsteer", "charlie", "yankee")


def _abort_wipe(agent):
    """The buffer wipe ``clear_interrupt(hard_cancel=True)`` does on the abort path, through the
    gateway's wipe sink when the provenance wrapper installed one (agent/interrupt_control.py)."""
    def wipe():
        with agent._pending_steer_lock:
            agent._pending_steer = None
    sink = getattr(agent, "_steer_wipe_sink", None)
    sink(wipe) if callable(sink) else wipe()


def _steer_rig(monkeypatch, tmp_path, release_mode, *, completes=False, abort=False):
    rig = _Rig(monkeypatch, tmp_path)
    rig.gates = {"ping": threading.Event()}
    if completes:
        rig.gate_completes.add("ping")
    rig.runner._queue_release_mode = release_mode
    del rig.runner._interrupt_and_clear_session   # the real one, not the rig's stand-in
    base = sys.modules["run_agent"].AIAgent

    class SteerAgent(base, InterruptControlMixin):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._pending_steer = None
            self._pending_steer_lock = threading.Lock()
            self._steer_closed = False
            self.session_id = "sess-i14"

        def interrupt(self, *args, **kwargs):
            self._interrupt_requested = True
            for gate in rig.gates.values():
                gate.set()

        hard_interrupt = interrupt

        def run_conversation(self, message, *args, **kwargs):
            self._open_steer()
            out = base.run_conversation(self, message, *args, **kwargs)
            if abort and out.get("interrupted"):
                _abort_wipe(self)
                return out
            leftover = self._drain_pending_steer_and_close()   # the finalizer's handoff
            return {**out, "pending_steer": leftover} if leftover else out

    monkeypatch.setattr(sys.modules["run_agent"], "AIAgent", SteerAgent)
    return rig


def _agent(rig):
    return rig.runner._session_state(KEY).turn.agent


async def _steer(rig, text):
    """A plain message in steer mode, through the real resolver; queued when not steered."""
    event = _msg(text)
    outcome = await rig.runner._resolve_busy_steer_or_redirect(event, KEY, "steer", _agent(rig))
    if not outcome.steered and not outcome.redirected:
        rig.runner._queue_or_replace_pending_event(KEY, event)
    return outcome.steered


async def _other(rig, text, mode):
    if mode == "steer":
        await _steer(rig, text)
    else:
        await rig.adapter.handle_message(_msg(f"/queue {text}"))


def _held_tokens(rig):
    out = []
    for event in qm.held_list(rig.runner, KEY) or ():
        text = event.text or ""
        out.extend(sorted((t for t in TOKENS if t in text), key=text.index))
    return out


def _ran_tokens(rig):
    out = []
    for call in rig.calls:
        out.extend(sorted((t for t in TOKENS if t in call), key=call.index))
    return out


def _reset_count(suffix):
    digits = "".join(ch if ch.isdigit() else " " for ch in suffix).split()
    return int(digits[0]) if digits else 0


async def _start(rig):
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    for _ in range(200):
        if _agent(rig) is not None and hasattr(_agent(rig), "_pending_steer"):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the turn's agent never became visible")


async def _around_steer(rig, mode, steer_text="xsteer"):
    """The steer X (steered: nothing is queued yet), then A and C. In steer mode A and C steer into the
    same buffer; otherwise they queue behind it. Returns the tokens in arrival order."""
    assert await _steer(rig, steer_text)
    await _other(rig, "alpha", mode)
    await _other(rig, "charlie", mode)
    return ["xsteer", "alpha", "charlie"]


async def _stop(rig):
    await rig.adapter.handle_message(_msg("/stop"))


async def _release(rig, expect):
    await rig.settle(expect=len(rig.calls))
    await asyncio.sleep(0.1)
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=expect)
    await asyncio.sleep(0.2)


def _cell(fn):
    fn = pytest.mark.parametrize("release_mode", RELEASE_MODES)(fn)
    fn = pytest.mark.parametrize("busy_mode", BUSY_MODES)(fn)
    return pytest.mark.asyncio(fn)


def _expected_calls(busy_mode, release_mode, n_items):
    """Turns the released items take: one per item, or one merged turn; one when all steered."""
    if busy_mode == "steer" or release_mode == "merged":
        return 1
    return n_items


# ------------------------------------------------------------------ rows PR-B changes (held)

@_cell
async def test_row01_stop_normal_exit_holds_the_unread_steer_at_its_place(monkeypatch, tmp_path, busy_mode,
                                                                            release_mode):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    await _stop(rig)
    await rig.settle(expect=1)
    assert _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order and rig.calls[0] == "ping"


@_cell
async def test_row01a_stop_abort_exit_holds_the_unread_steer(monkeypatch, tmp_path, busy_mode, release_mode):
    """The abort path wipes the buffer: the take precedes the interrupt, so the wipe finds it empty."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, abort=True)
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    await _stop(rig)
    await rig.settle(expect=1)
    assert _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order


@_cell
async def test_rowRk_bypass_producer_steer_is_held_as_a_person_item(monkeypatch, tmp_path, busy_mode,
                                                                     release_mode):
    """R-k: a producer that bypasses steer_with_provenance (recorded human by the wrapper)."""
    from gateway.run_busy import _provenance_lock
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    _provenance_lock(_agent(rig))
    assert _agent(rig).steer("xsteer")
    await _other(rig, "alpha", busy_mode)
    await _stop(rig)
    await rig.settle(expect=1)
    assert "xsteer" in _held_tokens(rig)
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 2))
    assert _ran_tokens(rig).count("xsteer") == 1


def _tts_gate(rig):
    """Hold the turn at the streaming-TTS finalize await: after the finalizer handed R back, before the
    stale check (run_turn.py, ``_run_agent`` right after ``_run_agent_await_turn_worker``)."""
    tts_in, tts_gate = asyncio.Event(), asyncio.Event()

    async def tts(turn_ctx, adapter):
        tts_in.set()
        await tts_gate.wait()

    rig.runner._run_agent_finalize_streaming_tts = tts
    return tts_in, tts_gate


async def _held_eventually(rig, token, tries=300):
    for _ in range(tries):
        if token in _held_tokens(rig):
            return
        await asyncio.sleep(0.01)


@_cell
async def test_row02a_stop_after_the_finalizer_holds_r_when_the_turn_reaches_the_stale_check(
        monkeypatch, tmp_path, busy_mode, release_mode):
    """Row 2 (the stale-skip HOLD branch, rows 8 and 24 share it): the finalizer handed X back (R) and the
    turn waits at the TTS finalize await. A chat /stop bumps the generation, then the turn resumes inside
    /stop's own awaits (the marker write), before the adapter cancels the turn's task after the /stop
    reply, and reaches the stale check under the stopped generation."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = _tts_gate(rig)

    async def marker(session_key, **_kw):
        tts_gate.set()   # the turn resumes here: after the bump, before the adapter's cancel
        await _held_eventually(rig, "xsteer")
        return None

    rig.runner._mark_user_stopped_staged = marker
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping"]
    assert _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order


@pytest.mark.parametrize("evicted", (False, True))
@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_row24_a_stopped_turn_at_its_stale_check_holds_the_leftover_also_when_evicted(
        monkeypatch, tmp_path, release_mode, evicted):
    """Row 24 (spec O9) and the stale-check hold cell (independent read 2, P3-5): the agent holds X in a
    local when a person's /stop takes (empty buffer, no R yet) and no task cancel follows (a /stop routed
    straight to _interrupt_and_clear_session, as a sibling-scope /stop is). The agent puts X back, the
    finalizer hands it back and the turn reaches its stale check. Evicted after that /stop as well, the turn
    was still stopped by a person: held once, then run once."""
    from agent.agent_runtime_helpers import _requeue_pending_steer
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    agent, turn_gate = _agent(rig), rig.gates["ping"]
    rig.gates = {}   # the agent thread keeps running through the interrupt until it puts X back
    text = agent._drain_pending_steer()
    await rig.runner._interrupt_and_clear_session(KEY, _source(), interrupt_reason="stop",
                                                  invalidation_reason="stop_command")
    if evicted:
        rig.runner._invalidate_session_run_generation(KEY, reason="reaped_session_eviction")
    _requeue_pending_steer(agent, text)
    turn_gate.set()
    await rig.settle(expect=1)
    await _held_eventually(rig, "xsteer")
    assert rig.calls == ["ping"] and _held_tokens(rig) == ["xsteer"]
    await _release(rig, 2)
    assert _ran_tokens(rig) == ["xsteer"] and not _held_tokens(rig)


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_row24b_a_turn_invalidated_only_by_eviction_drops_the_stale_leftover_as_main(monkeypatch, tmp_path,
                                                                                          release_mode):
    """Prism 514a6f584439: a running-agent eviction invalidates the generation (no person /stop, no take,
    no task cancel) while R waits at the TTS finalize await. ea07 drops R at the stale skip; so does PR-B."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = _tts_gate(rig)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    rig.runner._invalidate_session_run_generation(KEY, reason="reaped_session_eviction")
    tts_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"] and not _held_tokens(rig)
    await _release(rig, 1)
    assert "xsteer" not in _ran_tokens(rig)


@_cell
async def test_row02_stop_after_the_finalizer_published_holds_the_stale_leftover(monkeypatch, tmp_path,
                                                                                  busy_mode, release_mode):
    """The finalizer handed X back (R); /stop lands during the TTS finalize await before the stale check,
    and the turn is still at that await when the adapter cancels its task after the /stop reply. /stop's
    take claims R from the turn's result (F1), so the cancel cannot lose it."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = asyncio.Event(), asyncio.Event()

    async def tts(turn_ctx, adapter):
        tts_in.set()
        await tts_gate.wait()

    rig.runner._run_agent_finalize_streaming_tts = tts
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    await _stop(rig)
    tts_gate.set()
    await rig.settle(expect=1)
    for _ in range(300):   # the stopped turn keeps draining after /stop released the slot
        if _held_tokens(rig) == order:
            break
        await asyncio.sleep(0.01)
    assert rig.calls == ["ping"]
    assert _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order


@_cell
async def test_row03_stop_during_reply_delivery_with_nothing_queued_holds_the_leftover(monkeypatch, tmp_path,
                                                                                       busy_mode, release_mode):
    """Q empty at turn end: the leftover is one event, popped into the in-flight mark; /stop reclaims it."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await _stop(rig)
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held_tokens(rig) == ["xsteer"]
    await _release(rig, 2)
    assert _ran_tokens(rig) == ["xsteer"]


@_cell
async def test_row10_busy_queue_run_holds_then_releases_the_unread_steer_in_order(monkeypatch, tmp_path,
                                                                                  busy_mode, release_mode):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=1 + _expected_calls(busy_mode, release_mode, 3))
    await asyncio.sleep(0.3)
    assert _ran_tokens(rig) == order and not _held_tokens(rig)


@_cell
async def test_rowRb_steer_during_stop_awaits_is_queued_and_held_behind_the_taken_steer(monkeypatch, tmp_path,
                                                                                        busy_mode, release_mode):
    """R-b: a plain message arriving while /stop awaits its marker write. Steering into the stopped
    agent is closed by the take, so it queues and the arrival hold keeps it behind X."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    marker_in, marker_gate = asyncio.Event(), asyncio.Event()

    async def marker(session_key, **_kw):
        marker_in.set()
        await marker_gate.wait()
        return None

    rig.runner._mark_user_stopped_staged = marker
    await _start(rig)
    assert await _steer(rig, "xsteer")
    await _other(rig, "alpha", busy_mode)
    stop = asyncio.ensure_future(_stop(rig))
    await asyncio.wait_for(marker_in.wait(), 5)
    await _steer(rig, "yankee")
    marker_gate.set()
    await stop
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert _held_tokens(rig) == ["xsteer", "alpha", "yankee"]
    await _release(rig, 1 + (1 if release_mode == "merged" else (2 if busy_mode == "steer" else 3)))
    assert _ran_tokens(rig) == ["xsteer", "alpha", "yankee"]


# ------------------------------------------------------------------ rows PR-B changes (dropped and counted)

async def _reset(rig):
    """Busy /new: the real interrupt, then the reset handler's two queue_mgmt calls around its clear."""
    await rig.runner._interrupt_and_clear_session(KEY, _source(), interrupt_reason="reset",
                                                  invalidation_reason="new_command")
    qm.before_scope_clear(rig.runner, KEY, "session_reset")
    for store in (rig.runner._session_state(KEY).conversation.queued_events,
                  rig.runner._session_state(KEY).conversation.held_queue):
        del store[:]   # the clear itself


@_cell
async def test_row12_busy_new_drops_the_unread_steer_and_counts_it(monkeypatch, tmp_path, busy_mode,
                                                                   release_mode):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    await _around_steer(rig, busy_mode)
    await _reset(rig)
    suffix = qm.take_reset_drop_suffix(rig.runner, KEY)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    ran = _ran_tokens(rig)
    assert "xsteer" not in ran   # the unread steer is dropped with the conversation, never run in it
    # each item ran once or is counted: a queued item can still start in the stopped turn's tail window
    assert len(ran) == len(set(ran)) and len(ran) + _reset_count(suffix) == (1 if busy_mode == "steer" else 3)


@_cell
async def test_rowRf_new_counts_a_late_leftover_while_the_reset_reply_is_pending(monkeypatch, tmp_path,
                                                                                 busy_mode, release_mode):
    """R-f / row 14a: the finished turn's R reaches the stale skip after the scope clear, before the
    reset reply takes its suffix (amendment 3)."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = asyncio.Event(), asyncio.Event()

    async def tts(turn_ctx, adapter):
        tts_in.set()
        await tts_gate.wait()

    rig.runner._run_agent_finalize_streaming_tts = tts
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    await _reset(rig)
    tts_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    suffix = qm.take_reset_drop_suffix(rig.runner, KEY)
    assert rig.calls == ["ping"] and not _held_tokens(rig)
    assert _reset_count(suffix) == 1


# ------------------------------------------------------------------ rows that stay as main

@_cell
async def test_row14_late_leftover_after_the_reset_reply_is_not_run(monkeypatch, tmp_path, busy_mode,
                                                                    release_mode, caplog):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = asyncio.Event(), asyncio.Event()

    async def tts(turn_ctx, adapter):
        tts_in.set()
        await tts_gate.wait()

    rig.runner._run_agent_finalize_streaming_tts = tts
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    await _reset(rig)
    qm.take_reset_drop_suffix(rig.runner, KEY)
    tts_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping"] and not _held_tokens(rig)


@_cell
async def test_row19_turn_end_with_nothing_queued_runs_the_leftover_once(monkeypatch, tmp_path, busy_mode,
                                                                        release_mode):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls[0] == "ping" and _ran_tokens(rig) == ["xsteer"]


@_cell
async def test_row20_turn_end_with_items_queued_runs_the_leftover_at_its_place(monkeypatch, tmp_path,
                                                                              busy_mode, release_mode):
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    rig.gates["ping"].set()
    await rig.settle(expect=1 + (1 if busy_mode == "steer" else 3))
    await asyncio.sleep(0.2)
    assert _ran_tokens(rig) == order


@_cell
async def test_row27_a_leftover_naming_a_command_is_discarded_on_stop(monkeypatch, tmp_path, busy_mode,
                                                                      release_mode):
    from gateway.run_busy import _provenance_lock
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    _provenance_lock(_agent(rig))
    assert _agent(rig).steer("/stop xsteer")
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping"] and not _held_tokens(rig)


@_cell
async def test_row28_an_internal_leftover_is_not_held_on_stop(monkeypatch, tmp_path, busy_mode, release_mode):
    from gateway.run_busy import steer_with_provenance
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    agent = _agent(rig)
    assert steer_with_provenance(agent, agent.steer, "[wake] xsteer done", internal=True, event=None)
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping"] and not _held_tokens(rig)


@_cell
async def test_rowRc_a_raise_between_the_take_and_the_put_keeps_the_steer(monkeypatch, tmp_path, busy_mode,
                                                                          release_mode):
    """R-c (amendment 2): the generation invalidation raises after the take. X runs once or is held once."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    calls = {"n": 0}
    real = rig.runner._restore_pending_one_turn_model_override

    def boom(key):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected")
        return real(key)

    rig.runner._restore_pending_one_turn_model_override = boom
    await _start(rig)
    assert await _steer(rig, "xsteer")
    try:
        await rig.runner._busy_stop_command(_msg("/stop"), KEY, _source())
    except RuntimeError:
        pass
    rig.gates["ping"].set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    if "xsteer" in _held_tokens(rig):
        await _release(rig, len(rig.calls) + 1)
    assert _ran_tokens(rig) == ["xsteer"] and not _held_tokens(rig)


# ------------------------------------------------------------------ outside the matrix

def test_row5b_a_stale_clear_never_clears_a_successors_in_flight_item(monkeypatch, tmp_path):
    rig = _steer_rig(monkeypatch, tmp_path, "per_item")
    runner = rig.runner
    old = runner._begin_session_run_generation(KEY)
    runner._invalidate_session_run_generation(KEY, reason="stop_command")
    runner._begin_session_run_generation(KEY)
    successor_item = _msg("alpha")
    assert qm.mark_inflight(runner, KEY, successor_item) is not False
    qm.mark_inflight(runner, KEY, None, generation=old)
    assert runner._session_state(KEY).conversation.inflight_followup is successor_item


def test_rowT1_a_mark_over_a_foreign_person_item_holds_the_old_one_at_the_front(monkeypatch, tmp_path, caplog):
    rig = _steer_rig(monkeypatch, tmp_path, "per_item")
    runner = rig.runner
    gen = runner._begin_session_run_generation(KEY)
    runner._session_state(KEY).conversation.held_queue.append(_msg("charlie"))
    first, second = _msg("alpha"), _msg("xsteer")
    qm.mark_inflight(runner, KEY, first, generation=gen)
    with caplog.at_level(logging.ERROR, logger="gateway.queue_mgmt"):
        qm.mark_inflight(runner, KEY, second, generation=gen)
    assert any("invariant_violation" in r.getMessage() for r in caplog.records)
    assert [e.text for e in runner._session_state(KEY).conversation.held_queue] == ["alpha", "charlie"]
    assert runner._session_state(KEY).conversation.inflight_followup is second


def test_rowI4_only_queue_mgmt_assigns_the_inflight_mark():
    root = Path(__file__).resolve().parents[2] / "gateway"
    writers = []
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = node.targets if isinstance(node, ast.Assign) else (
                [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == "inflight_followup":
                    writers.append(path.name)
    assert writers and set(writers) == {"queue_mgmt.py"}


# ------------------------------------------------------------------ independent-read rows (evidence pass)

def _bar(rig, token, counted=0):
    """Exactly once: ran once, or held once, or counted once; never two of them."""
    return _ran_tokens(rig).count(token) + _held_tokens(rig).count(token) + counted


@pytest.mark.parametrize("gate_at", ("prompt_pins", "send_typing", "processing_hook"))
@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowRh_stop_at_a_followup_start_await_holds_the_leftover(monkeypatch, tmp_path, release_mode,
                                                                        gate_at):
    """R-h: Q empty at turn end, so X becomes one event popped into the in-flight mark and the follow-up
    starts; a chat /stop (with the adapter's task cancel) lands at one of the follow-up's start awaits
    (_persist_prompt_pins, send_typing, the on_processing_start hook). X is held once, never run."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    entered, gate = asyncio.Event(), asyncio.Event()

    async def blocker(*_a, **_k):
        if rig.runner._session_state(KEY).conversation.inflight_followup is not None and not gate.is_set():
            entered.set()
            await gate.wait()

    if gate_at == "prompt_pins":
        rig.runner._persist_prompt_pins = blocker
    elif gate_at == "send_typing":
        rig.adapter.send_typing = blocker
    else:
        monkeypatch.setattr("gateway.run_turn_followup_ack._followup_processing_hooks_apply", lambda a, e: True)
        rig.adapter._run_processing_hook = blocker
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(entered.wait(), 5)
    await _stop(rig)
    gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"] and _held_tokens(rig) == ["xsteer"]
    await _release(rig, 2)
    assert _ran_tokens(rig) == ["xsteer"] and not _held_tokens(rig)


@pytest.mark.parametrize("adapter_cancel", (False, True))
@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowRe_busy_new_during_first_reply_delivery_never_runs_the_leftover(monkeypatch, tmp_path,
                                                                                 release_mode, adapter_cancel,
                                                                                 caplog):
    """R-e: X (Q empty) is the in-flight follow-up while the first reply is delivered; a busy /new lands.
    X is never run in the new conversation and never held into it; it is counted in the reset reply (or,
    after the reply was taken and the adapter cancelled the task, dropped with WARNING reset_drop_uncounted)."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    suffix = None
    with caplog.at_level(logging.WARNING):
        await _reset(rig)
        if adapter_cancel:   # as _dispatch_active_session_command: the reply (with its suffix), then the cancel
            suffix = qm.take_reset_drop_suffix(rig.runner, KEY)
            await rig.adapter.cancel_session_processing(KEY, release_guard=False, discard_pending=False)
        rig.adapter.send_gate.set()
        await rig.settle(expect=1)
        await asyncio.sleep(0.3)
        if suffix is None:
            suffix = qm.take_reset_drop_suffix(rig.runner, KEY)
    assert "xsteer" not in _ran_tokens(rig) and "xsteer" not in _held_tokens(rig)
    uncounted = any("reset_drop_uncounted" in r.getMessage() for r in caplog.records)
    assert _reset_count(suffix) == 1 or (adapter_cancel and uncounted), (suffix, uncounted)


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowRd_a_reclaimed_item_keeps_arrival_order_behind_an_older_held_item(monkeypatch, tmp_path,
                                                                                   release_mode):
    """R-d: H already holds A (older), the turn ends with X unread and nothing queued, and a chat /stop lands
    during the first reply's delivery. A and X each end held once, A before X, and run once in that order."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    rig.runner._session_state(KEY).conversation.held_queue.append(_msg("alpha"))
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await _stop(rig)
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert _bar(rig, "alpha") == 1 and _bar(rig, "xsteer") == 1
    assert rig.calls == ["ping"] and _held_tokens(rig) == ["alpha", "xsteer"]
    await _release(rig, 1 + (1 if release_mode == "merged" else 2))
    assert _ran_tokens(rig) == ["alpha", "xsteer"]


@_cell
async def test_rowRj_stop_releases_queue_still_holds_while_stop_pauses_then_runs_once(monkeypatch, tmp_path,
                                                                                    busy_mode, release_mode):
    """R-j: display.stop_releases_queue=True. A chat /stop also pauses automatic work, and
    queue_mgmt.stop_reply_suffix restages only when not paused (as on main), so the setting does not release
    at /stop: the taken X is held at its place with A and C, nothing runs, and /queue run releases each
    once in order. (First run of this row expected X to run right after /stop: 6/6 red at head with
    ran == []; that expectation was wrong, not the code.)"""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    rig.runner._stop_releases_queue = True
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"] and _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order and not _held_tokens(rig)


@pytest.mark.xfail(strict=True, reason=(
    "GAP, same on ea07f043 (2 of 2 red there with the same (['ping'], []) result): the take finds the buffer "
    "empty and the turn's result has no R yet (the agent holds X in a local), so neither of the two claim "
    "points sees X; the adapter cancels the turn's task after the /stop reply, and the X the agent puts back "
    "is drained by the finalizer into a result nobody reads. Two windows have this shape, both thread time: "
    "(1) the tool-batch drain until _requeue_pending_steer puts X back; (2) the finalizer tail, from "
    "_drain_pending_steer_and_close (agent/turn_finalizer.py) through the external-memory sync and the "
    "background-review tail until run_turn_runner publishes the result (ctx.result_holder[0] = result). "
    "Closing it needs a reader after the cancel (e.g. a done-callback on the worker future): machinery "
    "beyond PR-B's one claim marker."))
@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowRa_a_stop_between_the_agents_drain_and_its_put_back(monkeypatch, tmp_path, release_mode):
    """R-a: the agent drained X for a tool batch (agent_runtime_helpers.apply_pending_steer_to_tool_results)
    and puts it back (_requeue_pending_steer) after a chat /stop took an empty buffer; normal exit. Bar: X is
    held once or run once."""
    from agent.agent_runtime_helpers import _requeue_pending_steer
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    agent, turn_gate = _agent(rig), rig.gates["ping"]
    rig.gates = {}   # the agent thread keeps running through the interrupt until it puts X back
    text = agent._drain_pending_steer()
    assert text and "xsteer" in text
    await _stop(rig)
    _requeue_pending_steer(agent, text)
    turn_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.5)
    assert _bar(rig, "xsteer") == 1, (rig.calls, _held_tokens(rig))


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_row06_a_sibling_stop_holds_the_leftover_under_the_stopped_turns_source(monkeypatch, tmp_path,
                                                                                      release_mode):
    """Row 6 (M14): a chat-scope /stop sent from another person's source; the held X carries the STOPPED
    turn's source (its session key and sender), never the caller's."""
    from gateway.config import Platform
    from gateway.session import SessionSource, build_session_key
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    caller = SessionSource(platform=Platform.TELEGRAM, chat_id="314", chat_type="dm", user_id="u2")
    await rig.runner._interrupt_and_clear_session(KEY, caller, interrupt_reason="stop",
                                                  invalidation_reason="stop_command_chat_scope")
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    held = [e for e in qm.held_list(rig.runner, KEY) or () if "xsteer" in (e.text or "")]
    assert len(held) == 1
    assert held[0].source.user_id == "u1" and build_session_key(held[0].source) == KEY


def test_rowRl_the_api_server_stop_stays_as_main():
    """R-l (control, structural): the API-server stop interrupts its agent directly; it does not route
    through _interrupt_and_clear_session, so PR-B's take and hold never run there."""
    root = Path(__file__).resolve().parents[2] / "gateway" / "platforms"
    files = sorted(root.glob("api_server*.py"))
    assert files
    srcs = {p.name: p.read_text(encoding="utf-8") for p in files}
    for name, src in srcs.items():
        for symbol in ("_interrupt_and_clear_session", "take_unread_person_steer", "hold_leftover_steer"):
            assert symbol not in src, (name, symbol)
    assert any(".interrupt(" in src for src in srcs.values())


# ------------------------------------------------------------------ fixes after the independent read

@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowF2_an_old_turns_leftover_is_not_held_after_a_newer_turn_started(monkeypatch, tmp_path,
                                                                                  release_mode):
    """F2: T1's R waits at the TTS await when T1 is invalidated without a task cancel (an eviction that frees
    the slot); a newer turn T2 starts, takes the steer charlie and is stopped; then T1 reaches its stale
    check. ea07 drops T1's R. Holding it would run the older xsteer after the newer charlie."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = _tts_gate(rig)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    rig.runner._invalidate_session_run_generation(KEY, reason="reaped_session_eviction")
    rig.runner._release_running_agent_state(KEY)
    rig.gates["alpha"] = threading.Event()
    rig.adapter._start_session_processing(_msg("alpha"), KEY)
    for _ in range(300):   # T2 runs: its agent is the slot's, past the pending sentinel
        a = _agent(rig)
        if "alpha" in rig.calls and a is not None and a is not _AGENT_PENDING_SENTINEL:
            break
        await asyncio.sleep(0.01)
    assert "alpha" in rig.calls, rig.calls
    assert await _steer(rig, "charlie")
    await rig.runner._interrupt_and_clear_session(KEY, _source(), interrupt_reason="stop",
                                                  invalidation_reason="stop_command")
    tts_gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.3)
    assert "xsteer" not in _ran_tokens(rig)
    assert _held_tokens(rig) == ["charlie"]


@_cell
async def test_row03b_turn_already_queued_the_leftover_then_stop_holds_it_once(monkeypatch, tmp_path,
                                                                                busy_mode, release_mode):
    """F1's guard: the turn passed its stale check and queued R (popped into the in-flight mark, A and C
    behind it) before a chat /stop during the first reply's delivery; /stop must not claim R from the turn's
    result a second time. Each item held once, in order, then run once."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await _start(rig)
    order = await _around_steer(rig, busy_mode)
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await _stop(rig)
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held_tokens(rig) == order
    await _release(rig, 1 + _expected_calls(busy_mode, release_mode, 3))
    assert _ran_tokens(rig) == order and not _held_tokens(rig)


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_rowF1c_a_cancel_between_the_hand_back_and_the_claim_never_holds_twice(monkeypatch, tmp_path,
                                                                                     release_mode):
    """F1: the finalizer handed X back (R) and the turn's task is cancelled before any claim (an adapter
    cancel with no /stop take); a /stop then arrives and the TTS await is released. X is never run and never
    held twice (held once if a claim still reaches the result, else lost as on ea07). Measured: the cancel
    unwinds the turn and clears the slot, so the /stop is idle and takes nothing; X is lost, as on ea07
    (independent read 2, P3-4). Pinned as that outcome."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    tts_in, tts_gate = _tts_gate(rig)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    rig.gates["ping"].set()
    await asyncio.wait_for(tts_in.wait(), 5)
    await rig.adapter.cancel_session_processing(KEY, release_guard=False, discard_pending=False)
    await _stop(rig)
    tts_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held_tokens(rig).count("xsteer") == 0   # lost as on ea07, never held twice


@pytest.mark.asyncio
async def test_rowF4_a_failed_new_leaves_no_count_for_the_next_reset(monkeypatch, tmp_path):
    """F4: a busy /new whose reset handler raises after the take counted X and the scope clear set the
    reset-pending flag. Both are cleared, so the next /new's note is exact (0 here), not one too many."""
    rig = _steer_rig(monkeypatch, tmp_path, "per_item")
    await _start(rig)
    assert await _steer(rig, "xsteer")

    def boom():
        raise RuntimeError("injected reset failure")

    monkeypatch.setattr("gateway.slash_commands._reset_process_scoped_tool_state", boom)
    with pytest.raises(Exception):
        await rig.runner._busy_new_command(_msg("/new"), KEY, _source())
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert KEY not in rig.runner.__dict__.get("_queue_reset_pending", set())
    qm.before_scope_clear(rig.runner, KEY, "session_reset")
    assert _reset_count(qm.take_reset_drop_suffix(rig.runner, KEY)) == 0


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_row5c_stop_during_voice_transcription_holds_the_note_at_the_front_once(monkeypatch, tmp_path,
                                                                                      release_mode):
    """F3 / C3 (run_turn.py, the drain's voice branch): a queued voice note is popped at turn end and its STT
    await is in progress when a chat /stop bumps the generation (the turn resumes inside /stop's marker
    await, before the adapter's cancel). The post-STT mark is refused, the note goes back to the head of
    held, and the stale drain returns nothing. Held once, then run once."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    stt_in, stt_gate = asyncio.Event(), asyncio.Event()
    rig.runner._pending_event_audio_paths = lambda e: ["/nonexistent/v.ogg"] if (e.text or "") == "yankee" else []

    async def stt(event, *_a, **_k):
        if not stt_gate.is_set():
            stt_in.set()
            await stt_gate.wait()
        return "yankee", []

    async def marker(session_key, **_kw):
        stt_gate.set()
        await _held_eventually(rig, "yankee")
        return None

    rig.runner._transcribe_and_echo_pending_voice = stt
    rig.runner._mark_user_stopped_staged = marker
    await _start(rig)
    rig.runner._queue_or_replace_pending_event(KEY, _msg("yankee"))
    rig.gates["ping"].set()
    await asyncio.wait_for(stt_in.wait(), 5)
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping"] and _held_tokens(rig) == ["yankee"]
    await _release(rig, 2)
    assert _ran_tokens(rig) == ["yankee"] and not _held_tokens(rig)


@pytest.mark.asyncio
async def test_rowA1_a_steer_after_the_take_never_reaches_the_stopped_agent(monkeypatch, tmp_path):
    """Amendment 1 (the take closes steering; mutation A1): a chat-scope /stop from another key leaves this
    key's slot without the stopping flag, so a plain message sent after it meets the stopped agent's own
    steer gate. It must be refused there (and queued), never buffered in the stopped agent, whose abort
    exit wipes the buffer."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    rig = _steer_rig(monkeypatch, tmp_path, "per_item", abort=True)
    await _start(rig)
    assert await _steer(rig, "xsteer")
    agent = _agent(rig)
    caller = SessionSource(platform=Platform.TELEGRAM, chat_id="314", chat_type="dm", user_id="u2")
    await rig.runner._interrupt_and_clear_session(KEY, caller, interrupt_reason="stop",
                                                  invalidation_reason="stop_command_chat_scope")
    outcome = await rig.runner._resolve_busy_steer_or_redirect(_msg("yankee"), KEY, "steer", agent)
    assert not outcome.steered
    assert "yankee" not in (getattr(agent, "_pending_steer", None) or "")


# ------------------------------------------------------------------ fixes after the automated review and read 2

# Unread steers that start with a slash word. A person steer reaches the agent behind the origin header
# (run_busy._steer_text_with_origin, applied by the busy steer path and by /steer), so the gateway does not read
# it as a command: held on /stop like any other steer, it later runs once as text and no command runs (main
# drops it). A steer stored without the header (a producer that calls agent.steer directly) is read as a
# command by MessageEvent.get_command, so the hold discards it as main drops it, and nothing dispatches it on release.
_SLASH_STEERS = ("/babysit xsteer", "/tmp xsteer", "/foo xsteer", "/new xsteer", "/new@bot xsteer",
                 "/queue run@bot xsteer")
_ORIGIN_HEADER = "Gateway message origin"


def _route_like_handle_message(rig, dispatched):
    """The rig handler routes by text prefix; run_inbound._handle_message routes by ``event.get_command()``
    (run_inbound.py, ``command = event.get_command()``). For every released item carrying the steer token this
    wrapper makes that same decision on the event text as it is at dispatch: a command is recorded and
    dispatched (it does not reach the agent); anything else runs as a turn, through the rest of the rig handler
    path."""
    inner, runner = rig.adapter._message_handler, rig.runner

    async def handler(event):
        if "xsteer" not in (event.text or ""):
            return await inner(event)
        command = event.get_command()
        if command:
            dispatched.append(command)
            return None
        event, _src, _internal = runner._hm_rescue_orphaned_fifo(event, _source(), False, KEY)
        if await qm.gate_stopped_event(runner, KEY, event, rig.adapter):
            return None
        generation = runner._begin_turn_run_generation(KEY)
        rig.turn_running += 1
        try:
            await runner._run_agent(message=event.text or "", context_prompt="", history=[], source=_source(),
                                    session_id="sess-i14", session_key=KEY, run_generation=generation)
        finally:
            rig.turn_running -= 1
        return None

    rig.adapter.set_message_handler(handler)


async def _slash_steer_then_stop(monkeypatch, tmp_path, release_mode, steer_text, *, person):
    """Busy turn; the unread steer (a person steer through the real steer path and header function, or a
    steer stored without the header); /queue alpha behind it; /stop. Returns the rig and the dispatch log."""
    from gateway.run_busy import _provenance_lock
    rig = _steer_rig(monkeypatch, tmp_path, release_mode)
    dispatched = []
    _route_like_handle_message(rig, dispatched)
    await _start(rig)
    agent = _agent(rig)
    if person:
        event = _msg(steer_text)
        outcome = await rig.runner._resolve_busy_steer_or_redirect(event, KEY, "steer", agent)
        if not outcome.steered:   # the busy path read it as a command: /steer, which also adds the header
            assert rig.runner._steer_running_agent(agent, rig.runner._steer_text_with_origin(steer_text, event),
                                                   event=event)
        assert (agent._pending_steer or "").startswith(_ORIGIN_HEADER), agent._pending_steer
    else:
        _provenance_lock(agent)
        assert agent.steer(steer_text)
        assert (agent._pending_steer or "").startswith("/"), agent._pending_steer
    await rig.adapter.handle_message(_msg("/queue alpha"))
    await _stop(rig)
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    return rig, dispatched


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.parametrize("steer_text", _SLASH_STEERS)
@pytest.mark.asyncio
async def test_rowCmd_a_held_person_steer_with_a_slash_word_runs_once_as_text(monkeypatch, tmp_path, steer_text,
                                                                            release_mode):
    """Prism 85390ae0ca16: a person steer that starts with a slash word, a prompt queued behind it; /stop, then
    /queue run. The steer is held on /stop; on release no command runs and the session is not reset; the
    steer runs exactly once as text (origin header in front); alpha runs exactly once; nothing is lost."""
    rig, dispatched = await _slash_steer_then_stop(monkeypatch, tmp_path, release_mode, steer_text, person=True)
    assert _held_tokens(rig) == ["xsteer", "alpha"], _held_tokens(rig)
    await _release(rig, 3 if release_mode == "per_item" else 2)
    assert dispatched == [], dispatched
    assert not qm.take_reset_drop_suffix(rig.runner, KEY)
    steer_turns = [call for call in rig.calls if "xsteer" in call]
    assert len(steer_turns) == 1 and _ORIGIN_HEADER in steer_turns[0], rig.calls
    assert _ran_tokens(rig) == ["xsteer", "alpha"], rig.calls
    assert not _held_tokens(rig)


@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.parametrize("steer_text", _SLASH_STEERS)
@pytest.mark.asyncio
async def test_rowCmd_a_headerless_steer_with_a_slash_word_is_discarded_at_the_hold(monkeypatch, tmp_path,
                                                                                  steer_text, release_mode):
    """The same steer stored without the origin header: the gateway reads it as a command, so the hold
    discards it (as main drops the leftover of a stopped turn) and nothing dispatches it; alpha runs once."""
    rig, dispatched = await _slash_steer_then_stop(monkeypatch, tmp_path, release_mode, steer_text, person=False)
    assert _held_tokens(rig) == ["alpha"], _held_tokens(rig)
    await _release(rig, 2)
    assert dispatched == [], dispatched
    assert _ran_tokens(rig) == ["alpha"], rig.calls
    assert not _held_tokens(rig)


@pytest.mark.asyncio
async def test_rowNewRaise_a_new_whose_interrupt_raises_before_the_bump_leaves_the_steer_with_the_agent(
        monkeypatch, tmp_path):
    """Prism 24968eb0dc20: /new takes X, then its interrupt raises before the generation bump, so the turn
    keeps running. ea07 leaves X in the agent buffer and the running agent reads it. X goes back to the agent,
    once, and is not counted as dropped."""
    rig = _steer_rig(monkeypatch, tmp_path, "per_item", completes=True)
    await _start(rig)
    assert await _steer(rig, "xsteer")

    def boom(*_a, **_k):
        raise RuntimeError("injected before the bump")

    rig.runner._interrupt_running_turn = boom
    generation = rig.runner._current_session_run_generation(KEY)
    with pytest.raises(RuntimeError):
        await rig.runner._interrupt_and_clear_session(KEY, _source(), interrupt_reason="reset",
                                                      invalidation_reason="new_command")
    assert rig.runner._current_session_run_generation(KEY) == generation
    assert "xsteer" in (_agent(rig)._pending_steer or "")   # given back (its text carries the token twice)
    assert _reset_count(qm.take_reset_drop_suffix(rig.runner, KEY)) == 0
    rig.gates["ping"].set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.3)
    assert _ran_tokens(rig) == ["xsteer"] and not _held_tokens(rig)


@pytest.mark.parametrize("trigger", ("queue_run", "stop_releases_queue"))
@pytest.mark.parametrize("release_mode", RELEASE_MODES)
@pytest.mark.asyncio
async def test_row5d_a_voice_note_transcribed_after_a_release_keeps_its_place(monkeypatch, tmp_path,
                                                                             release_mode, trigger):
    """Prism f2039586c314: a queued voice note is popped at turn end, charlie is queued behind it, and its STT
    is in progress when a busy /queue run (or a /stop with display.stop_releases_queue) lands. The note runs
    before charlie, each once (ea07 keeps the note in its place)."""
    rig = _steer_rig(monkeypatch, tmp_path, release_mode, completes=True)
    stt_in, stt_gate = asyncio.Event(), asyncio.Event()
    rig.runner._pending_event_audio_paths = lambda e: ["/nonexistent/v.ogg"] if (e.text or "") == "yankee" else []

    async def stt(event, *_a, **_k):
        if not stt_gate.is_set():
            stt_in.set()
            await stt_gate.wait()
        return "yankee", []

    rig.runner._transcribe_and_echo_pending_voice = stt
    if trigger == "stop_releases_queue":
        rig.runner._stop_releases_queue = True

        async def marker(session_key, **_kw):
            stt_gate.set()   # the turn resumes inside /stop, before the adapter cancel (as row5c)
            await _held_eventually(rig, "yankee")
            return None

        rig.runner._mark_user_stopped_staged = marker
    await _start(rig)
    rig.runner._queue_or_replace_pending_event(KEY, _msg("yankee"))
    await rig.adapter.handle_message(_msg("/queue charlie"))
    rig.gates["ping"].set()
    await asyncio.wait_for(stt_in.wait(), 5)
    if trigger == "queue_run":
        await rig.adapter.handle_message(_msg("/queue run"))
        stt_gate.set()
        await rig.settle(expect=2)
        await asyncio.sleep(0.5)
    else:
        await _stop(rig)
        await rig.settle(expect=1)
        await asyncio.sleep(0.3)
        await _release(rig, 1 + (2 if release_mode == "per_item" else 1))
    for _ in range(300):
        if len(_ran_tokens(rig)) >= 2:
            break
        await asyncio.sleep(0.01)
    assert _ran_tokens(rig) == ["yankee", "charlie"], (rig.calls, _held_tokens(rig))
    assert not _held_tokens(rig)


@pytest.mark.asyncio
async def test_rowE1_an_overlapping_reset_keeps_the_count_of_the_other_reset(monkeypatch, tmp_path):
    """Independent read 2, P3-1: reset #1 took its note and is still awaiting when reset #2 on the same key
    clears the scope and counts one held item; #1 then ends. #2 reports its own count."""
    rig = _steer_rig(monkeypatch, tmp_path, "per_item")
    runner = rig.runner
    first_took, second_counted = asyncio.Event(), asyncio.Event()

    async def first():
        qm.before_scope_clear(runner, KEY, "session_reset")
        qm.take_reset_drop_suffix(runner, KEY)
        first_took.set()
        await second_counted.wait()
        qm.end_reset_note(runner, KEY)

    async def second():
        await first_took.wait()
        runner._session_state(KEY).conversation.held_queue.append(_msg("alpha"))
        qm.before_scope_clear(runner, KEY, "session_reset")
        second_counted.set()
        await asyncio.sleep(0.05)   # reset #1 ends here
        suffix = qm.take_reset_drop_suffix(runner, KEY)
        qm.end_reset_note(runner, KEY)
        return suffix

    _, suffix = await asyncio.gather(first(), second())
    assert _reset_count(suffix) == 1
