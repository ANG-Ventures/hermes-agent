"""The path table of PR-A (card t_1eb0a176), one case per row of the independent read's Check 2.

Each case drives the real turn-end drain (``_run_agent_drain_pending``), the real queue
(``gateway.queue_mgmt``) and the real hold / release functions, and asserts the order in which the
next turns run and that every person item runs exactly once. Every row ends "same" or "better" than
main 4ac88a76. For the rows the read marked worse before its amendments (3d, 3e, 3f, 9) the case
asserts main's order. Rows marked ``control`` pass on main too: they pin behaviour PR-A must keep.

Row 14 (shutdown hard cancel with an item in flight) has no case: PR-A does not touch that code
and the loss window is main's (W4, PR-B).
"""
from __future__ import annotations

import asyncio

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.test_person_first_drain import _absorbed, _rig_with_unread_steer, _wake
from tests.gateway.test_queue_release_real_adapter import KEY, _msg, _wait
from tests.gateway.test_steer_order_behind_queue import (  # noqa: F401  (rig is a fixture)
    SK, _busy, _document, _photo, _source, _text, rig,
)


def _label(event, pending):
    if event is None:
        return pending
    return event.text or event.message_id


async def _run(runner, adapter, first_result, **kw):
    """Drive the real drain until nothing is left; the label of each next turn, in order. Each item
    the drain hands out is claimed, as the follow-up turn does."""
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    order, result = [], first_result
    for _ in range(12):
        event, pending = await runner._run_agent_drain_pending(result, adapter, _source(), SK, **kw)
        kw = {k: v for k, v in kw.items() if k == "generation"}
        result = {"final_response": "ok"}
        if event is None and pending is None:
            break
        order.append(_label(event, pending))
        if event is not None:
            assert qm.claim_inflight(runner, SK, event)
    return order


def _once(order, people):
    for p in people:
        assert order.count(p) == 1, (p, order)


def _leftover_steer_items(runner, adapter):
    return [e for e in qm.active_items(runner, SK, adapter) if getattr(e, "_leftover_steer", False)]


# ------------------------------------------------------------------ row 1 (control)

@pytest.mark.asyncio
async def test_row01_control_one_queued_message_runs_next(rig):
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == ["A"]


# ------------------------------------------------------------------ row 2 (better: R1)

@pytest.mark.asyncio
async def test_row02_person_waiting_behind_a_wake_runs_first(rig):
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == ["A", "w"]


# ------------------------------------------------------------------ row 3a (control)

@pytest.mark.asyncio
async def test_row03a_unread_steer_with_nothing_queued_is_one_event_and_runs_once(rig):
    """PR-B (owner's ruling): the empty-queue leftover is one queued event, popped at once."""
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X", "x"), "steer", agent)).steered
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending(
        {"final_response": "ok", "pending_steer": "X"}, adapter, _source(), SK)
    assert event is not None and event.text == "X" and pending == "X"
    assert qm.active_items(runner, SK, adapter) == []


# ------------------------------------------------------------------ row 3b (control)

@pytest.mark.asyncio
async def test_row03b_control_item_queued_before_the_steer_runs_first(rig):
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": x})
    assert order == ["A", x]
    _once(order, ["A", x])


# ------------------------------------------------------------------ row 3c (better: the 11-28 case)

@pytest.mark.asyncio
async def test_row03c_file_queued_after_the_unread_steer_runs_after_it(rig):
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X", "x"), "steer", agent)).steered
    assert not (await _busy(runner, _document("Y"), "steer", agent)).steered
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == ["X", "Y"]
    _once(order, ["X", "Y"])


# ------------------------------------------------------------------ row 3d (main's order: A3)

@pytest.mark.asyncio
async def test_row03d_queue_between_a_read_steer_and_an_unread_one_runs_first(rig):
    """X1 is read mid-turn (the agent's buffer is empty again), then /queue A, then X2 stays unread.
    X2's place is recorded at X2 (A3), so A runs first, as on main."""
    runner, adapter, agent, *_ = rig
    await runner._busy_steer_command(_text("/steer X1", "s1"), SK, _source())
    assert not getattr(agent, "_pending_steer", None)                 # X1 was read
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X2", "s2"), SK, _source())
    x2 = agent.steered[-1]
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": x2})
    assert order == ["A", x2]
    _once(order, ["A", x2])


