"""A person's messages run before internal wake-ups, picked at the turn-end drain (card t_1eb0a176).

Owner's rulings (Discord 1578762217061490730): R1 a person's messages run before internal wake-ups,
including an unread mid-turn steer; R2 a person's own messages keep arrival order; R3 nothing a person
sent is lost; R4 operator queue commands keep their meaning; R5 an internal item that absorbed a
person's text keeps that text's place; R6 per-message context survives requeue.

Spec: person-first-design-note.md option A, as amended by its independent read. Order is list
position only: the drain SELECTS the first person item (no sort, no creation counter) and inserts an
unread leftover steer once, at the place recorded when the first steer was accepted (item markers).
Measured cases replayed here: the 11-28 straddle and the 12-04 11:43 / 13:40 / 17:26 steer-behind-wake
waits. Prism's repros from the abandoned PR #692 (83692b03, 1348f424, 314e0137, 9a6becca) must pass.
"""
from __future__ import annotations

import asyncio
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.event import MessageEvent, MessageType
from hermes_cli.queue_verbs import parse_queue_payload
from tests.gateway.test_queue_release_real_adapter import KEY, _held, _msg, _Rig, _wait
from tests.gateway.test_steer_order_behind_queue import (  # noqa: F401  (rig is a fixture)
    SK, _busy, _document, _source, _text, rig,
)


def _wake(text: str) -> MessageEvent:
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id=text,
                        internal=True)


def _label(event, pending):
    if event is None:
        return pending
    return event.text or event.message_id


async def _drain(runner, adapter, first_result, **kw):
    """Drive the real drain until the queue is empty; the label of each next turn, in order."""
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    order, result = [], first_result
    for _ in range(12):
        event, pending = await runner._run_agent_drain_pending(result, adapter, _source(), SK, **kw)
        kw = {}
        result = {"final_response": "ok"}
        if event is None and pending is None:
            break
        order.append(_label(event, pending))
        if event is not None:
            qm.claim_inflight(runner, SK, event)   # the follow-up turn claims what the drain marked
    return order


# ------------------------------------------------------------------ measured cases (replays)

@pytest.mark.asyncio
async def test_1128_straddle_steer_runs_before_the_later_queued_file(rig):
    """11-28 07:07: X steered (unread at turn end), then file Y queued. X arrived first: X, then Y."""
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X older", "x"), "steer", agent)).steered
    assert not (await _busy(runner, _document("Y"), "steer", agent)).steered
    assert await _drain(runner, adapter, {"final_response": "ok", "pending_steer": "X older"}) == ["X older", "Y"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wakes", [1, 4], ids=["1204-1143-one-wake", "1204-1340-1726-four-wakes"])
async def test_1204_unread_steer_runs_before_queued_wakes(rig, wakes):
    """12-04 11:43, 13:40, 17:26: the unread steer waited behind 1 and behind 4 queued wake-ups."""
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X", "x"), "steer", agent)).steered
    for i in range(wakes):
        runner._queue_or_replace_pending_event(SK, _wake(f"w{i + 1}"))
    order = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == ["X"] + [f"w{i + 1}" for i in range(wakes)]


# ------------------------------------------------------------------ the selection (I2, I3)

@pytest.mark.asyncio
async def test_persons_run_before_wakes_each_in_position_order(rig):
    """w1, d1, w2, d2 queued: d1, d2, w1, w2 (persons first; wakes keep their own order)."""
    runner, adapter, *_ = rig
    for event in (_wake("w1"), _text("d1", "d1"), _wake("w2"), _text("d2", "d2")):
        runner._queue_or_replace_pending_event(SK, event)
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["d1", "d2", "w1", "w2"]


@pytest.mark.asyncio
async def test_prism_83692b03_queue_move_survives(rig):
    """/queue move is position: w, A, B then `move 3 2` gives w, B, A; the drain runs B, A, w."""
    runner, adapter, *_ = rig
    for event in (_wake("w"), _text("A", "a"), _text("B", "b")):
        runner._queue_or_replace_pending_event(SK, event)
    qm.apply_management(runner, parse_queue_payload("move 3 2"), SK, adapter)
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["w", "B", "A"]
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["B", "A", "w"]


@pytest.mark.asyncio
async def test_selection_also_applies_in_the_drop_stale_loop(rig, monkeypatch):
    """A stale wake is dropped at the head; a person arriving during that await runs before w2."""
    runner, adapter, *_ = rig
    stale, w2, d = _wake("stale"), _wake("w2"), _text("d", "d")
    runner._queue_or_replace_pending_event(SK, stale)
    runner._queue_or_replace_pending_event(SK, w2)

    async def drop_stale(event):
        if event is stale:
            runner._queue_or_replace_pending_event(SK, d)
            return True
        return False

    monkeypatch.setattr("gateway.kanban_wake_freshness.drop_stale", drop_stale)
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["d", "w2"]


@pytest.mark.asyncio
async def test_absorbed_watch_keeps_its_place_ahead_of_a_later_person(rig):
    """R5: a wake that absorbed a person's text counts as a person item: it is not skipped."""
    from gateway.platforms.base import merge_pending_message_event
    runner, adapter, *_ = rig
    head = MessageEvent(text="", message_type=MessageType.PHOTO, source=_source(), message_id="watch",
                        internal=True, media_urls=["/tmp/a.png"], media_types=["image/png"])
    adapter._pending_messages[SK] = head
    merge_pending_message_event(adapter._pending_messages, SK,
                                MessageEvent(text="look at this", message_type=MessageType.PHOTO,
                                             source=_source(), message_id="p1", media_urls=["/tmp/b.png"],
                                             media_types=["image/png"]))
    assert adapter._pending_messages[SK] is head and getattr(head, "_absorbed_person_input", False)
    runner._session_state(SK).conversation.queued_events.extend([_wake("w2"), _text("B", "b")])
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["look at this", "B", "w2"]


# ------------------------------------------------------------------ the leftover's place (I4, I5)

@pytest.mark.asyncio
async def test_queued_then_steered_then_held_text_runs_in_arrival_order(rig):
    """Reader's amendment 1: /queue A, explicit /steer X, then busy text B (held behind A): A, X, B."""
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    assert len(agent.steered) == 1
    assert not (await _busy(runner, _text("B", "b"), "steer", agent)).steered
    order = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": agent.steered[0]})
    assert order == ["A", agent.steered[0], "B"]


@pytest.mark.asyncio
async def test_queued_then_steered_runs_the_older_queued_prompt_first(rig):
    """Prism b3956477 repro kept: /queue A then /steer B, unread: A, then B."""
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer B", "sB"), SK, _source())
    order = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": agent.steered[0]})
    assert order == ["A", agent.steered[0]]


@pytest.mark.asyncio
async def test_stop_held_prompt_then_steer_then_later_file_run_in_arrival_order(rig):
    """Amendment 1, held variant: /stop-held H, steer X, a later file C; turn end: H, X, C."""
    runner, adapter, agent, *_ = rig
    assert qm.rewrite_active(runner, SK, adapter, [_text("H", "h")])
    qm.hold_user_items(runner, SK, adapter)                          # state after a /stop
    assert (await _busy(runner, _text("X", "x"), "steer", agent)).steered
    assert not (await _busy(runner, _document("C"), "steer", agent)).steered
    qm.release_on_turn_end(runner, SK, adapter)                      # the real turn-end call
    order = await _drain(runner, adapter, {"final_response": "ok", "completed": True, "pending_steer": "X"})
    assert order == ["H", "X", "C"]


@pytest.mark.asyncio
async def test_batch_steer_x1_queue_a_steer_x2_runs_x1_x2_then_a(rig):
    """Prism 314e0137 (known gap, kept as the note describes): /steer X1, /queue A, /steer X2, all
    unread. The agent's buffer is one string, placed where X1 was accepted: X1+X2, then A."""
    runner, adapter, agent, *_ = rig
    await runner._busy_steer_command(_text("/steer X1", "s1"), SK, _source())
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X2", "s2"), SK, _source())
    batch = "\n".join(agent.steered)
    assert await _drain(runner, adapter, {"final_response": "ok", "pending_steer": batch}) == [batch, "A"]


@pytest.mark.asyncio
async def test_markers_are_cleared_by_every_drain(rig):
    """Amendment 2: the recorded place lives until the next drain, which clears it unconditionally."""
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())   # X was read mid-turn
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["A"]
    # Next turn: a wake and an unread steer accepted with no person queued run steer first.
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    await runner._busy_steer_command(_text("/steer Y", "sY"), SK, _source())
    order = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": agent.steered[-1]})
    assert order == [agent.steered[-1], "w"]


