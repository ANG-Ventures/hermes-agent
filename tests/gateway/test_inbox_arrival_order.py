"""Arrival order across a turn end (card t_1eb0a176, 7-day inbox count 11-28..12-05).

The count reported 16 Matrix "overtakes": a message queued for a session (``queued path=fifo``) was
passed by one whose ``became-next-turn path=turn_start`` line came later. Read against the code, every
one of them is a logging artifact: the turn-start line is written after media preparation (vision
pre-analysis or STT, 5-47 s), so the image whose turn was ALREADY running looked like it arrived
after the messages queued behind it. The queue itself ran them in order (first test). The turn-start
line now carries ``entered_ago_s`` so a reader can date it.

The one real person-over-person reorder in the window is the 11-28 07:07 straddle: a steer accepted
by the running turn but not read before it ended was put on the queue's TAIL, behind a message that
arrived after it. The drain now runs that leftover first.

Ace's ruling (Discord 1578762217061490730, 2026-12-05 05:17 PT): his messages go first, ahead of
internal wake-ups too. 12-04 11:43 and 13:40: an unread steer waited ~50 s and ~9 min behind
boomerang/process wakes. An unread person steer, and any queued person message, now runs before
every queued internal item; internal items keep their own order and run once no person waits.
"""
from __future__ import annotations

import itertools
import logging

import pytest

from gateway import inbox_log
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.test_steer_order_behind_queue import (  # noqa: F401  (rig is a fixture)
    SK, _busy, _document, _photo, _source, _text, rig,
)


def _wake(mid, kind="delegation"):
    """An internal wake (boomerang/background-job completion) as the gateway queues it."""
    return MessageEvent(text=f"[boomerang-wake] {mid}", source=_source(), message_id=mid,
                        message_type=MessageType.TEXT, internal=True, wake_kind=kind)


def _took(pending_event, pending):
    """The person messages a turn took: its id, or the steered ids of a requeued leftover (no id)."""
    if pending_event is None or pending_event.message_id is None:
        return pending.split("\n")
    return [pending_event.message_id]


def _turn_id(pending_event, pending):
    if pending_event is None:
        return pending
    return pending_event.message_id or pending_event.text   # a requeued leftover carries no id here


async def _drain_all(runner, adapter, first_result):
    order, result = [], first_result
    for _ in range(20):
        pending_event, pending = await _drain(runner, adapter, result)
        result = {"final_response": "ok"}
        if pending_event is None and pending is None:
            break
        order.append((_turn_id(pending_event, pending), bool(getattr(pending_event, "internal", False))))
    return order


def _lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "gateway.inbox_log" and "inbox_disposition" in r.getMessage()]


def _fields(line):
    return dict(part.split("=", 1) for part in line.split()[1:])


def _arm_drain(adapter):
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)


async def _drain(runner, adapter, result):
    return await runner._run_agent_drain_pending(result, adapter, _source(), SK)


@pytest.mark.asyncio
async def test_1201_1406_burst_queued_behind_the_running_image_runs_after_it_in_order(rig, caplog, tmp_path):
    """12-01 14:06 (Matrix DM): image B entered its turn at 14:06:02 and spent 47 s in vision
    pre-analysis before its turn-start line (14:06:49). Meanwhile image A was queued (14:06:09),
    three images and a text batch merged into A. A ran as B's follow-up: arrival order."""
    caplog.set_level(logging.INFO, logger="gateway.inbox_log")
    runner, adapter, *_ = rig
    _arm_drain(adapter)
    shots = []
    for i in range(4):
        p = tmp_path / f"burst{i}.png"
        p.write_bytes(b"\x89PNG fake")
        shots.append(p)
    a = _photo(shots[0], "$A")
    runner._queue_or_replace_pending_event(SK, a)                    # 14:06:09 queued fifo depth=1
    for i, shot in enumerate(shots[1:], 1):
        runner._queue_or_replace_pending_event(SK, _photo(shot, f"$burst{i}"))   # merged-into-head
    runner._queue_or_replace_pending_event(SK, _text("the text batch", "$batch"))  # flushed text batch
    assert [(_fields(x)["disposition"], _fields(x)["path"]) for x in _lines(caplog)] == [
        ("queued", "fifo")] + [("merged-into-head", "photo_burst")] * 4
    # B's turn ends: the follow-up is A carrying the whole burst, and nothing is left behind it.
    pending_event, pending = await _drain(runner, adapter, {"final_response": "B answered"})
    assert pending_event.message_id == "$A"
    assert pending_event.media_urls == [str(s) for s in shots]
    assert "the text batch" in (pending or "")
    assert runner._queue_depth(SK, adapter=adapter) == 0