@pytest.mark.asyncio
async def test_row03d_batch_unread_x1_queue_a_then_x2_runs_a_first_as_on_main(rig):
    """X1 is still unread in the agent's buffer when /queue A and then X2 arrive. Every accepted steer
    records its place again, so the one leftover string (X1+X2) runs behind A, as on main."""
    runner, adapter, agent, *_ = rig
    await runner._busy_steer_command(_text("/steer X1", "s1"), SK, _source())
    agent._pending_steer = agent.steered[-1]                         # X1 still unread
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X2", "s2"), SK, _source())
    batch = "\n".join(agent.steered)
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": batch})
    assert order == ["A", batch]
    _once(order, ["A", batch])


# ------------------------------------------------------------------ row 3e (main's order)

@pytest.mark.asyncio
async def test_row03e_steer_with_no_recorded_place_runs_behind_the_people_queued(rig):
    """A steer that bypassed record_steer_place (no place recorded): the leftover goes behind the
    person items already queued, as main's tail copy did, and ahead of internal wakes."""
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == ["A", "X", "w"]
    _once(order, ["A", "X"])


# ------------------------------------------------------------------ row 3f (main's order and better: A2)

def _a8fedabe_rig(monkeypatch, tmp_path):
    rig = _rig_with_unread_steer(monkeypatch, tmp_path, "X1 of the stale turn")
    return rig


async def _stale_turn_ends_after_the_current_turn_recorded_a_place(rig, *, later_person: bool):
    """T1 (``ping``) is stopped while its worker is busy; T2 owns the session and accepts a steer with
    A waiting (A marked); optionally B arrives after the steer. T1's worker then returns and T1 hits
    the stale skip. Returns T2's generation."""
    runner = rig.runner
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    conv = runner._session_state(KEY).conversation
    conv.automatic_turns_paused = True            # nothing auto-starts while the scene is set
    conv.held_queue.append(_text("A", "a"))
    t2 = runner._begin_session_run_generation(KEY)                     # T1 is stale from here
    qm.record_steer_place(runner, KEY, rig.adapter, _msg("X2"))        # T2 accepted a steer
    if later_person:
        conv.held_queue.append(_document("B"))
    rig.gates["ping"].set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    return t2


async def _drain_t2(rig, generation, pending_steer):
    runner, adapter = rig.runner, rig.adapter
    conv = runner._session_state(KEY).conversation
    held = list(conv.held_queue)
    del conv.held_queue[:]
    assert qm.rewrite_active(runner, KEY, adapter, held, arm=None)   # into the queue, nothing dispatched
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    order, result = [], {"final_response": "ok", "pending_steer": pending_steer}
    gen = generation
    for _ in range(8):
        event, pending = await runner._run_agent_drain_pending(result, adapter, _source(), KEY,
                                                               run_generation=gen)
        result = {"final_response": "ok"}
        if event is None and pending is None:
            break
        order.append(_label(event, pending))
        if event is not None:
            qm.claim_inflight(runner, KEY, event)
    return order


@pytest.mark.asyncio
async def test_row03f_late_stale_turn_keeps_the_current_turns_place(monkeypatch, tmp_path):
    rig = _a8fedabe_rig(monkeypatch, tmp_path)
    t2 = await _stale_turn_ends_after_the_current_turn_recorded_a_place(rig, later_person=False)
    conv = rig.runner._session_state(KEY).conversation
    assert conv.steer_place_recorded and conv.steer_place_generation == t2
    order = await _drain_t2(rig, t2, "X2")
    assert order == ["A", "X2"]
    assert "X1 of the stale turn" not in rig.calls                    # W3: dropped, as on main


@pytest.mark.asyncio
async def test_row03f_late_stale_turn_keeps_the_place_ahead_of_a_later_file(monkeypatch, tmp_path):
    """With B sent after T2's steer: A, X2, B (the stale turn left T2's place alone)."""
    rig = _a8fedabe_rig(monkeypatch, tmp_path)
    t2 = await _stale_turn_ends_after_the_current_turn_recorded_a_place(rig, later_person=True)
    order = await _drain_t2(rig, t2, "X2")
    assert order == ["A", "X2", "B"]


# ------------------------------------------------------------------ row 3g (better: R1)

@pytest.mark.asyncio
async def test_row03g_unread_steer_runs_before_queued_wakes(rig):
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X", "x"), "steer", agent)).steered
    runner._queue_or_replace_pending_event(SK, _wake("w1"))
    runner._queue_or_replace_pending_event(SK, _wake("w2"))
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == ["X", "w1", "w2"]


# ------------------------------------------------------------------ row 4 (control)