@pytest.mark.asyncio
async def test_draining_spools_the_leftover_and_leaves_the_wake_queued(rig):
    """Amendment 4: no draining exclusion. The selected leftover is spooled; the wake stays queued
    for the shutdown flush."""
    runner, adapter, agent, *_ = rig
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    runner._draining = True
    runner._preserve_followup_across_restart = AsyncMock()
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending(
        {"final_response": "ok", "pending_steer": "X"}, adapter, _source(), SK)
    assert (event, pending) == (None, None)
    spooled = runner._preserve_followup_across_restart.await_args.args[1]
    assert spooled is not None and spooled.text == "X"
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["w"]


@pytest.mark.asyncio
async def test_empty_queue_leftover_stays_eventless(rig):
    """I8: with nothing queued the leftover path is main's: eventless, text as-is."""
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending(
        {"final_response": "ok", "pending_steer": "X"}, adapter, _source(), SK)
    assert event is None and pending == "X"


# ------------------------------------------------------------------ R6: per-message context

@pytest.mark.asyncio
async def test_prism_1348f424_requeued_steer_keeps_channel_prompt_and_pin(monkeypatch):
    """A leftover steer with a process wake queued: the steer's turn gets the turn's channel prompt,
    the pin is not overwritten, and the wake turn after it reads the unchanged pin."""
    from gateway.turn_context import TurnContext
    from tests.gateway.test_internal_event_pin_wiring import (
        KEY as PK, _capture, _drive, _human_thread_source, _make_runner,
    )
    runner = _make_runner(monkeypatch)
    calls: list = []
    _capture(runner, calls)
    runner._run_agent_deliver_first_response = AsyncMock()
    runner._refresh_agent_cache_message_count = AsyncMock()
    runner._session_key_for_source = lambda source: PK

    async def prepare(*, event, **_kw):
        return event.text

    runner._prepare_profile_scoped_inbound_message_text = prepare
    source = _human_thread_source()
    await _drive(runner, ((False, source),), channel_prompt="Reply in French")
    pin_before = runner._peek_session_state(PK).conversation.channel_pin
    assert pin_before[0] == "Reply in French"
    adapter = SimpleNamespace(_active_sessions={}, _pending_messages={
        PK: MessageEvent(text="[process] job done", source=source, internal=True)})
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    first = calls[0]
    turn_ctx = TurnContext(source=first["source"], context_prompt=first["context_prompt"],
                           channel_prompt=first["channel_prompt"], session_key=PK,
                           session_id=first["session_id"], run_generation=1, history=[])
    result = {"final_response": "done", "messages": [], "pending_steer": "and in short sentences"}
    event, pending = await runner._run_agent_drain_pending(result, adapter, source, PK,
                                                           channel_prompt=turn_ctx.channel_prompt)
    assert event is not None and event.text == "and in short sentences"
    assert event.channel_prompt == "Reply in French"
    await runner._run_agent_queued_followup(turn_ctx, adapter, pending, event, "done", result, None)
    assert calls[1]["message"].endswith("and in short sentences")
    assert calls[1]["channel_prompt"] == "Reply in French"
    assert runner._peek_session_state(PK).conversation.channel_pin == pin_before
    event, pending = await runner._run_agent_drain_pending({"final_response": "ok", "messages": []},
                                                           adapter, source, PK)
    assert event is not None and event.internal
    await runner._run_agent_queued_followup(turn_ctx, adapter, pending, event, "done", result, None)
    assert calls[2]["channel_prompt"] == "Reply in French"


# ------------------------------------------------------------------ real turn loop (_Rig)

def _rig_with_unread_steer(monkeypatch, tmp_path, steer_text):
    rig = _Rig(monkeypatch, tmp_path)
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    agent_cls = sys.modules["run_agent"].AIAgent
    plain = agent_cls.run_conversation

    def with_unread_steer(self, message, *a, **kw):
        out = plain(self, message, *a, **kw)
        return {**out, "pending_steer": steer_text} if message == "ping" else out

    monkeypatch.setattr(agent_cls, "run_conversation", with_unread_steer)
    return rig