def test_turn_start_line_carries_the_seconds_since_its_handler_was_entered(caplog, monkeypatch):
    """The field that dates a turn-start line back to its ``inbound message:`` line (the artifact)."""
    caplog.set_level(logging.INFO, logger="gateway.inbox_log")
    monkeypatch.setattr(inbox_log.time, "time", lambda: 1_000_047.3)
    inbox_log.log_disposition("became-next-turn", SK, _text("", "$B"), path="turn_start", entered_at=1_000_000.0)
    (line,) = _lines(caplog)
    assert _fields(line)["entered_ago_s"] == "47.3"
    # The production call site passes the handler-entry time.
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "gateway" / "run_turn.py").read_text(encoding="utf-8")
    at = src.index('path="turn_start"')
    assert "entered_at=_msg_start_time" in src[at:at + 120]


@pytest.mark.asyncio
async def test_1128_0707_straddle_leftover_steer_runs_before_the_later_queued_message(rig):
    """11-28 07:07 (Discord): X steered at 07:06:53, Y queued at 07:07:03, the turn ended at 07:07:07
    with X unread. Main queued X on the overflow TAIL and ran Y first (and anything held behind Y)."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    assert (await _busy(runner, _text("X older", "1576253021703241799"), "steer", agent)).steered
    await _busy(runner, _document("1576253094721757387"), "steer", agent)     # Y: queued, not steered
    assert not (await _busy(runner, _text("Z newest", "1576253100000000000"), "steer", agent)).steered  # held
    assert len(agent.steered) == 1
    order = []
    pending_event, pending = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": "X older"})
    order.extend(_took(pending_event, pending))
    while True:
        pending_event, pending = await _drain(runner, adapter, {"final_response": "ok"})
        if pending_event is None and pending is None:
            break
        order.extend(_took(pending_event, pending))
    assert order == ["X older", "1576253094721757387", "1576253100000000000"]


@pytest.mark.asyncio
async def test_interrupted_or_command_leftovers_keep_the_old_order(rig):
    """Out of scope by design: an interrupt's text and a /command leftover still queue behind."""
    runner, adapter, *_ = rig
    _arm_drain(adapter)
    runner._queue_or_replace_pending_event(SK, _document("9001"))
    pending_event, _ = await _drain(runner, adapter, {"final_response": "ok", "pending_steer": "/stop"})
    assert pending_event.message_id == "9001"
    assert runner._leftover_steer_runs_first({"pending_steer": "x", "interrupted": True}, adapter, SK) is False
    assert runner._leftover_steer_runs_first({"pending_steer": "x", "_pending_steer_internal": True}, adapter, SK) is False


@pytest.mark.asyncio
async def test_1204_1143_leftover_steer_runs_before_the_internal_follow_up(rig):
    """12-04 11:43:54 (Discord): an internal follow-up was queued; X1 (11:41:59) and X2 (11:43:39) were
    steered into the running turn and not read; the turn ended and the leftover was requeued
    ``depth=1`` behind the internal item, which ran first (leftover turn 11:44:43, ~50 s late)."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    runner._queue_or_replace_pending_event(SK, _wake("internal-followup", "process"))
    assert (await _busy(runner, _text("X1", "1578496610823049247"), "steer", agent)).steered
    assert (await _busy(runner, _text("X2", "1578497030186336276"), "steer", agent)).steered
    order = await _drain_all(runner, adapter, {"final_response": "ok", "pending_steer": "X1\nX2"})
    assert order == [("X1\nX2", False), ("internal-followup", True)]
    assert runner._queue_depth(SK, adapter=adapter) == 0


@pytest.mark.asyncio
async def test_1204_1340_leftover_steer_runs_before_four_queued_internal_wakes(rig):
    """12-04 13:40:35 (Discord): X steered at 13:40:30 and unread; the leftover was requeued ``depth=5``
    behind four internal wakes (boomerang / process) and ran at 13:49:25, ~9 min late. The wakes
    keep their own order after it."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    wakes = ["boomerang-1", "boomerang-2", "process-3", "boomerang-4"]
    for w in wakes:
        runner._queue_or_replace_pending_event(SK, _wake(w))
    assert (await _busy(runner, _text("X", "1578526435004518572"), "steer", agent)).steered
    order = await _drain_all(runner, adapter, {"final_response": "ok", "pending_steer": "X"})
    assert order == [("X", False)] + [(w, True) for w in wakes]