@pytest.mark.asyncio
async def test_row04_control_queued_item_wins_over_interrupt_message(rig):
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    order = await _run(runner, adapter, {"final_response": "ok", "interrupted": True,
                                         "interrupt_message": "I", "pending_steer": "X"})
    assert order == ["A", "X"]


# ------------------------------------------------------------------ rows 5 and 6 (control)

def test_row05_row06_the_hard_cancel_wipe_still_runs_and_stop_takes_first():
    """The abort path still wipes the agent's steer buffer (agent/turn_recovery.py is unchanged). /stop
    and busy /queue run now take the unread steer before the interrupt (PR-B), so the wipe finds it
    empty; the matrix rows row01a and row10 drive that."""
    from unittest.mock import MagicMock
    from agent.turn_recovery import abort_turn_on_interrupt
    agent = MagicMock()
    out = abort_turn_on_interrupt(agent, [], None, 1, abort_message="stopped", interrupt_text="stopped")
    agent.clear_interrupt.assert_called_once_with(hard_cancel=True)
    assert out["interrupted"] is True


# ------------------------------------------------------------------ row 5b (control: same custody)

@pytest.mark.asyncio
async def test_row05b_control_stop_holds_a_leftover_already_queued_and_it_runs_once(rig):
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "A" and qm.claim_inflight(runner, SK, event)
    qm.hold_user_items(runner, SK, adapter)                           # /stop during A's turn
    assert [e.text for e in qm.held_list(runner, SK)] == [x]
    qm.restage_held(runner, SK, adapter)
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [x]


# ------------------------------------------------------------------ row 6b (same: as-is on the adapter path)

@pytest.mark.asyncio
async def test_row06b_idle_queue_run_dispatches_a_held_leftover_with_its_text_as_is(rig, monkeypatch):
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    x = "ask @ace:matrix.example about it"
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "A" and qm.claim_inflight(runner, SK, event)
    qm.hold_user_items(runner, SK, adapter)
    qm.restage_held(runner, SK, adapter)
    released = qm.active_items(runner, SK, adapter)
    assert [e.text for e in released] == [x]

    async def refusing_prepare(*, event, **_kw):
        return None if "@" in (event.text or "") else event.text
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", refusing_prepare)
    assert await runner._prepare_profile_scoped_inbound_message_text(
        event=released[0], source=_source(), history=[], session_key=SK) == x


# ------------------------------------------------------------------ row 7 (control)

@pytest.mark.asyncio
async def test_row07_control_new_treats_a_queued_leftover_like_any_person_item(rig):
    """/new, /reset and /resume clear the queue by the system/person split; the leftover the drain
    leaves queued is a plain person item there, as main's tail copy was."""
    runner, adapter, *_ = rig
    for e in (_text("A", "a"), _text("B", "b"), _wake("w")):
        runner._queue_or_replace_pending_event(SK, e)
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": "X"},
                                                     adapter, _source(), SK)
    assert event.text == "A"
    left = {e.text: e for e in qm.active_items(runner, SK, adapter)}
    assert set(left) == {"B", "X", "w"}
    assert qm.is_system_event(runner, left["X"]) is qm.is_system_event(runner, left["B"]) is False


# ------------------------------------------------------------------ row 8 (better: A8)

@pytest.mark.asyncio
async def test_row08_stop_during_the_drop_stale_await_pops_nothing(rig, monkeypatch):
    """A /stop (generation bump) during the drop_stale await: the stale turn pops nothing more; the
    person who wrote meanwhile stays queued, once, for the current owner."""
    runner, adapter, *_ = rig
    stale = _wake("stale")
    runner._queue_or_replace_pending_event(SK, stale)
    d = _text("d", "d")
    gen = runner._begin_session_run_generation(SK)

    async def drop_stale(event):
        if event is stale:
            runner._queue_or_replace_pending_event(SK, d)
            runner._begin_session_run_generation(SK)                  # /stop meanwhile
            return True
        return False

    monkeypatch.setattr("gateway.kanban_wake_freshness.drop_stale", drop_stale)
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK,
                                                           run_generation=gen)
    assert (event, pending) == (None, None)
    assert qm.active_items(runner, SK, adapter) == [d]


# ------------------------------------------------------------------ row 9 (main's order: A4) and 9b

async def _leftover_held_behind(runner, adapter, *people):
    """A queued, a leftover X at turn end (the drain pops A), then /stop holds what is queued."""
    for e in (_text("A", "a"),) + people:
        runner._queue_or_replace_pending_event(SK, e)
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": "X"},
                                                     adapter, _source(), SK)
    assert event.text == "A"
    qm.claim_inflight(runner, SK, event)
    qm.hold_user_items(runner, SK, adapter)


