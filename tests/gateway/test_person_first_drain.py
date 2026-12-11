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
async def test_batch_steer_x1_queue_a_steer_x2_runs_a_then_x1_x2(rig):
    """/steer X1, /queue A, /steer X2, all unread. The agent's buffer is one string; every steer records
    the place again, so it runs behind A, as on main (Apollo's ruling on the read's P2-2)."""
    runner, adapter, agent, *_ = rig
    await runner._busy_steer_command(_text("/steer X1", "s1"), SK, _source())
    agent._pending_steer = agent.steered[-1]   # X1 still unread in the agent's buffer (the stub has none)
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X2", "s2"), SK, _source())
    batch = "\n".join(agent.steered)
    assert await _drain(runner, adapter, {"final_response": "ok", "pending_steer": batch}) == ["A", batch]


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
async def test_empty_queue_leftover_is_one_event_and_runs_once(rig):
    """PR-B (owner's ruling, t_1eb0a176): with nothing queued the leftover is one queued event too,
    popped at once into the in-flight mark, its text as-is; nothing is left queued."""
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending(
        {"final_response": "ok", "pending_steer": "X"}, adapter, _source(), SK)
    assert event is not None and event.text == "X" and pending == "X"
    assert getattr(event, "_leftover_steer", False) is True
    assert runner._session_state(SK).conversation.inflight_followup is event
    assert qm.active_items(runner, SK, adapter) == []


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
    the reply send blocks and /stop lands. Both person inputs are held, X (older) first."""
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X steered")
    rig.pause_on_stop = True
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    qm.record_steer_place(rig.runner, KEY, rig.adapter, _msg("X steered"))   # X accepted before z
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

def test_the_hard_cancel_wipe_still_runs_and_stop_takes_first():
    """The abort path's buffer wipe is unchanged (agent/turn_recovery.py); /stop now takes the unread
    steer before it requests the interrupt (PR-B), so the wipe finds the buffer empty."""
    from agent.turn_recovery import abort_turn_on_interrupt
    agent = MagicMock()
    out = abort_turn_on_interrupt(agent, [], None, 1, abort_message="stopped", interrupt_text="stopped")
    agent.clear_interrupt.assert_called_once_with(hard_cancel=True)
    assert out["interrupted"] is True


def _held_texts(runner) -> list:
    return [e.text for e in qm.held_list(runner, SK)]


def _absorbed(text: str) -> MessageEvent:
    wake = _wake(text)
    wake._absorbed_person_input = True
    return wake


def test_d_hold_leaves_an_absorbed_wake_active_as_on_main(rig):
    """(D) The hold WITHOUT /stop's pause (the interrupt holds, run_agent_cache.py and run_inbound.py)
    holds the people and leaves an absorbed wake in the queue, as on main."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed, later = _absorbed("[wake] w\n\nplease check"), _text("later", "p")
    assert qm.rewrite_active(runner, SK, adapter, [absorbed, later, _wake("plain wake")])
    qm.hold_user_items(runner, SK, adapter)
    assert _held_texts(runner) == ["later"]
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == [absorbed.text, "plain wake"]


def test_d_stop_holds_an_absorbed_wake_with_everything_else_as_on_main(rig):
    """(D) The hold /stop performs (independent read 2, P3-2): slash_commands.py sets
    automatic_turns_paused first, so everything is held in its order, the absorbed wake included, as
    on main; nothing stays active."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed, later = _absorbed("[wake] w\n\nplease check"), _text("later", "p")
    assert qm.rewrite_active(runner, SK, adapter, [absorbed, later, _wake("plain wake")])
    runner._session_state(SK).conversation.automatic_turns_paused = True
    qm.hold_user_items(runner, SK, adapter)
    assert _held_texts(runner) == [absorbed.text, "later", "plain wake"]
    assert qm.active_items(runner, SK, adapter) == []


def test_d_release_puts_an_absorbed_wake_before_later_people(rig):
    """(D) R5: restage_held releases people first by the same predicate: the absorbed wake keeps its
    place ahead of a person who wrote later; a plain wake still goes behind the people."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed = _absorbed("[wake] w\n\nplease check")
    runner._session_state(SK).conversation.held_queue[:] = [absorbed, _wake("plain wake"), _text("later", "p")]
    assert qm.restage_held(runner, SK, adapter) == 3
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == [absorbed.text, "later", "plain wake"]


