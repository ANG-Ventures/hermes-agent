"""A person's unread steer at turn end: kept by /stop, and in arrival order among his own messages
(card t_1eb0a176; Ace's rule, Discord 1578762217061490730: a person's messages go first, and among a
person's own messages arrival order holds).

- Prism 2040fb3f1969 / eaa2f892d942: the drain chose the unread steer as bare text when anything was
  queued; it then sat in no store while the previous reply was delivered, so a /stop in that window
  held the queued prompt and lost the steer. /stop holds an unclaimed person follow-up (the in-flight
  contract, ``test_stop_during_reply_send_puts_ordinary_queued_prompt_into_held``), so it must hold
  the steer too.
- Prism b3956477fcf5: the steer went ahead of an OLDER person message (``/queue A`` then ``/steer B``;
  a /stop-held prompt released at turn end).
- Prism 8751b5653312: the adapter popped person message d1 from the slot and the orphan rescue ran
  the later d2 first.
"""
from __future__ import annotations

import asyncio
import sys
import threading

import pytest

from gateway import queue_mgmt as qm
from tests.gateway.test_person_first_adapter_queue_paths import (
    _ran, _seeded_rig, _stop_new_tail, _wake,
)
from tests.gateway.test_queue_release_real_adapter import KEY, _held, _msg, _Rig, _wait
from tests.gateway.test_inbox_arrival_order import _wake as _inbox_wake
from tests.gateway.test_steer_order_behind_queue import (  # noqa: F401  (rig is a fixture)
    SK, _busy, _document, _source, _text, rig,
)


async def _drain_texts(runner, adapter, first_result):
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    order, result = [], first_result
    for _ in range(10):
        pending_event, pending = await runner._run_agent_drain_pending(result, adapter, _source(), SK)
        result = {"final_response": "ok"}
        if pending_event is None and pending is None:
            break
        order.append(pending)
    return order


@pytest.mark.asyncio
async def test_stop_during_reply_delivery_holds_the_prioritized_unread_steer(monkeypatch, tmp_path):
    """Real turn loop: ping runs, ``/queue z`` arrives, ping ends with steer X unread, the reply send
    blocks, /stop lands. Both person inputs must be held, X (older) first."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    agent_cls = sys.modules["run_agent"].AIAgent
    plain = agent_cls.run_conversation

    def with_unread_steer(self, message, *a, **kw):
        out = plain(self, message, *a, **kw)
        return {**out, "pending_steer": "X steered"} if message == "ping" else out

    monkeypatch.setattr(agent_cls, "run_conversation", with_unread_steer)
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


@pytest.mark.asyncio
async def test_explicit_steer_after_a_queued_prompt_runs_after_it(rig):
    """Prism repro: during one turn ``/queue A`` then ``/steer B``; the turn ends with B unread."""
    runner, adapter, agent, *_ = rig
    await runner._busy_queue_command(_text("/queue A", "qA"), SK, _source())
    await runner._busy_steer_command(_text("/steer B", "sB"), SK, _source())
    assert len(agent.steered) == 1 and "B" in agent.steered[0]
    order = await _drain_texts(runner, adapter, {"final_response": "ok", "pending_steer": agent.steered[0]})
    assert order == ["A", agent.steered[0]]


@pytest.mark.asyncio
async def test_prompt_released_from_stop_hold_runs_before_a_later_unread_steer(rig):
    """A /stop-held prompt (older) is released at the end of a completed turn whose steer X is unread."""
    runner, adapter, agent, *_ = rig
    assert qm.rewrite_active(runner, SK, adapter, [_document("held-a")])
    qm.hold_user_items(runner, SK, adapter)                            # state after a /stop
    assert (await _busy(runner, _text("X", "x1"), "steer", agent)).steered
    qm.release_on_turn_end(runner, SK, adapter)                        # the real turn-end call
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    first_event, _ = await runner._run_agent_drain_pending(
        {"final_response": "ok", "completed": True, "pending_steer": "X"}, adapter, _source(), SK)
    assert first_event.message_id == "held-a"
    second_event, second = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, _source(), SK)
    assert second == "X"


@pytest.mark.asyncio
async def test_straddle_steer_still_runs_before_the_later_queued_file(rig):
    """Control (11-28 07:07): X steered, then file Y queued; X is older, so X first, then Y."""
    runner, adapter, agent, *_ = rig
    assert (await _busy(runner, _text("X older", "x"), "steer", agent)).steered
    await _busy(runner, _document("Y"), "steer", agent)
    runner._queue_or_replace_pending_event(SK, _inbox_wake("w-late"))
    order = await _drain_texts(runner, adapter, {"final_response": "ok", "pending_steer": "X older"})
    assert order[0] == "X older" and len(order) == 3 and "w-late" in order[2]


@pytest.mark.asyncio
async def test_adapter_popped_person_head_runs_before_the_later_person_in_overflow(monkeypatch, tmp_path):
    """Prism 8751b5653312 repro: w1, d1, d2 queued; the /stop-/new tail pops d1 from the slot."""
    rig = _seeded_rig(monkeypatch, tmp_path, _wake("w1"), _msg("d1"), _msg("d2"))
    await _stop_new_tail(rig)
    assert await _ran(rig, expect=3) == ["d1", "d2", "w1"]
    assert qm.active_items(rig.runner, KEY, rig.adapter) == []


@pytest.mark.asyncio
async def test_a_fresh_arrival_still_rescues_an_older_orphaned_person_message(monkeypatch, tmp_path):
    """Control: a NEW message on an idle session whose overflow holds an older person orphan runs it first."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._session_state(KEY).conversation.queued_events.append(_msg("orphan"))
    await rig.adapter.handle_message(_msg("fresh"))
    assert await _ran(rig, expect=2) == ["orphan", "fresh"]


def test_watch_carrying_person_text_is_not_evicted_after_it_leaves_the_head(monkeypatch, tmp_path):
    """Prism 9a6becca10bc: a person's text merged into a head watch notice; an older person prompt
    then goes ahead of it (arrival order), so the mixed watch sits in OVERFLOW. Filling the queue to
    its cap with wakes must not evict it (and the person's text with it)."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageEvent
    from tests.gateway.test_watch_notification_queue_pressure import KEY as WK, SOURCE, _event, _queued, _runner
    runner, adapter, _ = _runner(monkeypatch, tmp_path)
    older = MessageEvent(text="older prompt", source=SOURCE)          # created first: arrived first
    runner._queue_or_replace_pending_event(WK, _event("watch hit", watch=True))
    merge_pending_message_event(adapter._pending_messages, WK,
                                MessageEvent(text="please check the logs", source=SOURCE), merge_text=True)
    mixed = adapter._pending_messages[WK]
    assert "please check the logs" in mixed.text
    runner._session_state(WK).conversation.queued_events.append(older)
    runner._person_items_first(WK, adapter)
    assert adapter._pending_messages[WK] is older and runner._overflow_queue(WK)[0] is mixed
    for i in range(40):
        runner._queue_or_replace_pending_event(WK, _event(f"wake {i}"))
    assert any(e is mixed for e in _queued(runner, adapter))


def test_prism_9a6becca10bc_repro_mixed_head_watch_survives_the_cap(monkeypatch, tmp_path):
    """Prism's exact repro: head watch + merged person text, a person document, 30 wakes, one more
    wake at the cap. The mixed watch counts as a person item (stays the head) and is not evicted."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageEvent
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
