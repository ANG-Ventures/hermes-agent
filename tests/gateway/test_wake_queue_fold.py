"""Card wakes that waited too long in a busy chat's queue leave as one ``[wake digest]``, next (t_9451091e).

12-31: two digests waited over 3 h 40 min in one chat. Its queue gives one item per turn, its turns ran 12 to 62 min,
and a digest starts behind the 8 wakes that made it. Wakes go in through the real admission path (``deliver_wake``)
and come out through the real turn-end drain (``_run_agent_drain_pending``).
"""
from __future__ import annotations

import asyncio
import datetime
import itertools
import json
import threading

import pytest
import pytest_asyncio
import yaml

from gateway import kanban_wake_freshness as fresh
from gateway import queue_mgmt as qm
from gateway import wake_queue_fold
from gateway.platforms.base import MessageEvent
from gateway.run_busy import digest_released_wakes
from gateway.wake import deliver_wake
from gateway.wake_kind import DELEGATION, KANBAN, wake_meta
from hermes_constants import get_hermes_home
from tests.gateway.test_wake_budget_and_digest import _busy, _ev, _kanban, _queued, _route, _user


@pytest.fixture(autouse=True)
def _fold_is_on(monkeypatch):
    monkeypatch.setattr(fresh, "read_status", lambda board, tid: None)   # unread: the card counts as live
    fresh._LOGGED.clear()
    fresh._RELEASED.clear()
    _fold_after(1800)