def test_d_turn_end_release_ignores_a_held_absorbed_wake_as_on_main(rig):
    """(D) Only a held person message triggers the turn-end release, as on main: a held absorbed wake
    alone does not."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    runner._session_state(SK).conversation.automatic_turns_paused = False
    runner._session_state(SK).conversation.held_queue[:] = [_absorbed("[wake] w\n\nplease check")]
    assert qm.release_on_turn_end(runner, SK, adapter) == 0


@pytest.mark.asyncio
async def test_d_lifting_stop_resumes_an_absorbed_wake_as_on_main():
    """(D) Lifting /stop resumes every held wake, an absorbed one included, as on main; held keeps the
    people (independent read, Scope: PR-A left the absorbed wake held)."""
    from tests.gateway.test_interrupt_keeps_parked_internal_wake import _event, _gateway
    from tests.gateway.test_stop_resume_nonstop_race import _paused
    adapter, runner, source, key = _gateway()
    state = _paused(runner, key)
    absorbed = _event(source, "[wake] w\n\nplease check", internal=True)
    absorbed._absorbed_person_input = True
    earlier = _event(source, "earlier", internal=False)
    state.conversation.held_queue[:] = [absorbed, earlier]
    assert await qm.gate_stopped_event(runner, key, _event(source, "continue", internal=False), adapter) is False
    assert state.conversation.held_queue == [earlier]
    assert qm.active_items(runner, key, adapter) == [absorbed]
    # Independent read 2, P2-2: that human turn then ends and releases held; the absorbed wake stays
    # ahead of the held person, as on main.
    assert state.conversation.automatic_turns_paused is False
    assert qm.release_on_turn_end(runner, key, adapter) == 2
    assert qm.active_items(runner, key, adapter) == [absorbed, earlier]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,people,want", [
    ("merged", ["P2"], ["P2"]),
    ("per_item", ["P2"], ["P2"]),
    ("merged", ["P2", "P3"], ["P2\n\nP3"]),
    ("per_item", ["P2", "P3"], ["P2", "P3"]),
])
async def test_d_lift_then_turn_end_release_runs_the_absorbed_wake_before_the_held_people(mode, people, want):
    """Independent read 2, P1-1: /stop holds [absorbed wake, people, plain wake]; a human message lifts
    it (the absorbed wake goes back to active); that turn ends and releases held. As on main, the
    absorbed wake (the person's earlier text) comes out ahead of the held people in every release
    mode and for any number of them; the plain wake goes behind them (the owner's ruling)."""
    from tests.gateway.test_interrupt_keeps_parked_internal_wake import _event, _gateway
    from tests.gateway.test_stop_resume_nonstop_race import _paused
    adapter, runner, source, key = _gateway()
    runner._queue_release_mode = mode
    runner._is_goal_continuation_event = lambda e: False
    absorbed = _event(source, "[wake] w\n\nT1", internal=True)
    absorbed._absorbed_person_input = True
    plain_wake = _event(source, "plain wake", internal=True)
    held_people = [_event(source, p, internal=False) for p in people]
    assert qm.rewrite_active(runner, key, adapter, [absorbed, *held_people, plain_wake])
    state = _paused(runner, key)                     # /stop: paused first, then everything is held
    qm.hold_user_items(runner, key, adapter)
    assert await qm.gate_stopped_event(runner, key, _event(source, "H", internal=False), adapter) is False
    state.conversation.automatic_turns_paused = False
    assert qm.release_on_turn_end(runner, key, adapter) == len(people) + 2
    assert [e.text for e in qm.active_items(runner, key, adapter)] == [absorbed.text, *want, "plain wake"]


@pytest.mark.asyncio
async def test_e_held_steer_keeps_its_as_is_marker_across_the_restart_loader(rig, monkeypatch):
    """(E) A leftover the drain inserted and a /stop then held: its spool record carries the as-is
    marker and the real boot loader restores it, so after a restart it still runs with its text
    unchanged (no @-expansion, prefix or refusal). Rewritten from 5250dbad without the /stop hold of an
    unread steer (PR-A keeps main's /stop): the leftover reaches held by drain insertion, then
    hold_user_items."""
    from gateway.fork_ext import restart_followups as rf
    from gateway.fork_ext.restart_followups import event_fields
    runner, adapter, *_ = rig
    x = "ask @ace:matrix.example"
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "A" and qm.claim_inflight(runner, SK, event)
    qm.hold_user_items(runner, SK, adapter)
    held = qm.held_list(runner, SK)[0]
    assert held.text == x and held._leftover_steer is True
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
    assert back.text == x and back._leftover_steer is True

    async def refusing_prepare(*, event, **_kw):
        return None if "@" in (event.text or "") else event.text
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", refusing_prepare)
    assert await runner._prepare_profile_scoped_inbound_message_text(
        event=back, source=_source(), history=[], session_key=SK) == x


def _leftover_event(text: str) -> MessageEvent:
    """A person's unread steer as the drain inserts it (its own event, as-is marker)."""
    e = MessageEvent(text=text, message_type=MessageType.TEXT, source=_source())
    e._leftover_steer = True
    return e


def test_f1_busy_photo_never_merges_into_a_waiting_leftover(rig, tmp_path):
    """F1 (from 6aabd6ae, rewritten without fbb72205's helper): a leftover waits in the slot; a photo
    arrives. It is not merged into the as-is leftover (its media would never be prepared): it queues
    behind it as its own item."""
    from tests.gateway.test_steer_order_behind_queue import _photo
    runner, adapter, *_ = rig
    x = _leftover_event("X steered")
    adapter._pending_messages[SK] = x
    photo = _photo(tmp_path / "p.png", "p1", "look at this")
    runner._queue_or_replace_pending_event(SK, photo)
    assert adapter._pending_messages[SK] is x and x.media_urls == [] and x.text == "X steered"
    assert runner._overflow_queue(SK) == [photo]


def test_f1_adapter_merge_into_a_leftover_steer_drops_the_as_is_mark(rig):
    """F1: the adapter's own slot merge cannot queue separately; the merged item is then prepared."""
    from gateway.platforms.base import merge_pending_message_event
    slot = {SK: _leftover_event("X steered")}
    merge_pending_message_event(slot, SK, _document("d1"))
    assert slot[SK].media_urls == ["/tmp/report.pdf"] and slot[SK]._leftover_steer is False


def test_f1_merged_copy_never_inherits_the_as_is_mark(rig):
    merged = qm.merge_user_events([_leftover_event("X steered"), _document("d1")])
    assert merged.media_urls == ["/tmp/report.pdf"] and merged._leftover_steer is False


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


# ------------------------------------------------------------------ t_bbc96808: "/new@Bot" is "/new"

TOGETHER = "nothing sent together with it was queued"   # ruling t_bbc96808-item2-merged: every refusal says it

@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/new", "/new@Bot"])
async def test_a_leftover_steer_naming_a_command_is_discarded_with_or_without_botname(rig, caplog, text):
    """The leftover-steer check and the drain safety net read the command word as the idle dispatch
    does: "/new@Bot" is discarded and logged as "/new" is, never run as the next turn."""
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    assert runner._held_steer_is_a_command(text)
    with caplog.at_level("INFO"):
        event, pending = await runner._run_agent_drain_pending(
            {"final_response": "ok", "pending_steer": text}, adapter, _source(), SK)
    assert (event, pending) == (None, None)
    assert "Discarding command '/new' from pending queue" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/new", "/new@Bot"])
async def test_a_drained_item_naming_a_command_is_discarded_with_or_without_botname(rig, caplog, text):
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    runner._queue_or_replace_pending_event(SK, _text(text, "c"))
    with caplog.at_level("INFO"):
        event, pending = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK)
    assert (event, pending) == (None, None)
    assert "Discarding command '/new' from pending queue" in caplog.text


@pytest.mark.parametrize("text", ["/new", "/new@Bot"])
def test_a_leftover_steer_behind_a_follow_up_naming_a_command_is_discarded(rig, caplog, text):
    runner, *_ = rig
    with caplog.at_level("INFO"):
        runner._queue_leftover_steer(text, _source(), SK, display_metadata={})
    assert runner._session_state(SK).conversation.queued_events == []
    assert "Discarding command '/new' from leftover /steer" in caplog.text


@pytest.mark.parametrize("text", ["/Users/x/file", "//new", "plain text"])
def test_text_that_names_no_command_still_passes(rig, text):
    runner, *_ = rig
    assert not runner._held_steer_is_a_command(text)
    runner._queue_leftover_steer(text, _source(), SK, display_metadata={})
    assert [e.text for e in runner._session_state(SK).conversation.queued_events] == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_slot", ["starting", "none"])
@pytest.mark.parametrize("text", ["/new", "/new@Bot"])
async def test_steer_fallback_refuses_a_command_before_the_agent_runs(rig, agent_slot, text):
    """Prism 058221f14b4c: the startup and no-agent /steer fallbacks queued the payload raw, so a
    second "/new@Bot" behind a discarded one reached the idle dispatch. They refuse it as /queue does."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    runner, adapter, *_ = rig
    runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL if agent_slot == "starting" else None
    reply = await runner._busy_steer_command(_text(f"/steer {text}", "s"), SK, _source())
    assert reply == qm.refuse_command_prompt("/new") is not None and TOGETHER in reply
    assert qm.active_items(runner, SK, adapter) == []
    plain = await runner._busy_steer_command(_text("/steer hello", "h"), SK, _source())
    assert plain != reply and [e.text for e in qm.active_items(runner, SK, adapter)] == ["hello"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/new", "/disk-cleanup status"])
async def test_a_drained_event_that_may_not_control_the_gateway_is_text(rig, caplog, monkeypatch, text):
    """Prism 058221f14b4c (round 2): a plugin injection carries allow_gateway_control=False, so the idle
    dispatch reads it as text. The drain safety net honours that and delivers it instead of discarding."""
    import hermes_cli.plugins as plugins
    monkeypatch.setattr(plugins, "get_plugin_commands", lambda: {"disk-cleanup": {"description": "x"}})
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    assert qm.refuse_command_prompt(text)
    injected = MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id="p",
                            internal=True, allow_gateway_control=False, wake_kind="plugin")
    runner._queue_or_replace_pending_event(SK, injected)
    with caplog.at_level("INFO"):
        event, pending = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK)
    assert _label(event, pending) == text
    assert "Discarding command" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "starting"])
@pytest.mark.parametrize("text", ["/my-skill do X", "/notacommand x", "/disk_cleanup status"])
async def test_busy_slash_text_that_is_not_a_prompt_at_idle_gets_a_reply(rig, monkeypatch, mode, text):
    """Ruling t_bbc96808-redesign-step1 (B): a mid-turn slash word with no busy handler (skill, plugin,
    quick command, unknown) is refused with a reply in every busy mode, never queued or interrupted, so the
    drain net never discards a person's message silently. Text and registry commands keep main's path."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    runner, adapter, agent, *_ = rig
    if mode == "starting":
        runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda source: "queue" if mode == "queue" else "interrupt")
    reply = await runner._hm_handle_running_session_message(_text(text, "s"), _source(), SK)
    word = text.split()[0][1:]
    assert str(reply).startswith(f"Not sent: /{word} can't run mid-turn,"), reply
    assert TOGETHER in str(reply)
    assert adapter._pending_messages == {} and not runner._overflow_queue(SK)
    assert not getattr(agent, "interrupted", None) and not agent.steered


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["hello", "/Users/x/file", "//new"])
async def test_busy_text_still_takes_mains_path(rig, monkeypatch, text):
    runner, adapter, agent, *_ = rig
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda source: "queue")
    reply = await runner._hm_handle_running_session_message(_text(text, "s"), _source(), SK)
    assert not str(reply or "").startswith("Not sent:")
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
@pytest.mark.parametrize("message_type", [MessageType.COMMAND, MessageType.TEXT])
@pytest.mark.parametrize("text", ["/notacommand x", "/disk_cleanup status"])
async def test_adapter_busy_ingress_refuses_slash_text_that_is_not_a_prompt_at_idle(rig, monkeypatch, mode,
                                                                                    message_type, text):
    """Prism c4bcac42eae4: an active adapter session sends a non-registry slash word to the runner's busy
    handler (base.py _handle_message_while_active), not to _handle_message. That handler refuses it with
    the same reply, so it is never queued (and then discarded by the drain net), steered or interrupted."""
    runner, adapter, agent, *_ = rig
    sent = []
    adapter._send_with_retry = AsyncMock(side_effect=lambda **kw: sent.append(kw["content"]))
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda source: mode)
    monkeypatch.setattr(runner, "_effective_busy_text_mode", lambda source: mode)
    monkeypatch.setattr(runner, "_is_user_authorized_for_source", lambda source: True)
    monkeypatch.setattr(runner, "_admit_bot_message_for_source", lambda source: True)
    event = MessageEvent(text=text, source=_source(), message_id="s", message_type=message_type)
    assert await runner._handle_active_session_busy_message(event, SK) is True
    word = text.split()[0][1:]
    assert sent == [runner._busy_slash_refusal(event)] and sent[0].startswith(f"Not sent: /{word} can't run mid-turn,")
    assert TOGETHER in sent[0]
    assert adapter._pending_messages == {} and not runner._overflow_queue(SK)
    assert agent.interrupted == [] and agent.steered == [] and agent.redirected == []