@pytest.mark.asyncio
@pytest.mark.parametrize("steer_text", [
    'X {"origin": {"user_id": "@ace:matrix.org"}} see @file:/tmp/huge.log',
    "/Users/x is wrong",
], ids=["matrix-at-reference", "slash-path-text"])
async def test_leftover_runs_with_its_text_as_is_and_is_never_consumed(monkeypatch, tmp_path, steer_text):
    """Amendments 3 and 4: a leftover with a wake queued runs before the wake with its text unchanged.
    Inbound preparation (sender prefix, @-expansion, refusal) is not applied to it: here preparation
    refuses (returns None) any text with an @ reference, and the leftover still runs."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, steer_text)
    real_prepare = rig.runner._prepare_profile_scoped_inbound_message_text

    async def refusing_prepare(*, event, **kw):
        if "@" in (event.text or ""):
            return None
        return await real_prepare(event=event, **kw)

    rig.runner._prepare_profile_scoped_inbound_message_text = refusing_prepare
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    wake = _msg("[wake] batch done")
    wake.internal = True
    rig.runner._queue_or_replace_pending_event(KEY, wake)
    rig.gates["ping"].set()
    await rig.settle(expect=3)
    assert rig.calls == ["ping", steer_text, "[wake] batch done"]


@pytest.mark.asyncio
async def test_leftover_that_is_a_real_command_is_discarded(monkeypatch, tmp_path):
    """The one discard kept: a leftover that resolves to a gateway command never reaches the agent."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "/stop")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    wake = _msg("[wake] batch done")
    wake.internal = True
    rig.runner._queue_or_replace_pending_event(KEY, wake)
    rig.gates["ping"].set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "[wake] batch done"]


@pytest.mark.asyncio
async def test_stop_during_reply_delivery_holds_the_prioritized_unread_steer(monkeypatch, tmp_path):
    """Kept from PR #692 (rewritten): ping ends with steer X unread, `/queue z` arrived meanwhile,
    the reply send blocks and /stop lands. Both person inputs are held, X (older) first. This covers
    the delivery window only, not a /stop while the turn runs (known gap)."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.pause_on_stop = True
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue z"))
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await rig.adapter.handle_message(_msg("/stop"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["X steered", "z"]


# ------------------------------------------------------------------ held release (Apollo ruling i)

def test_queue_run_releases_held_prompts_ahead_of_a_parked_wake(rig):
    """R1 over the old system-first release: held a, b and a wake parked after /stop: a, b, wake."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    assert qm.rewrite_active(runner, SK, adapter, [_text("a", "a"), _text("b", "b")])
    qm.hold_user_items(runner, SK, adapter)
    runner._session_state(SK).conversation.queued_events.append(_wake("w"))
    assert qm.restage_held(runner, SK, adapter) == 3
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["a", "b", "w"]


# ------------------------------------------------------------------ R5 eviction guard

def test_watch_carrying_person_text_is_not_evicted_from_overflow(monkeypatch, tmp_path):
    """Prism 9a6becca: a head watch that absorbed a person's text can sit in OVERFLOW (the depth-cap
    put-back moves the slot occupant to the overflow front). Filling the queue to its cap with wakes
    must not evict it, and the person's text with it."""
    from gateway.platforms.base import merge_pending_message_event
    from tests.gateway.test_watch_notification_queue_pressure import KEY as WK, SOURCE, _event, _queued, _runner
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._queue_or_replace_pending_event(WK, _event("watch hit", watch=True))
    merge_pending_message_event(adapter._pending_messages, WK,
                                MessageEvent(text="please check the logs", source=SOURCE), merge_text=True)
    mixed = adapter._pending_messages[WK]
    assert "please check the logs" in mixed.text
    assert qm.rewrite_active(runner, WK, adapter, [MessageEvent(text="older prompt", source=SOURCE), mixed])
    assert runner._overflow_queue(WK)[0] is mixed
    for i in range(40):
        runner._queue_or_replace_pending_event(WK, _event(f"wake {i}"))
    assert any(e is mixed for e in _queued(runner, adapter))


def test_prism_9a6becca10bc_repro_mixed_head_watch_survives_the_cap(monkeypatch, tmp_path):
    """Prism's exact repro: head watch + merged person text, a person document, 31 wakes."""
    from gateway.platforms.base import merge_pending_message_event
    from tests.gateway.test_watch_notification_queue_pressure import KEY as WK, SOURCE, _event, _queued, _runner
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    runner._queue_or_replace_pending_event(WK, _event("watch hit", watch=True))
    merge_pending_message_event(adapter._pending_messages, WK,
                                MessageEvent(text="please check the logs", source=SOURCE), merge_text=True)
    mixed = adapter._pending_messages[WK]
    runner._queue_or_replace_pending_event(WK, MessageEvent(text="", source=SOURCE, media_urls=["/tmp/r.pdf"]))
    for i in range(31):
        runner._queue_or_replace_pending_event(WK, _event(f"wake {i}"))
    assert adapter._pending_messages[WK] is mixed
    assert any(e is mixed for e in _queued(runner, adapter))


# ------------------------------------------------------------------ pins and invariants

# ------------------------------------------------------------------ /stop holds an unread person steer
# Owner's ruling (Discord 1578843603524919358, 2026-12-05): a person's mid-turn message the turn has not
# read when he sends /stop "should be held, not dropped, and it should be released at the next point that
# it would naturally be released". It replaces the earlier pin of main's drop (agent/turn_recovery.py
# abort_turn_on_interrupt -> clear_interrupt(hard_cancel=True)), which these tests now run for real.

from agent.interrupt_control import InterruptControlMixin  # noqa: E402


class _BufAgent(InterruptControlMixin):
    """A running agent with the REAL steer buffer, drain and hard-cancel wipe (agent/interrupt_control.py)."""

    _supports_active_turn_redirect = True
    log_prefix = ""
    quiet_mode = True
    session_id = "sess-stop"

    def __init__(self):
        self._pending_steer = None
        self._pending_steer_lock = threading.Lock()
        self._pending_redirect = None
        self._pending_redirect_lock = threading.Lock()
        self._interrupt_requested = False
        self._interrupt_message = self._tool_interrupt_reason = None
        self._execution_thread_id = None
        self._interrupt_thread_signal_pending = False
        self.interrupts: list = []

    def interrupt(self, message=None, **_kw):
        self.interrupts.append(message)
        return True

    def hard_interrupt(self, message=None, **_kw):
        self.interrupts.append(message)

    def _vprint(self, *_a, **_kw):
        pass

    def _drop_trailing_empty_response_scaffolding(self, messages):
        pass

    def _persist_session(self, *_a, **_kw):
        pass