@pytest.mark.asyncio
async def test_row09_merged_release_with_a_held_leftover_is_one_merged_turn(rig):
    runner, adapter, *_ = rig
    runner._queue_release_mode = "merged"
    runner._is_goal_continuation_event = lambda e: False
    await _leftover_held_behind(runner, adapter, _text("B", "b"))
    assert [e.text for e in qm.held_list(runner, SK)] == ["B", "X"]
    qm.restage_held(runner, SK, adapter)
    items = qm.active_items(runner, SK, adapter)
    assert len(items) == 1 and items[0].text == "B\n\nX"
    assert getattr(items[0], "_leftover_steer", False) is False


@pytest.mark.asyncio
async def test_row09_media_merged_with_a_leftover_is_prepared_and_reaches_the_agent(rig, monkeypatch, tmp_path):
    """F1 on the merged path: a photo merged with a held leftover is prepared (its media reaches the
    agent through inbound preparation), never skipped as as-is text."""
    runner, adapter, *_ = rig
    runner._queue_release_mode = "merged"
    runner._is_goal_continuation_event = lambda e: False
    await _leftover_held_behind(runner, adapter)
    photo = _photo(tmp_path / "p.png", "p1", "look")
    runner._session_state(SK).conversation.held_queue.append(photo)
    qm.restage_held(runner, SK, adapter)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK)
    assert event is not None and event.text.startswith("X") and str(tmp_path / "p.png") in event.media_urls
    seen = []

    async def prepare(*, event, **_kw):
        seen.append(list(event.media_urls))
        return "PREPARED " + " ".join(event.media_urls)
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", prepare)
    text = await runner._prepare_profile_scoped_inbound_message_text(
        event=event, source=_source(), history=[], session_key=SK)
    assert seen and text == "PREPARED " + str(tmp_path / "p.png")


@pytest.mark.asyncio
async def test_row09b_control_merged_release_with_media_and_no_leftover(rig, tmp_path):
    runner, adapter, *_ = rig
    runner._queue_release_mode = "merged"
    runner._is_goal_continuation_event = lambda e: False
    runner._session_state(SK).conversation.held_queue[:] = [_text("A", "a"), _photo(tmp_path / "p.png", "p1")]
    qm.restage_held(runner, SK, adapter)
    items = qm.active_items(runner, SK, adapter)
    assert len(items) == 1 and items[0].media_urls == [str(tmp_path / "p.png")]


# ------------------------------------------------------------------ row 10 (same: F1)

@pytest.mark.asyncio
async def test_row10_photo_sent_while_a_leftover_waits_runs_as_its_own_item_after_it(rig, tmp_path):
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "A" and qm.claim_inflight(runner, SK, event)
    assert adapter._pending_messages[SK].text == x                    # X waits in the slot
    photo = _photo(tmp_path / "p.png", "p1", "look at this")
    runner._queue_or_replace_pending_event(SK, photo)
    assert adapter._pending_messages[SK].media_urls == []
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [x, "look at this"]
    _once(order, [x, "look at this"])


# ------------------------------------------------------------------ row 11 (better: N2)

@pytest.mark.asyncio
async def test_row11_absorbed_wake_judged_stale_still_runs(rig, monkeypatch):
    runner, adapter, *_ = rig
    absorbed = _absorbed("[kanban] card moved\n\nplease look at this")
    runner._queue_or_replace_pending_event(SK, absorbed)

    async def drop_stale(event):
        return bool(getattr(event, "internal", False))
    monkeypatch.setattr("gateway.kanban_wake_freshness.drop_stale", drop_stale)
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [absorbed.text]


@pytest.mark.asyncio
async def test_row11_inbound_handler_keeps_an_absorbed_wake_judged_stale(rig, monkeypatch):
    runner, *_ = rig
    absorbed = _absorbed("[kanban] card moved\n\nplease look at this")
    judged = []

    async def drop_stale(event):
        judged.append(event)
        return True
    monkeypatch.setattr("gateway.kanban_wake_freshness.drop_stale", drop_stale)

    class _Reached(Exception):
        pass

    def stop_here(*_a, **_k):
        raise _Reached
    # Prism f73d1d3a3e0f: replace only run_turn's own `time` name, not the shared stdlib clock; the
    # handler's first read of it (_msg_start_time) sits right after the freshness check.
    import types
    from gateway import run_turn
    monkeypatch.setattr(run_turn, "time", types.SimpleNamespace(time=stop_here))
    with pytest.raises(_Reached):
        await runner._handle_message_with_agent_admitted(absorbed, _source(), SK, 1)
    assert judged == []