@pytest.mark.asyncio
async def test_queued_person_message_runs_before_internal_wakes_queued_ahead_of_it(rig):
    """The other direction: a person's QUEUED message (a file, not steerable) behind internal wakes
    runs first; the wakes keep their order and run once no person message waits."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    runner._queue_or_replace_pending_event(SK, _wake("w1"))
    await _busy(runner, _document("d1"), "steer", agent)
    runner._queue_or_replace_pending_event(SK, _wake("w2", "process"))
    await _busy(runner, _document("d2"), "steer", agent)
    order = await _drain_all(runner, adapter, {"final_response": "ok"})
    assert order == [("d1", False), ("d2", False), ("w1", True), ("w2", True)]


@pytest.mark.asyncio
async def test_interrupted_leftover_still_goes_ahead_of_queued_internal_wakes(rig):
    """Kept exception (interrupt): the drain still takes the queue head, but the requeued leftover is
    placed ahead of the internal wakes, not on the tail."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    for w in ("w1", "w2", "w3"):
        runner._queue_or_replace_pending_event(SK, _wake(w))
    order = await _drain_all(runner, adapter, {"final_response": "", "interrupted": True, "pending_steer": "X"})
    assert order[0] == ("w1", True)            # the one turn an interrupt still gives the head
    assert order[1] == ("X", False)
    assert [o[0] for o in order[2:]] == ["w2", "w3"]


@pytest.mark.parametrize("pattern", ["".join(p) for n in range(1, 6) for p in itertools.product("td", repeat=n)])
@pytest.mark.asyncio
async def test_invariant_no_turn_starts_while_an_older_person_message_waits(rig, pattern):
    """Every arrival order of texts (steerable) and files (queued) during a running turn, in steer
    mode: each turn the drain starts takes the OLDEST person message not yet delivered."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    arrivals, steered = [], []
    for i, kind in enumerate(pattern):
        mid = f"m{i}"
        event = _text(mid, mid) if kind == "t" else _document(mid)
        if (await _busy(runner, event, "steer", agent)).steered:
            steered.append(mid)   # accepted by the running turn, never read: the leftover
        arrivals.append(mid)
    leftover = "\n".join(steered)
    undelivered = list(arrivals)
    result = {"final_response": "ok", **({"pending_steer": leftover} if leftover else {})}
    for _ in range(len(arrivals) + 1):
        pending_event, pending = await _drain(runner, adapter, result)
        result = {"final_response": "ok"}
        if pending_event is None and pending is None:
            break
        got = _took(pending_event, pending)
        assert got == undelivered[:len(got)], f"{pattern}: turn took {got}, oldest waiting {undelivered[0]}"
        undelivered = undelivered[len(got):]
    assert undelivered == []
    assert runner._queue_depth(SK, adapter=adapter) == 0


@pytest.mark.parametrize("pattern", [
    "".join(p) for n in range(1, 5) for p in itertools.product("tdw", repeat=n) if "w" in p])
@pytest.mark.asyncio
async def test_invariant_no_internal_item_starts_while_a_person_message_waits(rig, pattern):
    """Every arrival order of steerable texts (t), queued files (d) and internal wakes (w) during a
    running turn, in steer mode: no internal item starts a turn while an unread person steer or a
    queued person message exists for the session; person messages run oldest first; internal items
    keep their own order and all of them run in the end (nothing starves or drops)."""
    runner, adapter, agent, *_ = rig
    _arm_drain(adapter)
    persons, wakes, steered = [], [], []
    for i, kind in enumerate(pattern):
        mid = f"{kind}{i}"
        if kind == "w":
            runner._queue_or_replace_pending_event(SK, _wake(mid))
            wakes.append(mid)
            continue
        event = _text(mid, mid) if kind == "t" else _document(mid)
        if (await _busy(runner, event, "steer", agent)).steered:
            steered.append(mid)
        persons.append(mid)
    leftover = "\n".join(steered)
    result = {"final_response": "ok", **({"pending_steer": leftover} if leftover else {})}
    person_left, wake_seen = list(persons), []
    for _ in range(len(pattern) + 1):
        pending_event, pending = await _drain(runner, adapter, result)
        result = {"final_response": "ok"}
        if pending_event is None and pending is None:
            break
        if getattr(pending_event, "internal", False):
            assert person_left == [], f"{pattern}: internal {pending_event.message_id} ran while {person_left} waited"
            wake_seen.append(pending_event.message_id)
            continue
        got = _took(pending_event, pending)
        assert got == person_left[:len(got)], f"{pattern}: turn took {got}, oldest waiting {person_left[0]}"
        person_left = person_left[len(got):]
    assert person_left == [] and wake_seen == wakes
    assert runner._queue_depth(SK, adapter=adapter) == 0