@pytest.fixture
def stop_rig(rig):
    runner, adapter, _stub, *_ = rig
    agent = _BufAgent()
    runner._session_state(SK).turn.agent = agent
    runner._async_session_store = AsyncMock()          # /queue run's stop-marker read and clear
    runner.session_store = runner._async_session_store._store
    return runner, adapter, agent


async def _stop_turn(runner, agent):
    """The real busy /stop (``_interrupt_and_clear_session``), then the stopped turn's real exit."""
    from agent.turn_recovery import abort_turn_on_interrupt
    from gateway.run import _INTERRUPT_REASON_STOP
    await runner._interrupt_and_clear_session(SK, _source(), interrupt_reason=_INTERRUPT_REASON_STOP,
                                              invalidation_reason="stop_command")
    out = abort_turn_on_interrupt(agent, [], None, 1, abort_message="stopped", interrupt_text="stopped")
    assert out["interrupted"] is True


def _recorded(text: str, mid: str) -> MessageEvent:
    """A person's message as the adapter hands it over: with its inbound record (t_b8fbfc54)."""
    event = _text(text, mid)
    event.metadata = {"inbound_record": {"message_id": mid}}
    return event


def _held_texts(runner):
    return [e.text for e in qm.held_list(runner, SK) or []]


@pytest.mark.asyncio
async def test_stop_holds_an_unread_person_steer_and_the_stopped_turn_never_runs_it(stop_rig):
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("check the rail", "m-x"), "steer", agent)).steered
    buffered = agent._pending_steer
    await _stop_turn(runner, agent)
    held = qm.held_list(runner, SK)
    assert [e.text for e in held] == [buffered]                  # held, text unchanged, not lost
    assert held[0].message_id == "m-x" and held[0].internal is False
    assert agent._pending_steer is None and agent._drain_pending_steer() is None   # the agent cannot run it
    assert qm.active_items(runner, SK, adapter) == []            # not run: nothing armed


@pytest.mark.asyncio
async def test_stop_held_steer_keeps_its_arrival_place_and_queue_run_releases_it_there(stop_rig):
    """Queued A before the steer, busy text B after it: held A, X, B; /queue run releases A, X, B."""
    runner, adapter, agent = stop_rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    buffered = agent._pending_steer
    assert not (await _busy(runner, _text("B", "b"), "steer", agent)).steered
    await _stop_turn(runner, agent)
    assert _held_texts(runner) == ["A", buffered, "B"]
    await qm.release(runner, SK, _source(), adapter, busy=False)
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["A", buffered, "B"]
    assert qm.held_list(runner, SK) == []


@pytest.mark.asyncio
async def test_stop_held_steer_runs_once_at_the_natural_turn_end_release(stop_rig):
    runner, adapter, agent = stop_rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    buffered = agent._pending_steer
    await _stop_turn(runner, agent)
    adapter._pending_messages[SK] = _wake("[wake] parked")   # a wake waiting when he resumes
    runner._session_state(SK).conversation.automatic_turns_paused = False   # his next message resumed
    qm.release_on_turn_end(runner, SK, adapter)                              # that turn completed
    order = await _drain(runner, adapter, {"final_response": "ok", "completed": True})
    assert order == ["A", buffered, "[wake] parked"]
    assert order.count(buffered) == 1 and agent._drain_pending_steer() is None   # no double delivery


@pytest.mark.asyncio
async def test_stop_holds_two_unread_steers_as_the_one_message_the_turn_would_have_read(stop_rig):
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("one", "m1"), "steer", agent)).steered
    assert (await _busy(runner, _recorded("two", "m2"), "steer", agent)).steered
    buffered = agent._pending_steer
    await _stop_turn(runner, agent)
    held = qm.held_list(runner, SK)
    assert [e.text for e in held] == [buffered]                  # one buffer, as the leftover path has it
    assert held[0].message_id is None                            # two messages: no single id approves it


@pytest.mark.asyncio
async def test_stop_held_matrix_steer_keeps_its_at_user_server_text_on_every_release_path(stop_rig, monkeypatch):
    """An @user:server text must not be @-expanded, prefixed or refused when the held item runs, whether
    the drain takes it or the adapter dispatches it as a fresh turn (/queue run on an idle session)."""
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("ask @ace:matrix.example about it", "$ev1:matrix.example"), "steer",
                        agent)).steered
    buffered = agent._pending_steer
    await _stop_turn(runner, agent)
    held = qm.held_list(runner, SK)[0]
    assert held.text == buffered and held.message_id == "$ev1:matrix.example"

    async def refusing_prepare(*, event, **_kw):
        return None if "@" in (event.text or "") else event.text
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", refusing_prepare)
    text = await runner._prepare_profile_scoped_inbound_message_text(
        event=held, source=_source(), history=[], session_key=SK)
    assert text == buffered


@pytest.mark.asyncio
async def test_stop_still_drops_an_internal_steer(stop_rig):
    from gateway.run_busy import steer_with_provenance
    runner, adapter, agent = stop_rig
    assert steer_with_provenance(agent, agent.steer, "[wake] batch done", internal=True, event=None)
    await _stop_turn(runner, agent)
    assert qm.held_list(runner, SK) == [] and agent._pending_steer is None


@pytest.mark.asyncio
async def test_stop_holds_only_the_person_part_of_a_mixed_buffer(stop_rig):
    from gateway.run_busy import steer_with_provenance
    runner, adapter, agent = stop_rig
    assert steer_with_provenance(agent, agent.steer, "[wake] batch done", internal=True, event=None)
    assert (await _busy(runner, _text("and this", "m-p"), "steer", agent)).steered
    person = agent._pending_steer.split("\n", 1)[1]
    await _stop_turn(runner, agent)
    assert _held_texts(runner) == [person]


@pytest.mark.asyncio
async def test_stop_still_drops_a_steer_that_is_a_real_command(stop_rig):
    from gateway.run_busy import _provenance_lock
    runner, adapter, agent = stop_rig
    assert _provenance_lock(agent) is not None
    assert agent.steer("/new")                        # a producer that bypasses the gateway's verbs
    await _stop_turn(runner, agent)
    assert qm.held_list(runner, SK) == [] and agent._pending_steer is None