# ------------------------------------------------------------------ row 12 (same: eviction guard)

def test_row12_absorbed_watch_in_overflow_is_not_evicted(rig):
    runner, adapter, *_ = rig
    from gateway.run_busy import WATCH_NOTIFICATION_META, _is_watch_notification_event
    watch, plain = _absorbed("[watch] ping\n\nmy text"), _wake("[watch] plain")
    watch.metadata[WATCH_NOTIFICATION_META] = True
    plain.metadata[WATCH_NOTIFICATION_META] = True
    assert _is_watch_notification_event(watch) and _is_watch_notification_event(plain)
    runner._session_state(SK).conversation.queued_events.extend([watch, plain])
    assert runner._evict_oldest_watch_notification(SK, adapter)
    assert watch in runner._overflow_queue(SK) and plain not in runner._overflow_queue(SK)


# ------------------------------------------------------------------ row 13 (same custody)

@pytest.mark.asyncio
async def test_row13_draining_spools_the_inserted_leftover_with_its_as_is_flag(rig):
    from unittest.mock import AsyncMock
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs, restore_carried_flags
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    runner._draining = True
    runner._preserve_followup_across_restart = AsyncMock()
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    assert await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": "X"},
                                                 adapter, _source(), SK) == (None, None)
    spooled = runner._preserve_followup_across_restart.await_args.args[1]
    assert spooled.text == "X" and spooled._leftover_steer is True
    fields, bad = event_fields(spooled)
    assert bad is None
    back = MessageEvent(text=spooled.text, source=spooled.source, **event_kwargs(fields))
    restore_carried_flags(back, fields)
    assert back._leftover_steer is True


# ------------------------------------------------------------------ row 15 (same/better)

@pytest.mark.asyncio
async def test_row15_boot_replay_keeps_an_absorbed_wake_a_person_item(rig):
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs, restore_carried_flags
    runner, adapter, *_ = rig
    absorbed = _absorbed("[wake] w\n\nplease check")
    fields, bad = event_fields(absorbed)
    assert bad is None
    back = MessageEvent(text=absorbed.text, source=absorbed.source, **event_kwargs(fields))
    restore_carried_flags(back, fields)
    assert back._absorbed_person_input is True
    assert qm.rewrite_active(runner, SK, adapter, [_wake("w0"), back])
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [back.text, "w0"]


# ------------------------------------------------------------------ row 16 (A7)

@pytest.mark.asyncio
async def test_row16_a_failing_place_record_leaves_the_steer_accepted(rig, monkeypatch):
    runner, adapter, agent, *_ = rig

    def boom(*_a, **_k):
        raise RuntimeError("record failed")
    monkeypatch.setattr(qm, "record_steer_place", boom)
    outcome = await _busy(runner, _text("X", "x"), "steer", agent)
    assert outcome.steered and len(agent.steered) == 1
    assert qm.active_items(runner, SK, adapter) == []                 # not queued as well: one run
    await runner._busy_steer_command(_text("/steer Y", "sY"), SK, _source())
    assert len(agent.steered) == 2 and qm.active_items(runner, SK, adapter) == []


# ------------------------------------------------------------------ fixes after the independent read of ffd006e1
# Each case asserts main's outcome on a path the read found worse than main (P0-1, P0-2, P1-1) or
# changed without a row needing it (P2-1, P2-4).

async def _leftover_in_the_head_slot(runner, adapter, agent):
    """/queue A, /steer X unread at turn end: the drain pops A and X waits in the head slot."""
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "A" and qm.claim_inflight(runner, SK, event)
    return x