@pytest_asyncio.fixture
async def chat():
    """A chat whose turn runs: what comes waits in its queue."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    yield runner, adapter, source, key
    release.set()
    await adapter.disconnect()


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


async def _card_wake(adapter, source, card, text, **meta):
    await deliver_wake(adapter, text=text, source=source, wake_kind=KANBAN, metadata={
        **wake_meta(sub="review", card_id=card), **meta,
        fresh.META_KEY: [fresh.card_entry(None, card, ["review_requested"], 1, text)]})


def _rows():
    return [json.loads(line) for p in fresh.release_log_dir().glob("*.jsonl") for line in p.read_text().splitlines()]


async def _replay(chat, minutes):
    runner, adapter, source, key = chat
    for i in range(12):
        if i == 3:
            runner._enqueue_fifo(key, _goal(runner, source), adapter)
        await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}\nhandoff {i}")
    _waited(_queued(runner, adapter, key), minutes)
    turns = await _turns(runner, adapter, source, key)
    print("\nTURNS", len(turns), [e.text.split("\n")[0][:40] for e in turns])
    return turns


@pytest.mark.asyncio
async def test_old_wakes_leave_as_one_digest_ahead_of_the_goal_continuation(chat):
    """The replay of the finding: 12 card wakes and a goal continuation took 9 turns, the digest last."""
    digest, goal = await _replay(chat, 31)
    assert digest.text.startswith("[wake digest] 12 more cards need you")
    lines = digest.text.splitlines()[2:]
    # A wake that waited in its own slot is there whole. The last five came past the budget: a first line was all they had.
    assert [line.split("): ")[1] for line in lines] == [
        *(f"W{i} · handoff {i}" for i in range(7)), *(f"W{i}" for i in range(7, 12))]
    assert goal.text == "[Continuing toward your standing goal] x"


@pytest.mark.asyncio
async def test_neither_a_goal_continuation_nor_a_wake_starves_when_turns_outlast_the_age(chat):
    """35 min turns, 2 new wakes in each, a continuation always wanted: there is an old wake at every turn end."""
    turn, fold_after = 35, 30
    runner, adapter, source, key = chat
    born, waits, ran, cards = {}, [], [], itertools.count()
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


@pytest.mark.asyncio
async def test_a_passed_goal_continuation_waits_for_one_digest_not_for_one_per_destination(chat):
    runner, adapter, source, key = chat
    runner._enqueue_fifo(key, _goal(runner, source), adapter)
    for i in range(4):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}", **({"gateway_session_id": "sess-1"} if i > 1 else {}))
    _waited(_queued(runner, adapter, key), 31)
    turns = [await _next(runner, adapter, source, key)]
    _user(runner, key, source, "person")
    turns += await _turns(runner, adapter, source, key)
    assert [e.text.split(" ")[0] for e in turns] == ["[wake", "person", "[Continuing", "[wake"]


@pytest.mark.asyncio
async def test_an_old_lone_wake_is_not_passed_by_digests_of_newer_wakes(chat):
    """Prism 89f37ead6d58: alone for its destination it cannot fold, and every fold put a digest ahead of it."""
    runner, adapter, source, key = chat
    pinned, cards = {"gateway_session_id": "sess-1"}, itertools.count(1)

    async def two_more():
        for _ in range(2):
            await _card_wake(adapter, source, f"t_{next(cards):08x}", "NEW", **pinned)

    await two_more()
    await _card_wake(adapter, source, "t_0000000a", "LONE")
    turns = []
    for _ in range(3):
        await two_more()
        _waited(_queued(runner, adapter, key), 31)
        turns.append((await _next(runner, adapter, source, key)).text.split(" ")[0])
    assert turns == ["[wake", "LONE", "[wake"]


@pytest.mark.asyncio
async def test_a_newer_wake_for_a_card_in_a_waiting_fold_keeps_its_handoff(chat):
    """Prism 23196fd1dd41: below the wake budget its own slot would have shown all of it."""
    runner, adapter, source, key = chat
    for i in range(4):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}", **({"gateway_session_id": "sess-1"} if i > 1 else {}))
    _waited(_queued(runner, adapter, key), 31)
    await _next(runner, adapter, source, key)
    await _card_wake(adapter, source, "t_00000002", "Review requested\nHandoff: verify the rollback",
                     gateway_session_id="sess-1")
    [waiting] = await _turns(runner, adapter, source, key)
    assert "): Review requested · Handoff: verify the rollback\n" in waiting.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fold_after, minutes", [(None, 600), (0, 600), (1800, 29)], ids=["default-off", "off", "not-yet-old"])
async def test_the_order_is_unchanged(chat, fold_after, minutes):
    if fold_after is None:
        (get_hermes_home() / "config.yaml").unlink()
    else:
        _fold_after(fold_after)
    turns = await _replay(chat, minutes)
    assert [e.text.split("\n")[0] for e in turns[:-1]] == [
        "W0", "W1", "W2", "[Continuing toward your standing goal] x", "W3", "W4", "W5", "W6"]
    assert turns[-1].text.startswith("[wake digest] 5 more cards need you")


@pytest.mark.asyncio
async def test_the_number_is_read_at_every_turn_end(chat):
    _fold_after(0)
    runner, adapter, source, key = chat
    for i in range(4):
        await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}")
    _waited(_queued(runner, adapter, key), 11)
    assert (await _next(runner, adapter, source, key)).text == "W0"
    _fold_after(600)
    assert (await _next(runner, adapter, source, key)).text.startswith("[wake digest] 3 more cards")

@pytest.mark.asyncio
async def test_a_goal_continuation_goes_first_only_once_a_digest_had_its_turn(chat):
    """Prism 446777daaf13: the plugin message ran, and the continuation then passed the digest that still waited."""
    runner, adapter, source, key = chat
    plugin = MessageEvent(text="plugin", source=source, internal=True, metadata={"hermes_plugin_id": "p"})
    runner._enqueue_fifo(key, plugin, adapter)
    for i in range(2):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    runner._enqueue_fifo(key, _goal(runner, source), adapter)
    _waited(_queued(runner, adapter, key), 31)
    assert [e.text.split(" ")[0] for e in await _turns(runner, adapter, source, key)] == [
        "plugin", "[wake", "[Continuing"]


@pytest.mark.asyncio
async def test_a_person_in_the_queue_means_no_fold(chat):
    runner, adapter, source, key = chat
    for i in range(3):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    runner._enqueue_fifo(key, _goal(runner, source), adapter)
    _user(runner, key, source, "person")
    wakes = _queued(runner, adapter, key)[:4]
    _waited(_queued(runner, adapter, key), 31)
    assert (await _next(runner, adapter, source, key)).text == "person"
    left = _queued(runner, adapter, key)
    assert len(left) == 4 and all(a is b for a, b in zip(left, wakes))   # main's order, the same events
    assert [e.text.split(" ")[0] for e in await _turns(runner, adapter, source, key)] == ["[wake", "[Continuing"]


@pytest.mark.asyncio
async def test_a_persons_messages_keep_their_turns_and_each_destination_gets_its_digest(chat):
    runner, adapter, source, key = chat
    read = "[boomerang-wake] child surfaced\nfinding 1\nfinding 2"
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


@pytest.mark.asyncio
async def test_every_folded_card_has_its_release_row(chat):
    runner, adapter, source, key = chat
    for i in range(3):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    _waited(_queued(runner, adapter, key), 31)
    [digest] = await _turns(runner, adapter, source, key)
    assert runner._session_state(key).conversation.inflight_followup is None   # or a later /stop queues it twice
    assert sorted((r["card"], r["action"], r["stage"], r["message"]) for r in _rows()) == [
        (f"t_{i:08x}", "delivered", "digest", digest.metadata[fresh.DIGEST_ID_KEY]) for i in range(3)]


async def _interrupted_drain(runner, adapter, source, key, result, monkeypatch, where, name, command, *, cancel=False):
    """The turn-end drain, with *command* arriving while the worker thread is in ``where.name``. *cancel*: then the
    adapter cancels the drain before the thread returns, as it does for an accepted command."""
    entered, go, real = threading.Event(), threading.Event(), getattr(where, name)

    def blocked(*args):
        entered.set()
        go.wait(5)
        return real(*args)

    monkeypatch.setattr(where, name, blocked)
    generation = runner._begin_turn_run_generation(key)
    drain = asyncio.create_task(runner._run_agent_drain_pending(
        result, adapter, source, key, "sess", run_generation=generation))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if command == "newer_turn":
            runner._begin_turn_run_generation(key)
        elif command:
            await runner._interrupt_and_clear_session(
                key, source, interrupt_reason="x", invalidation_reason=command, release_running_state=False)
        if cancel:
            drain.cancel()
            with pytest.raises(asyncio.CancelledError):
                await drain
            return None, None
    finally:
        go.set()
    return await drain


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["stop_command", "new_command", "newer_turn"])
async def test_a_stop_while_the_digest_is_checked_loses_no_wake(chat, monkeypatch, command):
    """Prism eef7773768df: the digest had left the queue and was in no store. /new keeps a wake in the queue."""
    runner, adapter, source, key = chat
    for i in range(2):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    runner._enqueue_fifo(key, _goal(runner, source), adapter)
    _waited(_queued(runner, adapter, key), 31)
    assert await _interrupted_drain(runner, adapter, source, key, {"final_response": "ok"}, monkeypatch,
                                    fresh, "read_status", command) == (None, None)
    held, active = qm.held_list(runner, key) or [], _queued(runner, adapter, key)
    digest, _goal_turn = held if command == "stop_command" else active
    assert "t_00000000, t_00000001" in digest.text and len(held) + len(active) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["read-returns", "drain-cancelled"])
@pytest.mark.parametrize("command", ["stop_command", "new_command", "newer_turn", None])
@pytest.mark.parametrize("fold_after, steer", [(0, {}), (1800, {"pending_steer": "JOB", "_pending_steer_internal": True})],
                         ids=["fold-off", "unread-job-result"])
@pytest.mark.parametrize("wakes", [1, 2])
async def test_a_stop_while_a_lone_wake_is_checked_loses_nothing(
        chat, monkeypatch, wakes, command, fold_after, steer, cancel):
    """Prism 2db2c7715485, 55d17b38f218: a wake that leaves on its own had left the queue too, and the unread job
    result was only in the turn's result; a cancelled drain handed neither back."""
    if command is None and not cancel:
        pytest.skip("nothing ends the drain")
    _fold_after(fold_after)
    runner, adapter, source, key = chat
    for i in range(wakes):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    _waited(_queued(runner, adapter, key), 31)
    assert await _interrupted_drain(runner, adapter, source, key, {"final_response": "ok", **steer}, monkeypatch,
                                    fresh, "read_status", command, cancel=cancel) == (None, None)
    if command == "new_command":
        runner._clear_conversation_scope(key, reason="session_reset")   # the reset that follows
    left = [e.text for e in (qm.held_list(runner, key) or []) + _queued(runner, adapter, key)]
    assert left == [*(f"W{i}" for i in range(wakes)), *(["JOB"] if steer else [])]
    assert runner._session_state(key).conversation.inflight_followup is None


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["stop_command", "new_command", "newer_turn"])
async def test_a_stop_after_the_check_puts_the_wake_back_once(chat, command):
    """The first reply is still being sent: the command puts the wake back, the superseded turn not again."""
    runner, adapter, source, key = chat
    for i in range(2):
        await _card_wake(adapter, source, f"t_{i:08x}", f"W{i}")
    generation = runner._begin_turn_run_generation(key)
    event, _text = await runner._run_agent_drain_pending(
        {"final_response": "ok"}, adapter, source, key, "sess", run_generation=generation)
    if command == "newer_turn":
        runner._begin_turn_run_generation(key)
    else:
        await runner._interrupt_and_clear_session(
            key, source, interrupt_reason="x", invalidation_reason=command, release_running_state=False)
    assert runner._followup_superseded(key, generation, event)
    assert not qm.claim_inflight(runner, key, event)   # it waits in a store: this turn must not run it too
    assert [e.text for e in (qm.held_list(runner, key) or []) + _queued(runner, adapter, key)] == ["W0", "W1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command, left", [("stop_command", ["steer", "W"]), ("new_command", ["W"])])   # /new drops people's