@pytest.mark.asyncio
async def test_stop_held_steer_carries_the_turn_channel_prompt_and_survives_the_restart_spool(stop_rig):
    """Held items are spooled at shutdown and restored to the held store at boot (run.py, reason
    queue_held). The held steer's spool record keeps its text, id, channel prompt and record."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs
    runner, adapter, agent = stop_rig
    runner._session_state(SK).conversation.channel_pin = ("Reply in French", None)
    assert (await _busy(runner, _recorded("and the rail?", "m-r"), "steer", agent)).steered
    await _stop_turn(runner, agent)
    held = qm.held_list(runner, SK)[0]
    assert held.channel_prompt == "Reply in French"
    fields, bad = event_fields(held)
    assert bad is None
    back = MessageEvent(text=held.text, source=held.source, **event_kwargs(fields))   # as the boot loader does
    assert (back.text, back.message_id, back.channel_prompt, back.metadata) == (
        held.text, "m-r", "Reply in French", held.metadata)


# ------------------------------------------------------------------ no loss window left (t_1eb0a176 finish)
# One mechanism: a person's leftover steer the turn handed back is marked in flight (the store a popped
# follow-up uses) from the moment the gateway reads the turn's result until its follow-up turn claims it.
# Any invalidation (/stop, busy /queue run, /new) reclaims it into held like any popped follow-up.

def _blocking_tts(rig):
    entered, gate = asyncio.Event(), asyncio.Event()

    async def blocking(turn_ctx, adapter):
        entered.set()
        await gate.wait()
    rig.runner._run_agent_finalize_streaming_tts = blocking
    return entered, gate


@pytest.mark.asyncio
async def test_g5_stop_during_reply_delivery_holds_an_empty_queue_leftover_and_queue_run_runs_it_once(
        monkeypatch, tmp_path):
    """G5 (amended): steer X unread at turn end, nothing queued, /stop while the reply is being sent.
    X is held (text unchanged, as-is marker kept), the stopped turn never runs it, /queue run runs it once."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.pause_on_stop = True
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await rig.adapter.handle_message(_msg("/stop"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["X steered"]
    held = rig.runner._session_state(KEY).conversation.held_queue[0]
    assert held._leftover_steer is True and held.internal is False
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None
    rig.adapter.block_text = None
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered"]
    assert _held(rig) == []


@pytest.mark.asyncio
async def test_g5_empty_queue_leftover_without_stop_runs_once_and_leaves_no_mark(monkeypatch, tmp_path):
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered"]
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None
    assert _held(rig) == []


@pytest.mark.asyncio
async def test_g5_stop_while_the_leftover_runs_does_not_hold_it_a_second_time(monkeypatch, tmp_path):
    """Amendment 2: the follow-up claims the marked leftover right before it runs. A /stop during that
    turn interrupts it; it must not also put X back into held (it would run twice)."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.gates["X steered"] = threading.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.first_started.clear()
    rig.gates["ping"].set()
    await _wait(rig.first_started)                       # X is the running turn now
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping", "X steered"]
    assert _held(rig) == []


@pytest.mark.asyncio
async def test_b_stop_after_the_agent_handed_back_the_steer_before_the_turn_end_step_holds_it(
        monkeypatch, tmp_path):
    """(B): the agent already drained X into its result; /stop lands before the gateway's turn-end step
    (here: while the streaming-TTS finalizer awaits). X is held, not dropped, and runs once on /queue run."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.pause_on_stop = True
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)
    await rig.adapter.handle_message(_msg("/stop"))
    gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["X steered"]
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered"]


@pytest.mark.asyncio
async def test_b_superseded_turn_end_holds_the_handed_back_steer_instead_of_dropping_it(monkeypatch, tmp_path):
    """The stale-generation skip with no reclaim (the generation moved on without an invalidation):
    the handed-back steer is put into held, never dropped."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)
    rig.runner._begin_session_run_generation(KEY)        # superseded, not invalidated: no reclaim ran
    gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["X steered"]
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None


@pytest.mark.asyncio
async def test_c_busy_queue_run_holds_then_releases_an_unread_steer_in_its_place(stop_rig):
    """(C) /queue run while busy = interrupt (hold everything) then release. An unread person steer is
    part of everything: released in its place (A before it), once; the agent cannot also run it."""
    from agent.turn_recovery import abort_turn_on_interrupt
    runner, adapter, agent = stop_rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    buffered = agent._pending_steer
    await qm.release(runner, SK, _source(), adapter, busy=True)
    abort_turn_on_interrupt(agent, [], None, 1, abort_message="stopped", interrupt_text="stopped")
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["A", buffered]
    assert qm.held_list(runner, SK) == []
    assert agent._pending_steer is None and agent._drain_pending_steer() is None


def _absorbed(text: str) -> MessageEvent:
    wake = _wake(text)
    wake._absorbed_person_input = True
    return wake


def test_d_hold_keeps_an_absorbed_wake_with_the_people_in_its_place(rig):
    """(D) R5: hold uses the pick's predicate (queue_mgmt.is_person_item). Not paused, an absorbed wake
    is held like the person text it carries, in its place."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed, later = _absorbed("[wake] w\n\nplease check"), _text("later", "p")
    assert qm.rewrite_active(runner, SK, adapter, [absorbed, later, _wake("plain wake")])
    qm.hold_user_items(runner, SK, adapter)
    assert _held_texts(runner) == [absorbed.text, "later"]
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == ["plain wake"]


def test_d_release_puts_an_absorbed_wake_before_later_people(rig):
    """(D) R5: restage_held releases people first by the same predicate: the absorbed wake keeps its
    place ahead of a person who wrote later; a plain wake still goes behind the people."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed = _absorbed("[wake] w\n\nplease check")
    runner._session_state(SK).conversation.held_queue[:] = [absorbed, _wake("plain wake"), _text("later", "p")]
    assert qm.restage_held(runner, SK, adapter) == 3
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == [absorbed.text, "later", "plain wake"]


def test_d_turn_end_release_counts_an_absorbed_wake_as_a_person_item(rig):
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    runner._session_state(SK).conversation.automatic_turns_paused = False
    runner._session_state(SK).conversation.held_queue[:] = [_absorbed("[wake] w\n\nplease check")]
    assert qm.release_on_turn_end(runner, SK, adapter) == 1


@pytest.mark.asyncio
async def test_e_held_steer_keeps_its_as_is_marker_across_the_restart_loader(stop_rig, monkeypatch):
    """(E) The held steer's spool record carries the as-is marker; the real boot loader restores it, so
    after a restart it still runs with its text unchanged (no @-expansion, prefix or refusal)."""
    from gateway.fork_ext import restart_followups as rf
    from gateway.fork_ext.restart_followups import event_fields
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("ask @ace:matrix.example", "$ev2:matrix.example"), "steer",
                        agent)).steered
    await _stop_turn(runner, agent)
    held = qm.held_list(runner, SK)[0]
    fields, bad = event_fields(held)
    assert bad is None
    record = {"session_key": SK, "text": held.text, "source": held.source.to_dict(), "event": fields,
              "reason": "queue_held", "_spool_path": "spool-1"}
    runner._session_state(SK).conversation.held_queue[:] = []
    monkeypatch.setattr(rf, "take_followups", lambda *a, **k: ([record], 0))
    monkeypatch.setattr(rf, "acknowledge_followup", lambda *a, **k: None)
    runner._note_held_platform_message = lambda *a, **k: None
    await runner._load_restart_followups()
    back = qm.held_list(runner, SK)[0]
    assert back.text == held.text and back._leftover_steer is True

    async def refusing_prepare(*, event, **_kw):
        return None if "@" in (event.text or "") else event.text
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", refusing_prepare)
    assert await runner._prepare_profile_scoped_inbound_message_text(
        event=back, source=_source(), history=[], session_key=SK) == held.text


def test_no_sort_or_creation_counter_in_queue_code():
    """I1 (amendment 11): order is list position; nothing re-derives it from a counter or a sort."""
    root = Path(__file__).resolve().parents[2]
    banned = re.compile(r"_arrival_seq|person_steer_seq|_note_person_steer|\bperson_first\(|_person_items_first")
    hits = []
    for path in list((root / "gateway").rglob("*.py")) + list((root / "tests" / "gateway").rglob("*.py")):
        if path.name == Path(__file__).name:
            continue
        if banned.search(path.read_text(encoding="utf-8", errors="replace")):
            hits.append(str(path.relative_to(root)))
    assert hits == []
    for rel in ("gateway/queue_mgmt.py",):
        assert not re.search(r"\bsort(ed)?\(", (root / rel).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ independent read of #698 (F1, F2, F3, F5, F6)

def _leftover(runner, text):
    """A person's unread steer as the turn end builds it (as-is marker, its own event)."""
    return runner._leftover_steer_event(text, _source(), {}, None)


@pytest.mark.asyncio
async def test_f1_photo_sent_while_a_leftover_steer_waits_in_the_slot_runs_as_its_own_item_after_it(rig, tmp_path):
    """F1: [A, X] with X promoted into the slot while A runs; a photo then arrives. It must not merge into
    X (X runs as-is, so its media would never be prepared): it queues behind X as its own item."""
    from tests.gateway.test_steer_order_behind_queue import _photo
    runner, adapter, *_ = rig
    x = _leftover(runner, "X steered")
    adapter._pending_messages[SK] = x
    photo = _photo(tmp_path / "p.png", "p1", "look at this")
    runner._queue_or_replace_pending_event(SK, photo)
    assert adapter._pending_messages[SK] is x and x.media_urls == [] and x.text == "X steered"
    assert x._leftover_steer is True and x.message_type == MessageType.TEXT
    assert runner._overflow_queue(SK) == [photo]
    assert await _drain(runner, adapter, {"final_response": "ok"}) == ["X steered", "look at this"]


@pytest.mark.asyncio
async def test_f1_merged_release_never_merges_into_a_held_leftover_steer(rig):
    """F1, merged release route: held [X, voice note B]; /queue run under ``merged`` must not fold B into
    X's as-is copy (B would never be transcribed): X and B each keep their own turn, X first."""
    from tests.gateway.test_steer_order_behind_queue import _voice
    runner, adapter, *_ = rig
    runner._queue_release_mode = "merged"
    runner._is_goal_continuation_event = lambda e: False
    x, voice = _leftover(runner, "X steered"), _voice("v1")
    runner._session_state(SK).conversation.held_queue[:] = [x, voice]
    qm.restage_held(runner, SK, adapter)
    items = qm.active_items(runner, SK, adapter)
    assert items == [x, voice]
    assert x._leftover_steer is True and x.media_urls == [] and voice._leftover_steer is False


def test_f1_adapter_merge_into_a_leftover_steer_drops_the_as_is_mark(rig):
    """F1: a merge site that cannot queue separately (the adapter's own slot merge) must not leave the
    merged item marked as-is: the absorbed media would skip preparation."""
    from gateway.platforms.base import merge_pending_message_event
    runner, *_ = rig
    x = _leftover(runner, "X steered")
    slot = {SK: x}
    merge_pending_message_event(slot, SK, _document("d1"))
    assert slot[SK].media_urls == ["/tmp/report.pdf"]
    assert slot[SK]._leftover_steer is False


def test_f1_merged_copy_never_inherits_the_as_is_mark(rig):
    runner, *_ = rig
    merged = qm.merge_user_events([_leftover(runner, "X steered"), _document("d1")])
    assert merged.media_urls == ["/tmp/report.pdf"] and merged._leftover_steer is False


@pytest.mark.asyncio
async def test_f2_new_drops_an_unread_steer_and_counts_it_in_the_reset_note(stop_rig):
    """F2 (Apollo's ruling, base behaviour): /new while the turn runs drops the old conversation's unread
    steer, never holds or carries it, and the /new reply's drop note counts it."""
    from agent.turn_recovery import abort_turn_on_interrupt
    from gateway.run import _INTERRUPT_REASON_RESET
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("old thought", "m-o"), "steer", agent)).steered
    await runner._interrupt_and_clear_session(SK, _source(), interrupt_reason=_INTERRUPT_REASON_RESET,
                                              invalidation_reason="new_command")
    abort_turn_on_interrupt(agent, [], None, 1, abort_message="stopped", interrupt_text="stopped")
    assert agent._pending_steer is None and agent._drain_pending_steer() is None
    assert qm.held_list(runner, SK) == [] and qm.active_items(runner, SK, adapter) == []
    assert qm.take_reset_drop_suffix(runner, SK) == "\nDropped 1 queued prompt(s) with the old conversation."


