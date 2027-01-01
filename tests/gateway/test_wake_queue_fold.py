"""Card wakes that waited too long in a busy chat's queue leave as one ``[wake digest]``, next (t_9451091e).

12-31: two digests waited over 3 h 40 min in one chat. Its queue gives one item per turn, its turns ran 12 to 62 min,
and a digest starts behind the 8 wakes that made it. Wakes go in through the real admission path (``deliver_wake``)
and come out through the real turn-end drain (``_run_agent_drain_pending``).
"""
from __future__ import annotations

import datetime
import itertools
import json

import pytest
import yaml

from gateway import kanban_wake_freshness as fresh
from gateway import queue_mgmt as qm
from gateway.platforms.base import MessageEvent, MessageType, merge_pending_message_event
from gateway.run_busy import digest_released_wakes
from gateway.wake import deliver_wake
from gateway.wake_kind import DELEGATION, KANBAN, wake_meta
from hermes_constants import get_hermes_home
from tests.gateway.test_wake_budget_and_digest import _busy, _ev, _kanban, _queued, _route, _user


@pytest.fixture(autouse=True)
def _statuses(monkeypatch):
    """Card id -> board status; a card not named here is unread, which counts as live."""
    statuses: dict = {}
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: statuses.get(tid))
    fresh._LOGGED.clear()
    fresh._RELEASED.clear()
    return statuses


def _fold_after(seconds):
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"kanban": {"wake_queue": {"fold_after": seconds}}}))


def _goal(runner, source):
    return runner._synthetic_prompt_event(source, "[Continuing toward your standing goal] x", internal=True,
                                          wake_kind="goal", wake_sub="continue")


def _waited(events, minutes):
    for event in events:
        event.timestamp = datetime.datetime.now() - datetime.timedelta(minutes=minutes)


async def _next(runner, adapter, source, key):
    event, _text = await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, source, key, "sess")
    qm.claim_inflight(runner, key, event)
    return event


async def _turns(runner, adapter, source, key):
    out = []
    while _queued(runner, adapter, key):
        out.append(await _next(runner, adapter, source, key))
    return out


async def _card_wake(adapter, source, card, text, *, entry=None, **meta):
    await deliver_wake(adapter, text=text, source=source, wake_kind=KANBAN, metadata={
        **wake_meta(sub="review", card_id=card), **meta,
        fresh.META_KEY: [fresh.card_entry(None, card, ["review_requested"], 1, text, **(entry or {}))]})


def _rows():
    return [json.loads(line) for p in fresh.release_log_dir().glob("*.jsonl") for line in p.read_text().splitlines()]


async def _replay(minutes):
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(12):
            if i == 3:
                runner._enqueue_fifo(key, _goal(runner, source), adapter)
            await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}\nhandoff {i}")
        _waited(_queued(runner, adapter, key), minutes)
        turns = await _turns(runner, adapter, source, key)
        print("\nTURNS", len(turns), [e.text.split("\n")[0][:40] for e in turns])
        return turns
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_old_wakes_leave_as_one_digest_ahead_of_the_goal_continuation():
    """The replay of the finding: 12 card wakes and a goal continuation took 9 turns, the digest last."""
    digest, goal = await _replay(31)
    assert digest.text.startswith("[wake digest] 12 more cards need you")
    lines = digest.text.splitlines()[2:]
    # A wake that waited in its own slot is there whole. The last five came past the budget: a first line was all they had.
    assert [line.split("): ")[1] for line in lines] == [
        *(f"W{i} · handoff {i}" for i in range(7)), *(f"W{i}" for i in range(7, 12))]
    assert goal.text == "[Continuing toward your standing goal] x"