@pytest.mark.asyncio
async def test_p0_1_photo_at_the_cap_merges_into_a_leftover_head_and_reaches_the_agent(rig, monkeypatch, tmp_path):
    """At the queue cap main merges a photo into the head rather than refusing it. With a leftover
    steer in the head slot the photo is merged too, the merged copy is prepared and the photo reaches
    the agent. (Below the cap the photo is its own item: row 10.)"""
    runner, adapter, agent, *_ = rig
    runner._BUSY_QUEUE_MAX_PENDING = 3
    x = await _leftover_in_the_head_slot(runner, adapter, agent)
    for e in (_text("B", "b"), _text("C", "c")):
        runner._queue_or_replace_pending_event(SK, e)
    assert runner._queue_depth(SK, adapter=adapter) == 3                 # at the cap
    runner._queue_or_replace_pending_event(SK, _photo(tmp_path / "p.png", "p1", "look at this"))
    head = adapter._pending_messages[SK]
    assert head.text.startswith(x) and str(tmp_path / "p.png") in head.media_urls
    assert getattr(head, "_leftover_steer", False) is False
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK)
    assert event is head and qm.claim_inflight(runner, SK, event)
    seen = []

    async def prepare(*, event, **_kw):
        seen.append(list(event.media_urls))
        return "PREPARED"
    monkeypatch.setattr(runner, "_prepare_inbound_message_text", prepare)
    assert await runner._prepare_profile_scoped_inbound_message_text(
        event=event, source=_source(), history=[], session_key=SK) == "PREPARED"
    assert seen == [[str(tmp_path / "p.png")]]
    assert await _run(runner, adapter, {"final_response": "ok"}) == ["B", "C"]


@pytest.mark.asyncio
async def test_p0_2_interrupt_message_runs_when_the_only_queued_wake_is_stale(rig, monkeypatch):
    """busy_input_mode interrupt: the person's interrupt text M, an unread steer X, and a wake judged
    stale at the drain. Main runs M, then X. Nothing is lost."""
    runner, adapter, *_ = rig
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda _src: "interrupt")
    w = _wake("w")
    runner._queue_or_replace_pending_event(SK, w)

    async def drop_stale(event):
        return event is w
    monkeypatch.setattr("gateway.kanban_wake_freshness.drop_stale", drop_stale)
    order = await _run(runner, adapter, {"final_response": "ok", "interrupted": True,
                                         "interrupt_message": "M", "pending_steer": "X"})
    assert order == ["M", "X"]


@pytest.mark.asyncio
async def test_p1_1_merged_release_after_queue_move_keeps_the_leftover_behind_earlier_messages(rig):
    """P0 held from an earlier /stop, /steer X unread, then B held after the steer and `/queue move 2 1`
    (the verbs act on held): held is B, P0 and the merged release's head (B) arrived after the steer.
    Main runs B+P0, then X. A busy /queue B lands in the adapter queue, not in held, so B is put in held
    directly here (the read's reaching step; see the result file)."""
    from hermes_cli.queue_verbs import parse_queue_payload
    runner, adapter, agent, *_ = rig
    runner._queue_release_mode = "merged"
    runner._is_goal_continuation_event = lambda e: False
    runner._session_state(SK).conversation.held_queue.append(_text("P0", "p0"))
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    runner._session_state(SK).conversation.held_queue.append(_text("B", "b"))
    qm.apply_management(runner, parse_queue_payload("move 2 1"), SK, adapter)
    assert [e.text for e in qm.held_list(runner, SK)] == ["B", "P0"]
    qm.release_on_turn_end(runner, SK, adapter)
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": x})
    assert order == ["B\n\nP0", x]