@pytest.mark.asyncio
async def test_f2_new_after_the_agent_handed_back_the_steer_does_not_carry_it_into_the_new_conversation(
        monkeypatch, tmp_path):
    """F2: the agent's finalizer already drained X into its result when /new reset the conversation. The
    stale turn must not put X into the new conversation's queue or held store."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.runner._invalidate_session_run_generation(KEY, reason="new_command")   # what /new does, in order
    rig.runner._clear_conversation_scope(KEY, reason="session_reset")
    rig.gates["ping"].set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == [] and qm.active_items(rig.runner, KEY, rig.adapter) == []
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None


def _sibling_source():
    from gateway.session import SessionSource
    from gateway.config import Platform
    return SessionSource(platform=Platform.DISCORD, chat_id="chat-1", chat_type="dm", user_id="ace",
                         thread_id="other-thread")


@pytest.mark.asyncio
async def test_f3_sibling_stop_holds_the_steer_under_its_own_session_source(stop_rig):
    """F3: a /stop sent from another thread stops this session (chat-scope fallback). The held steer keeps
    the stopped turn's own source, so released it runs in its own conversation, not the /stop sender's."""
    from gateway.run import _INTERRUPT_REASON_STOP
    runner, adapter, agent = stop_rig
    assert runner._session_key_for_source(_sibling_source()) != SK
    runner._session_state(SK).turn.event = _text("ping", "p")      # the stopped turn's own message
    assert (await _busy(runner, _recorded("mine", "m-b"), "steer", agent)).steered
    await runner._interrupt_and_clear_session(SK, _sibling_source(), interrupt_reason=_INTERRUPT_REASON_STOP,
                                              invalidation_reason="stop_command")
    held = qm.held_list(runner, SK)
    assert [e.text for e in held] and held[0].source == _source()
    assert runner._session_key_for_source(held[0].source) == SK


@pytest.mark.asyncio
async def test_f3_sibling_stop_without_the_stopped_turn_source_leaves_the_steer_where_base_did(stop_rig):
    """F3 fallback: with no source of the stopped session's own, the steer is not moved under the /stop
    sender's source; it stays in the stopped agent, whose hard cancel drops it (the base behaviour)."""
    from gateway.run import _INTERRUPT_REASON_STOP
    runner, adapter, agent = stop_rig
    assert (await _busy(runner, _recorded("mine", "m-b"), "steer", agent)).steered
    await runner._interrupt_and_clear_session(SK, _sibling_source(), interrupt_reason=_INTERRUPT_REASON_STOP,
                                              invalidation_reason="stop_command")
    assert qm.held_list(runner, SK) == []