@pytest.mark.asyncio
async def test_busy_refusal_for_a_deferred_discord_interaction_is_handed_back_not_sent(rig, monkeypatch):
    """Prism c8d041024114: a native interaction the adapter deferred (suppress_public_echo) answers itself;
    the refusal goes back on event.deferred_reply_text and nothing is sent publicly."""
    runner, adapter, agent, *_ = rig
    adapter._send_with_retry = AsyncMock()
    monkeypatch.setattr(runner, "_is_user_authorized_for_source", lambda source: True)
    monkeypatch.setattr(runner, "_admit_bot_message_for_source", lambda source: True)
    event = MessageEvent(text="/my-skill do X", source=_source(), message_id="s", message_type=MessageType.COMMAND)
    event.suppress_public_echo = True
    assert await runner._handle_active_session_busy_message(event, SK) is True
    assert event.deferred_reply_text == runner._busy_slash_refusal(event) is not None
    assert TOGETHER in event.deferred_reply_text
    adapter._send_with_retry.assert_not_called()
    assert adapter._pending_messages == {} and not runner._overflow_queue(SK)


@pytest.mark.asyncio
async def test_busy_slash_text_during_a_restart_drain_is_refused_not_queued(rig, monkeypatch):
    """Prism 698513ddfc92: the drain notice said "queued for after restart" and the safety net then discarded
    the item. Slash text that is not a prompt at idle is refused before the drain branch; nothing is queued."""
    runner, adapter, agent, *_ = rig
    sent = []
    adapter._send_with_retry = AsyncMock(side_effect=lambda **kw: sent.append(kw["content"]))
    monkeypatch.setattr(runner, "_is_user_authorized_for_source", lambda source: True)
    monkeypatch.setattr(runner, "_admit_bot_message_for_source", lambda source: True)
    monkeypatch.setattr(runner, "_queue_during_drain_enabled", lambda mode: True)
    runner._draining = True
    event = MessageEvent(text="/my-skill do X", source=_source(), message_id="s")
    assert await runner._handle_active_session_busy_message(event, SK) is True
    assert sent == [runner._busy_slash_refusal(event)] and sent[0].startswith("Not sent: /my-skill")
    assert TOGETHER in sent[0]
    assert adapter._pending_messages == {} and not runner._overflow_queue(SK)


@pytest.mark.asyncio
async def test_steer_to_a_running_agent_refuses_a_command_before_agent_steer(rig):
    """Ruling t_bbc96808-item2-merged (2): "/steer /new@Bot" to a RUNNING agent is refused with the fallback's
    reply before agent.steer(), so it can never become a leftover steer discarded with a log line only."""
    runner, adapter, agent, *_ = rig
    reply = await runner._busy_steer_command(_text("/steer /new@Bot", "s"), SK, _source())
    assert reply == qm.refuse_command_prompt("/new") is not None and TOGETHER in reply
    assert agent.steered == [] and qm.active_items(runner, SK, adapter) == []
    await runner._busy_steer_command(_text("/steer /Users/x/file look", "u"), SK, _source())
    assert len(agent.steered) == 1 and agent.steered[0].endswith("/Users/x/file look")