async def test_a_stop_while_the_number_is_read_leaves_the_queue_to_it(chat, monkeypatch, command, left):
    runner, adapter, source, key = chat
    await _card_wake(adapter, source, "t_0000000a", "W")
    assert await _interrupted_drain(
        runner, adapter, source, key, {"final_response": "ok", "pending_steer": "steer"}, monkeypatch,
        wake_queue_fold, "read_fold_after", command) == (None, None)
    queue = qm.held_list(runner, key) if command == "stop_command" else _queued(runner, adapter, key)
    assert [e.text for e in queue] == left


_JOB = {"final_response": "ok", "pending_steer": "LOOSE", "_pending_steer_internal": True}
_CUT = {"final_response": "ok", "interrupted": True, "interrupt_message": "LOOSE"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["stop_command", "new_command", "newer_turn"])
@pytest.mark.parametrize("result, queued, restarting", [
    (_JOB, 0, False), (_JOB, 2, False),
    ({"final_response": "ok", "pending_steer": "LOOSE"}, 0, True), (_CUT, 0, True),
], ids=["job-result", "job-result-behind-wakes", "steer-in-restart", "interrupt-text-in-restart"])
async def test_text_that_only_the_result_has_survives_a_stop_at_the_drains_first_await(
        chat, monkeypatch, command, result, queued, restarting):
    """The drain awaited the number with this text in no queue; superseded there, it returned nothing (t_3e4086a6)."""
    runner, adapter, source, key = chat
    for i in range(queued):
        await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}")   # names no card to check: no later await
    spooled = []

    async def spool(_key, event, pending, *_args, **_kwargs):
        spooled.append(event.text if event else pending)

    monkeypatch.setattr(runner, "_preserve_followup_across_restart", spool)
    runner._draining = restarting
    generation = runner._begin_turn_run_generation(key)
    drain = asyncio.create_task(runner._run_agent_drain_pending(
        dict(result), adapter, source, key, "sess", run_generation=generation))
    await asyncio.sleep(0)   # to its first await, or its end
    if command == "newer_turn":
        runner._begin_turn_run_generation(key)
    else:
        await runner._interrupt_and_clear_session(
            key, source, interrupt_reason="x", invalidation_reason=command, release_running_state=False)
    event, text = await drain
    if event or text:
        assert runner._followup_superseded(key, generation, event)   # the caller's next step
    kept = [e.text for e in (qm.held_list(runner, key) or []) + _queued(runner, adapter, key)] + spooled
    assert sorted(kept) == ["LOOSE", *(f"W{i}" for i in range(queued))]