@pytest.mark.asyncio
async def test_neither_a_goal_continuation_nor_a_wake_starves_when_turns_outlast_the_age():
    """35 min turns, 2 new wakes in each, a continuation always wanted: there is an old wake at every turn end."""
    turn, fold_after = 35, 30
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    born, waits, ran, cards = {}, [], [], itertools.count()
    try:
        for end in range(turn, 9 * turn, turn):   # minutes
            for came in (end - turn, end - 3):
                card = f"t_{next(cards):08x}"
                await _kanban(adapter, source, card, "review", card)
                born[card] = came
                _queued(runner, adapter, key)[-1].timestamp = datetime.datetime.now() - datetime.timedelta(minutes=end - came)
            if not any(e.wake_kind == "goal" for e in _queued(runner, adapter, key)):   # at most one waits
                runner._enqueue_fifo(key, _goal(runner, source), adapter)
            event = await _next(runner, adapter, source, key)
            ran.append("goal" if event.wake_kind == "goal" else "wakes")
            waits += [end - born.pop(card) for card in list(born) if card in event.text]
            for waiting in _queued(runner, adapter, key):
                waiting.timestamp -= datetime.timedelta(minutes=turn)
        print("\nRAN", ran, "longest wait", max(waits))
        assert all("goal" in pair for pair in zip(ran, ran[1:])) and "wakes" in ran
        assert max(waits + [end - came for came in born.values()]) <= fold_after + turn + turn
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_passed_goal_continuation_waits_for_one_digest_not_for_one_per_destination():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._enqueue_fifo(key, _goal(runner, source), adapter)
        for i in range(4):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}", **({"gateway_session_id": "sess-1"} if i > 1 else {}))
        _waited(_queued(runner, adapter, key), 31)
        turns = [await _next(runner, adapter, source, key)]
        _user(runner, key, source, "person")
        turns += await _turns(runner, adapter, source, key)
        assert [e.text.split(" ")[0] for e in turns] == ["[wake", "person", "[Continuing", "[wake"]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_an_old_lone_wake_is_not_passed_by_digests_of_newer_wakes():
    """Prism 89f37ead6d58: alone for its destination it cannot fold, and every fold put a digest ahead of it."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    pinned, cards = {"gateway_session_id": "sess-1"}, itertools.count(1)

    async def two_more():
        for _ in range(2):
            await _card_wake(adapter, source, f"t_{next(cards):08x}", "NEW", **pinned)

    try:
        await two_more()
        await _card_wake(adapter, source, "t_0000000a", "LONE")
        turns = []
        for _ in range(3):
            await two_more()
            _waited(_queued(runner, adapter, key), 31)
            turns.append((await _next(runner, adapter, source, key)).text.split(" ")[0])
        assert turns == ["[wake", "LONE", "[wake"]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_newer_wake_for_a_card_in_a_waiting_fold_keeps_its_handoff():
    """Prism 23196fd1dd41: below the wake budget its own slot would have shown all of it."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(4):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}", **({"gateway_session_id": "sess-1"} if i > 1 else {}))
        _waited(_queued(runner, adapter, key), 31)
        await _next(runner, adapter, source, key)
        await _card_wake(adapter, source, "t_00000002", "Review requested\nHandoff: verify the rollback",
                         gateway_session_id="sess-1")
        [waiting] = await _turns(runner, adapter, source, key)
        assert "): Review requested · Handoff: verify the rollback\n" in waiting.text
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("fold_after, minutes", [(0, 600), (1800, 29)], ids=["off", "not-yet-old"])
async def test_the_order_is_unchanged(fold_after, minutes):
    _fold_after(fold_after)
    turns = await _replay(minutes)
    assert [e.text.split("\n")[0] for e in turns[:-1]] == [
        "W0", "W1", "W2", "[Continuing toward your standing goal] x", "W3", "W4", "W5", "W6"]
    assert turns[-1].text.startswith("[wake digest] 5 more cards need you")