def test_p2_1_inflight_slot_treats_an_absorbed_wake_as_main_does(rig):
    """The in-flight slot is main's: a wake (one that absorbed person text included) is never marked,
    and its claim passes even when the slot holds something else."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    absorbed = _absorbed("[wake] w\n\nplease check")
    qm.mark_inflight(runner, SK, absorbed)
    assert runner._session_state(SK).conversation.inflight_followup is None
    assert qm.claim_inflight(runner, SK, absorbed)

def test_p2_4_merged_release_with_an_absorbed_wake_merges_the_people_main_merges(rig):
    """P2-4: merged release merges the set main merges, the plain person items, when an absorbed wake
    is among the held people; the absorbed wake keeps its own turn ahead of the merged one, as on main."""
    runner, adapter, *_ = rig
    runner._is_goal_continuation_event = lambda e: False
    runner._queue_release_mode = "merged"
    absorbed = _absorbed("[wake] w\n\nplease check")
    runner._session_state(SK).conversation.held_queue[:] = [_text("P1", "p1"), absorbed, _text("P2", "p2")]
    assert qm.restage_held(runner, SK, adapter) == 3
    assert [e.text for e in qm.active_items(runner, SK, adapter)] == [absorbed.text, "P1\n\nP2"]


@pytest.mark.asyncio
async def test_a7_a_place_record_failing_partway_puts_the_leftover_behind_people_ahead_of_wakes(rig, monkeypatch):
    """A7 nit: a steer-place record that fails while it collects the queued items leaves no place
    recorded, so the leftover runs behind the people already queued and ahead of the wake-ups (the
    no-recorded-place ruling), not at the front."""
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("A", "a"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))

    def boom(*a, **k):
        raise RuntimeError("held store unreadable")

    with monkeypatch.context() as m:
        m.setattr(qm, "held_list", boom)
        with pytest.raises(RuntimeError):
            qm.record_steer_place(runner, SK, adapter, _text("X", "x"))
    order = await _run(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == ["A", "X", "w"]


# ------------------------------------------------------------------ read 3 P2-1 (Prism 6a436054dbac)

def _failed_photo():
    """A photo whose download failed: PHOTO with no media, only its caption (Prism bad37f463754)."""
    return MessageEvent(text="photo caption", source=_source(), message_id="img-failed",
                        message_type=MessageType.PHOTO, media_urls=[], media_types=[])


async def _photo_during_first_turn(runner, adapter, mode, first_result):
    """Drain once (the first turn), then a failed photo arrives during that turn by the live busy
    path for *mode*: queue and interrupt take the photo branch (run_inbound ``_hm_busy_slash_or_photo``);
    steer reaches the agent-starting merge (``merge_text=True``). Returns the first turn's label and the
    slot head the photo met."""
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, pending = await runner._run_agent_drain_pending(first_result, adapter, _source(), SK)
    assert qm.claim_inflight(runner, SK, event)
    head = adapter._pending_messages.get(SK)
    runner._effective_busy_input_mode = lambda source: mode
    if mode == "steer":
        runner._hm_merge_pending_for_source(_source(), SK, _failed_photo(), merge_text=True)
    else:
        assert await runner._hm_busy_slash_or_photo(_failed_photo(), _source(), SK) == (True, None)
    return _label(event, pending), head


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "interrupt", "steer"])
async def test_p2_1_failed_photo_never_replaces_a_leftover_steer_in_the_slot(rig, mode):
    """Read 3 P2-1: P1 and a wake W are queued, the person steers X, the agent never reads it. At turn
    end X goes behind P1, so during P1's turn X is in the slot, where main's slot holds W. A photo
    whose download failed then arrives: on main it replaces W; it must not replace X. X runs, and the
    photo takes its own turn behind it."""
    runner, adapter, agent, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("P1", "p1"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    first, head = await _photo_during_first_turn(
        runner, adapter, mode, {"final_response": "ok", "pending_steer": x})
    assert first == "P1"
    assert getattr(head, "_leftover_steer", False) and head.text == x
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [x, "photo caption", "w"]
    _once([first] + order, ["P1", x, "photo caption"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "interrupt", "steer"])
async def test_p2_1_control_failed_photo_replaces_a_wake_head_as_on_main(rig, mode):
    """Control: when the slot head is not a leftover steer (here the wake W), the failed photo is
    handled as on main: it replaces the head."""
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("P1", "p1"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    first, head = await _photo_during_first_turn(runner, adapter, mode, {"final_response": "ok"})
    assert first == "P1" and head.text == "w"
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == ["photo caption"]


# ------------------------------------------------------------------ after fix 3: residual (a), at the queue cap

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "interrupt", "steer"])
async def test_fix4_a_failed_photo_at_the_cap_merges_into_a_leftover_steer(rig, mode):
    """Residual (a): the P2-1 sequence at the queue cap (X in the slot, W behind it, nothing
    evictable). A new slot would be refused; main replaces its head W. The photo whose download
    failed merges into X instead, its caption after X's text, so neither is lost and X comes first."""
    runner, adapter, agent, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("P1", "p1"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    runner._BUSY_QUEUE_MAX_PENDING = 1          # X in the slot is at the person cap (W is a wake: t_fae510f4)
    first, head = await _photo_during_first_turn(
        runner, adapter, mode, {"final_response": "ok", "pending_steer": x})
    assert first == "P1" and head.text.startswith(x)       # the photo met X in the slot
    assert runner._queue_depth(SK, adapter=adapter) == 2
    merged = adapter._pending_messages[SK]
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [f"{x}\nphoto caption", "w"]
    assert merged is head and getattr(merged, "_leftover_steer", False) is False   # prepared once


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "interrupt", "steer"])
async def test_fix4_a_control_failed_photo_at_the_cap_replaces_a_wake_head_as_on_main(rig, mode):
    """Control at the cap: with the wake W (not a leftover) in the slot the photo replaces it, as on main."""
    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _text("P1", "p1"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    runner._BUSY_QUEUE_MAX_PENDING = 1
    first, head = await _photo_during_first_turn(runner, adapter, mode, {"final_response": "ok"})
    assert first == "P1" and head.text == "w"
    assert await _run(runner, adapter, {"final_response": "ok"}) == ["photo caption"]


# ------------------------------------------------------------------ after fix 3: residual (b), yuanbao recall

@pytest.mark.asyncio
async def test_fix4_b_yuanbao_recall_notice_queues_behind_a_leftover_steer(rig):
    """Residual (b): during P1's turn X is in the slot, where main's slot holds W. The yuanbao recall
    notice used to overwrite the slot outright and destroy X. It now queues behind X; X runs once."""
    from plugins.platforms.yuanbao.adapter import RecallGuardMiddleware
    runner, adapter, agent, *_ = rig
    adapter.gateway_runner = runner
    adapter.build_source, adapter.name = (lambda **_kw: _source()), "yuanbao"
    adapter._active_sessions, adapter._processing_msg_texts = {}, {}
    runner._queue_or_replace_pending_event(SK, _text("P1", "p1"))
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    await runner._busy_steer_command(_text("/steer X", "sX"), SK, _source())
    x = agent.steered[-1]
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    event, _ = await runner._run_agent_drain_pending({"final_response": "ok", "pending_steer": x},
                                                     adapter, _source(), SK)
    assert event.text == "P1" and qm.claim_inflight(runner, SK, event)
    assert getattr(adapter._pending_messages[SK], "_leftover_steer", False)
    RecallGuardMiddleware._interrupt_for_recall(adapter, SK, "p1", "", "u1")
    order = await _run(runner, adapter, {"final_response": "ok"})
    recall = [o for o in order if "MESSAGE RECALLED" in o]
    assert order[0] == x and order.count(x) == 1 and len(recall) == 1, order


@pytest.mark.asyncio
async def test_fix4_b_control_yuanbao_recall_notice_replaces_a_wake_head_as_on_main(rig):
    """Control: with the wake W in the slot the recall notice overwrites it, as on main."""
    from plugins.platforms.yuanbao.adapter import RecallGuardMiddleware
    runner, adapter, *_ = rig
    adapter.gateway_runner = runner
    adapter.build_source, adapter.name = (lambda **_kw: _source()), "yuanbao"
    adapter._active_sessions, adapter._processing_msg_texts = {}, {}
    runner._queue_or_replace_pending_event(SK, _wake("w"))
    RecallGuardMiddleware._interrupt_for_recall(adapter, SK, "p1", "", "u1")
    head = adapter._pending_messages[SK]
    assert head.internal and "MESSAGE RECALLED" in head.text and runner._queue_depth(SK, adapter=adapter) == 1


# ------------------------------------------------------------------ read 3 P3-1 (Prism a6bc3fea1be4)

@pytest.mark.asyncio
async def test_p3_1_boot_replayed_absorbed_photo_wake_merging_into_a_wake_keeps_its_place(rig):
    """Read 3 P3-1: a spooled absorbed wake (internal PHOTO with media that took a person's text T) is
    rebuilt at boot with its flag and replayed through intake while the session is busy, with a wake w2
    in the slot. It merges into w2 (run_busy photo-burst merge). The merged wake carries T, so it keeps
    its place ahead of a person P who arrives later, as main runs it (FIFO); losing the flag would run
    P first."""
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs, restore_carried_flags
    runner, adapter, agent, stt, vision, (shot, _) = rig
    spooled = _absorbed("[wake] w3\n\nT")
    spooled.message_type = MessageType.PHOTO
    spooled.media_urls, spooled.media_types = [str(shot)], ["image/png"]
    fields, bad = event_fields(spooled)
    assert bad is None
    replayed = MessageEvent(text=spooled.text, source=spooled.source, **event_kwargs(fields))
    restore_carried_flags(replayed, fields)
    assert replayed.internal and replayed.media_urls and replayed._absorbed_person_input is True

    runner._queue_or_replace_pending_event(SK, _wake("w2"))
    runner._queue_or_replace_pending_event(SK, replayed)
    head = adapter._pending_messages[SK]
    assert head.text.startswith("w2") and "T" in head.text      # merged into the wake head
    runner._queue_or_replace_pending_event(SK, _text("P", "p"))
    order = await _run(runner, adapter, {"final_response": "ok"})
    assert order == [head.text, "P"]