@pytest.mark.asyncio
async def test_a_new_wake_does_not_jump_the_overflow_when_the_head_slot_is_empty(chat):
    """The depth-cap hand-back empties the slot and promotes nothing (12-31 12:46, t_59c5de6c)."""
    runner, adapter, source, key = chat
    for i in range(3):
        await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}")
    assert adapter.get_pending_message(key).text == "W0"
    await _kanban(adapter, source, "t_0000beef", "review", "LATE")
    assert [e.text for e in _queued(runner, adapter, key)] == ["W1", "W2", "LATE"]
    _user(runner, key, source, "person")
    assert [e.text for e in await _turns(runner, adapter, source, key)] == ["person", "W1", "W2", "LATE"]


@pytest.mark.asyncio
async def test_a_goal_continuation_is_never_folded(chat):
    """By a /stop release, or past the wake budget, where a restart's replay can bring one."""
    runner, adapter, source, key = chat
    goal = _goal(runner, source)
    a, b = _ev("a", "t_0000000a"), _ev("b", "t_0000000b")
    a.source = b.source = source
    out = digest_released_wakes([a, goal, b])
    assert len(out) == 2 and out[1] is goal and "standing goal" not in out[0].text
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    await _kanban(adapter, source, "t_00000001", "review", "W1")
    runner._queue_or_replace_pending_event(key, goal)
    assert _queued(runner, adapter, key)[1] is goal and goal._gateway_accepted is True