@pytest.mark.asyncio
async def test_the_number_is_read_at_every_turn_end():
    _fold_after(0)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(4):
            await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}")
        _waited(_queued(runner, adapter, key), 11)
        assert (await _next(runner, adapter, source, key)).text == "W0"
        _fold_after(600)
        assert (await _next(runner, adapter, source, key)).text.startswith("[wake digest] 3 more cards")
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_persons_messages_keep_their_turns_and_each_destination_gets_its_digest():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    read = "[boomerang-wake] child surfaced\nfinding 1\nfinding 2"
    try:
        await _card_wake(adapter, source, "t_0000000a", "A1")
        _user(runner, key, source, "first")
        await _card_wake(adapter, source, "t_0000000b", "B1", gateway_session_id="sess-1")
        await _kanban(adapter, source, "t_0000000c", "boomerang", read)
        await _kanban(adapter, source, "t_0000000c", "review", "C2\nhandoff")   # the slot keeps the read below it
        await deliver_wake(adapter, text="BATCH DONE\nresult", source=source, wake_kind=DELEGATION)
        await _card_wake(adapter, source, "t_0000000d", "D1", gateway_session_id="sess-1")
        _user(runner, key, source, "second")
        _waited(_queued(runner, adapter, key), 31)
        first, second, one, two = await _turns(runner, adapter, source, key)
        assert (first.text, second.text) == ("first", "second")
        assert "t_0000000a, t_0000000c" in one.text and "BATCH DONE\nresult" in one.text and one.text.count(read) == 1
        assert "): C2 · handoff\n" in one.text
        assert "t_0000000b, t_0000000d" in two.text and two.metadata["gateway_session_id"] == "sess-1"
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_every_folded_card_has_its_release_row_and_a_closed_card_is_not_shown(_statuses):
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(4):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
        _statuses["t_00000002"] = "done"
        _waited(_queued(runner, adapter, key), 31)
        [digest] = await _turns(runner, adapter, source, key)
        assert digest.text.startswith("[wake digest] 3 more cards") and "t_00000002" not in digest.text
        rows = sorted(_rows(), key=lambda r: r["card"])
        assert [(r["card"], r["action"], r["stage"]) for r in rows] == [
            ("t_00000000", "delivered", "digest"), ("t_00000001", "delivered", "digest"),
            ("t_00000002", "dropped", "fold"), ("t_00000003", "delivered", "digest")]
        assert {(r["message"], r["message_cards"]) for r in rows if r["action"] == "delivered"} == {
            (digest.metadata[fresh.DIGEST_ID_KEY], 3)}
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_stop_during_the_check_leaves_the_queue_as_it_was(monkeypatch):
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(3):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
        _waited(_queued(runner, adapter, key), 31)
        current = [True]
        monkeypatch.setattr(runner, "_run_still_current_fn", lambda *_a: lambda: current[0], raising=False)
        monkeypatch.setattr(fresh, "read_status", lambda *_a: current.__setitem__(0, False))
        assert await runner._run_agent_drain_pending({"final_response": "ok"}, adapter, source, key, "sess") == (None, None)
        assert [e.text for e in _queued(runner, adapter, key)] == ["W0", "W1", "W2"]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_failed_turn_that_lost_the_queue_during_the_check_parks_nothing_in_it(monkeypatch):
    """Prism eef7773768df: its unread internal steer replaced what the next owner had staged in the head slot."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(2):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
        _waited(_queued(runner, adapter, key), 31)
        current, asked = [True], []
        person = MessageEvent(text="person", message_type=MessageType.TEXT, source=source)

        def read_status(_board, card):
            asked.append(card)
            current[0] = False
            adapter._pending_messages[key] = person

        monkeypatch.setattr(runner, "_run_still_current_fn", lambda *_a: lambda: current[0], raising=False)
        monkeypatch.setattr(fresh, "read_status", read_status)
        failed = {"compression_exhausted": True, "pending_steer": "completion", "_pending_steer_internal": True}
        assert await runner._run_agent_drain_pending(failed, adapter, source, key, "sess") == (None, None)
        assert adapter._pending_messages[key] is person
        assert asked == ["t_00000000"]   # Prism 4576bd9de038: no more checks on a queue it lost
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_the_fold_waits_for_a_persons_turn_so_its_digest_is_fresh_and_ahead_of_the_goal(_statuses):
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(3):
            await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
        runner._enqueue_fifo(key, _goal(runner, source), adapter)
        _user(runner, key, source, "person")
        _waited(_queued(runner, adapter, key), 31)
        assert (await _next(runner, adapter, source, key)).text == "person"
        _statuses["t_00000001"] = "done"   # closed while the person's turn ran
        digest, goal = await _turns(runner, adapter, source, key)
        assert digest.text.startswith("[wake digest] 2 more cards") and "t_00000001" not in digest.text
        assert goal.wake_kind == "goal"
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [{"t_0000000a"}, {"t_0000000a", "t_0000000b"}], ids=["one-closed", "all-closed"])
async def test_a_persons_text_that_joins_a_wake_during_the_check_is_kept(monkeypatch, closed):
    """The busy-text debounce appends to the head wake while the worker thread reads the board."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        await _card_wake(adapter, source, "t_0000000a", "A1\n\nB1")
        await _card_wake(adapter, source, "t_0000000c", "C1")
        head = adapter._pending_messages[key]
        head.metadata[fresh.META_KEY] = [fresh.card_entry(None, f"t_0000000{c}", ["review_requested"], 1, f"{c.upper()}1")
                                         for c in "ab"]
        _waited(_queued(runner, adapter, key), 31)
        person = MessageEvent(text="person", message_type=MessageType.TEXT, source=source)

        def read_status(_board, card):
            if not getattr(head, "_absorbed_person_input", False):
                merge_pending_message_event(adapter._pending_messages, key, person, merge_text=True)
            return "done" if card in closed else "review"

        monkeypatch.setattr(fresh, "read_status", read_status)
        first, second = await _turns(runner, adapter, source, key)
        assert first is head and "person" in first.text
        assert second.text == "C1"
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_read_the_fold_leaves_waiting_does_not_count_as_released(_statuses):
    """Its newer copy takes its slot, and would be dropped as a repeat of a read that never ran."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    child = {"entry": {"delegation_id": "del-1", "action": "surface"}}
    try:
        await _card_wake(adapter, source, "t_0000000a", "A1", gateway_session_id="sess-1")
        await _card_wake(adapter, source, "t_0000000b", "B1", gateway_session_id="sess-1")
        await _card_wake(adapter, source, "t_0000000c", "READ", **child)
        await _card_wake(adapter, source, "t_0000000d", "D1")
        _statuses.update({"t_0000000c": "review", "t_0000000d": "done"})
        _waited(_queued(runner, adapter, key), 31)
        assert "t_0000000a, t_0000000b" in (await _next(runner, adapter, source, key)).text
        await _card_wake(adapter, source, "t_0000000c", "READ", **child)
        [turn] = await _turns(runner, adapter, source, key)
        assert turn.text.startswith("READ")
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_new_wake_does_not_jump_the_overflow_when_the_head_slot_is_empty():
    """The depth-cap hand-back empties the slot and promotes nothing (12-31 12:46, t_59c5de6c)."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        for i in range(3):
            await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}")
        assert adapter.get_pending_message(key).text == "W0"
        await _kanban(adapter, source, "t_0000beef", "review", "LATE")
        assert [e.text for e in _queued(runner, adapter, key)] == ["W1", "W2", "LATE"]
        _user(runner, key, source, "person")
        assert [e.text for e in await _turns(runner, adapter, source, key)] == ["person", "W1", "W2", "LATE"]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_goal_continuation_is_never_folded():
    """By a /stop release, or past the wake budget, where a restart's replay can bring one."""
    runner, adapter, source, key = _route()
    goal = _goal(runner, source)
    a, b = _ev("a", "t_0000000a"), _ev("b", "t_0000000b")
    a.source = b.source = source
    out = digest_released_wakes([a, goal, b])
    assert len(out) == 2 and out[1] is goal and "standing goal" not in out[0].text
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        await _kanban(adapter, source, "t_00000001", "review", "W1")
        runner._queue_or_replace_pending_event(key, goal)
        assert _queued(runner, adapter, key)[1] is goal and goal._gateway_accepted is True
    finally:
        release.set()
        await adapter.disconnect()