@pytest.mark.asyncio
async def test_f5_stale_turn_reclaims_the_handed_back_steer_at_its_recorded_place(monkeypatch, tmp_path):
    """F5: /queue A, then /steer X (A marked ahead of it); A is held and the turn is superseded before the
    gateway reads the result that hands X back. The stale skip reclaims X at its recorded place: held A, X
    (the place markers must still be there when it reclaims; clearing them first put X at the front)."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue A"))
    qm.record_steer_place(rig.runner, KEY, rig.adapter, _msg("X steered"))   # the steer verb accepted X
    rig.runner._session_state(KEY).conversation.automatic_turns_paused = True
    qm.hold_user_items(rig.runner, KEY, rig.adapter)                          # A held, as /stop holds it
    rig.runner._begin_session_run_generation(KEY)                             # the turn is now stale
    rig.gates["ping"].set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["A", "X steered"]


@pytest.mark.asyncio
async def test_f6_stop_during_the_shutdown_spool_does_not_also_hold_the_leftover(rig):
    """F6: shutting down, the drain spools the empty-queue leftover for the boot replay; a /stop landing
    during that await must not also put it into held (held is spooled too: it would replay twice)."""
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    runner._draining = True
    x = _leftover(runner, "X late")
    qm.mark_inflight(runner, SK, x)
    spooled = []

    async def spool(key, event, text, source):
        runner._invalidate_session_run_generation(SK, reason="stop_command")   # /stop's reclaim
        spooled.append(event.text if event is not None else text)
    runner._preserve_followup_across_restart = spool
    await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": "X late"}, adapter,
                                          _source(), SK, leftover=x)
    assert spooled == ["X late"]
    assert qm.held_list(runner, SK) == []


# ------------------------------------------------------------------ PR #698 last Prism keys (t_1eb0a176)

@pytest.mark.parametrize("queued", [False, True])
def test_99915b407188_superseded_turn_holds_its_steer_and_keeps_the_successors_inflight_item(rig, queued):
    """A superseded turn (T1) hands back steer X while the current turn's popped follow-up Y waits for its
    claim. X is held at its recorded place; Y stays the one in-flight record and runs once; the current
    owner's queue is not touched (X is not inserted there either). Nothing is lost (R3)."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    turn_ctx = SimpleNamespace(session_key=SK, run_generation=runner._begin_session_run_generation(SK),
                               source=_source(), channel_prompt=None, leftover_steer=None)
    runner._begin_session_run_generation(SK)            # T2 owns the session now: T1 is superseded
    a = _text("A queued", "qA")
    if queued:
        assert qm.rewrite_active(runner, SK, adapter, [a])
    y = _text("Y queued", "qY")
    qm.mark_inflight(runner, SK, y)                     # T2's drain popped Y; its claim is pending
    runner._place_leftover_steer(turn_ctx, {"final_response": "ok", "pending_steer": "X late"}, adapter)
    assert runner._session_state(SK).conversation.inflight_followup is y
    assert [e.text for e in qm.held_list(runner, SK)] == ["X late"]
    assert qm.active_items(runner, SK, adapter) == ([a] if queued else [])
    assert turn_ctx.leftover_steer is None
    assert qm.claim_inflight(runner, SK, y) is True     # Y runs
    assert qm.claim_inflight(runner, SK, y) is False    # once


def test_99915b407188_a_failed_claim_of_a_person_item_logs_a_warning_with_session_and_message_id(rig, caplog):
    """A person's follow-up whose claim fails is never dropped without a line saying so: the warning
    names the session, the message id and whether held still has it."""
    import logging
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    y = _text("Y queued", "qY")
    qm.mark_inflight(runner, SK, y)
    qm.mark_inflight(runner, SK, _text("Z other", "qZ"))   # the record moved on: Y went to held (2026-12-05)
    with caplog.at_level(logging.WARNING, logger="gateway.queue_mgmt"):
        assert qm.claim_inflight(runner, SK, y) is False
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(SK in m and "qY" in m and "held=yes" in m for m in lines), lines


def test_58340bd36fef_stop_holds_a_prioritized_absorbed_wake_taken_from_flight_and_it_runs_once(rig):
    """58340bd36fef / 498b8685ebd2: slot = pure wake W, overflow = a wake that absorbed person text. The
    selection takes the absorbed wake first and the drain marks it in flight; /stop's reclaim puts it in
    held (not lost), and the follow-up's claim is then refused (it does not also run)."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    absorbed = _absorbed("[wake] w\n\nplease check")
    assert qm.rewrite_active(runner, SK, adapter, [_wake("plain wake"), absorbed])
    picked = runner._select_and_dequeue(SK, adapter)
    assert picked is absorbed
    qm.mark_inflight(runner, SK, picked)                                    # the drain's mark
    runner._invalidate_session_run_generation(SK, reason="stop_command")   # /stop's reclaim
    held = qm.held_list(runner, SK)
    assert len(held) == 1 and held[0] is absorbed
    assert qm.claim_inflight(runner, SK, absorbed) is False


@pytest.mark.asyncio
async def test_a8fedabe6cb6_late_stale_turn_keeps_the_current_turns_steer_place(monkeypatch, tmp_path):
    """a8fedabe6cb6: the current turn (T2) accepted a steer, so A (queued before it) is marked. A late
    stale turn (T1) reaching its stale skip clears only a place T1 itself recorded, so A keeps its mark
    and T2's leftover still goes behind A (R2)."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue A"))
    rig.runner._session_state(KEY).conversation.automatic_turns_paused = True
    qm.hold_user_items(rig.runner, KEY, rig.adapter)                          # A held
    rig.runner._begin_session_run_generation(KEY)                             # T2 owns it; T1 is stale
    qm.record_steer_place(rig.runner, KEY, rig.adapter, _msg("Y steered"))   # T2 accepted a steer
    rig.gates["ping"].set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    conv = rig.runner._session_state(KEY).conversation
    held_a = [e for e in qm.held_list(rig.runner, KEY) if e.text == "A"]
    assert conv.steer_place_recorded
    assert held_a and getattr(held_a[0], "_ahead_of_steer", False) is True
    assert _held(rig) == ["A", "X steered"]


# ------------------------------------------------------------------ the in-flight gap (owner 2026-12-05, t_1eb0a176)
# A turn marks its leftover steer X in flight after checking it is current; a supersede during a later
# await of that turn (the reply-audio finalizer) does not reclaim it. The successor's drain then marks its
# own follow-up. X must end in held (once), never written over; the successor's item runs once.

async def _successor_drain(rig):
    """The current turn's real post-turn drain (it pops and marks its own follow-up)."""
    event, _ = await rig.runner._run_agent_drain_pending({"final_response": "ok"}, rig.adapter, _msg("s").source, KEY)
    return event


@pytest.mark.asyncio
async def test_inflight_gap_successor_mark_during_the_reply_audio_await_holds_the_superseded_steer(
        monkeypatch, tmp_path):
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)                                  # X is marked in flight; T1 awaits the reply audio
    assert rig.runner._session_state(KEY).conversation.inflight_followup.text == "X steered"
    rig.runner._begin_session_run_generation(KEY)        # superseded after its check: nothing reclaims X
    await rig.adapter.handle_message(_msg("/queue Y"))
    y = await _successor_drain(rig)                      # T2's drain pops Y and marks it
    assert y is not None and y.text == "Y"
    gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["X steered"]                    # X is in held, once
    assert qm.claim_inflight(rig.runner, KEY, y) is True  # the successor's follow-up runs
    assert qm.claim_inflight(rig.runner, KEY, y) is False  # once
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered"]             # released once
    assert _held(rig) == []


@pytest.mark.asyncio
async def test_inflight_gap_three_turns_each_item_is_held_or_runs_once(monkeypatch, tmp_path):
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)
    rig.runner._begin_session_run_generation(KEY)        # T2 owns the session
    await rig.adapter.handle_message(_msg("/queue Y"))
    y = await _successor_drain(rig)                      # T2 marks Y
    rig.runner._begin_session_run_generation(KEY)        # T3 owns it before T2 claimed Y
    await rig.adapter.handle_message(_msg("/queue Z"))
    z = await _successor_drain(rig)                      # T3 marks Z
    assert (y.text, z.text) == ("Y", "Z")
    assert qm.claim_inflight(rig.runner, KEY, y) is False  # Y left flight for held: T2 does not run it
    assert qm.claim_inflight(rig.runner, KEY, z) is True   # T3 runs Z, once
    gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert _held(rig) == ["X steered", "Y"]               # arrival order; each once
    assert qm.claim_inflight(rig.runner, KEY, z) is False
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered", "Y"]
    assert _held(rig) == []


@pytest.mark.asyncio
async def test_inflight_gap_control_one_leftover_through_the_reply_audio_await_runs_once(monkeypatch, tmp_path):
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)
    gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "X steered"]
    assert _held(rig) == []
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None


@pytest.mark.asyncio
async def test_inflight_gap_own_leftover_inserted_behind_a_later_item_leaves_flight_by_its_claim(
        monkeypatch, tmp_path, caplog):
    """The turn's own marked leftover X is inserted at its place when A was queued (and marked ahead of the
    steer) during the reply-audio await. X leaves the in-flight record by the drain's claim, before A is
    marked: no refused claim, X not also held, each runs once in order."""
    import logging
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    entered, gate = _blocking_tts(rig)
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.gates["ping"].set()
    await _wait(entered)
    await rig.adapter.handle_message(_msg("/queue A"))
    qm.record_steer_place(rig.runner, KEY, rig.adapter, _msg("X steered"))   # A counts as ahead of the steer
    with caplog.at_level(logging.WARNING, logger="gateway.queue_mgmt"):
        gate.set()
        await rig.settle(expect=3)
        await asyncio.sleep(0.2)
    assert rig.calls == ["ping", "A", "X steered"]
    assert _held(rig) == []
    assert not [r for r in caplog.records if "claim_refused" in r.getMessage()]
