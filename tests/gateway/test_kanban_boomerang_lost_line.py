"""t_42fb9f29: the chat line of a wake whose helper gave no result says lost only when the wake was not delivered.
t_14c4efd2: it also says when a later wake of the card is open, and is posted at once whatever that wake does.
t_b43bcc62: a wake the session accepted is "handed over", never "delivered": nothing here proves that a turn ran."""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_queue as wq
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_results import run_as_claimed
from hermes_cli import kanban_db as kb
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom

env = boom.env   # the fixture


@pytest.mark.parametrize("stop_file", [False, True])
@pytest.mark.parametrize("failed_part", ["turn", "line"])
def test_lost_resurface_failed_send_is_queued_and_delivered_once_by_reconcile(env, failed_part, stop_file):
    """t_525de3f0 item 1 + 3: a lost re-surface whose first send fails stays in the pending-handback
    queue; the next reconcile delivers it exactly once, also with the kill switch on (every wake
    surfaces, no new child)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    setattr(env["adapter"], "fail_turns" if failed_part == "turn" else "fail_sends", 1)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    state = ah.BoomerangWakeState()
    assert state.handbacks()[entry["delegation_id"]]["parts"] == [failed_part]
    if stop_file:
        boom._config(False)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    assert env["adapter"].sent == [   # the line is posted once, and says what was true when it was posted
        f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"
        if failed_part == "turn" else
        f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"]
    assert state.handbacks() == {}
    assert state.get_claim(entry["key"])["resurface_delivered"] is True
    assert len(env["dispatched"]) == 1


@pytest.mark.parametrize("refused", [False, True])
def test_a_wake_of_a_busy_session_never_says_failed_and_its_line_is_logged(env, caplog, refused):
    """t_afe3da49: a handover refused once is tried again, so "boomerang-wake failed" was false; and a line that was
    posted left no trace in the log (12-31: which of the two went out could not be told from it)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid)
    env["adapter"].fail_turns = int(refused)

    async def busy(*_args, **_kw):
        raise ah.ParentStillBusy(300.0)

    env["monkeypatch"].setattr(ah, "parent_resolver", busy)
    with caplog.at_level("INFO", logger="gateway.kanban_boomerang_wake"):
        asyncio.run(boom._REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    line = (f"boomerang-wake {tid}: no helper ran (this session was busy for 300 s); "
            + ("the wake is not handed over yet" if refused else f"{wq.HANDED_OVER} here instead; whether a turn ran "
                                                                 "on it is not known"))
    assert env["adapter"].sent == [line]
    assert (f"kanban boomerang-wake: line for {tid} posted: 'boomerang-wake', wake handed over: "
            + ("not said" if refused else "yes")) in caplog.messages
    asyncio.run(ah.reconcile(env["runner"]))
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]   # the wake carried on either way


@pytest.mark.parametrize("reason, cause", [
    ("child failed: dispatch failed: no usable lane", "no usable lane"),
    ("child failed: rate_limit", "rate_limit"),
    ("child timeout: 900 s", "child timeout: 900 s"),
    ("child failed: ", "no reason given"),
])
@pytest.mark.parametrize("turn", ["accepted", "accepted, line for another chat", "still owed", "given up on"])
def test_a_helper_that_failed_is_a_failed_wake_only_once_the_wake_was_given_up_on(env, reason, cause, turn):
    """t_24fbef58: the chat got "boomerang-wake failed" and then the original wake, so the work carried on."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = int(turn == "still owed")
    if turn == "given up on":
        async def refuse(*_args):
            ah._SEND_FAILURE.get({}).update(error="no", permanent=True)
            return False
        env["monkeypatch"].setattr(ah, "resurface", refuse)
    if turn == "accepted, line for another chat":
        env["monkeypatch"].setattr(wq, "_route_is_home", lambda *_a: False)
    asyncio.run(ah._fail(env["runner"], entry, reason, ah.BoomerangWakeState(), fork_died=True))
    why, unknown = f"boomerang-wake {tid}: no helper handled it ({cause}); ", "; whether a turn ran on it is not known"
    assert env["adapter"].sent == [{
        "accepted": why + "the wake was handed over here instead" + unknown,
        "accepted, line for another chat": why + "the wake was handed over to the card's owner session, not to this chat"
                                           + unknown,
        "still owed": why + "the wake is not handed over yet",
        "given up on": f"⚠️ boomerang-wake failed {tid}: {reason}"}[turn]]
    asyncio.run(ah.reconcile(env["runner"]))
    assert [t.text for t in env["adapter"].handled] == ([] if turn == "given up on" else [f"Task {tid} wake"])
    assert len(env["adapter"].sent) == 1


@pytest.mark.parametrize("why", ["ended", "permanent", "busy"])
def test_a_busy_sessions_line_says_failed_once_the_wake_can_no_longer_be_handed_over(env, why):
    """The line goes out in the same pass that learns the turn has nowhere to land."""
    tid = boom._card(env)
    row = {"task_id": tid, "board": None, "route": {"platform": "discord", "chat_id": "c1"}, "parts": ["turn", "line"],
           "home_sid": "gone", "turn": "wake", "action": "land", "created_at": time.time(),
           "line": f"⚠️ boomerang-wake failed {tid}: busy", **wq.no_helper_lines(tid, "busy", 300.0)}

    async def refuse(*_args):
        ah._SEND_FAILURE.get({}).update(error="no", permanent=why == "permanent")
        return False

    env["monkeypatch"].setattr(ah, "resurface", refuse)
    env["monkeypatch"].setattr(ah, "_ended_home", lambda *_a: {"end_reason": "closed"} if why == "ended" else None)
    asyncio.run(ah._deliver_one(env["runner"], ah.BoomerangWakeState(), "del-1", row, backoff=True))
    assert env["adapter"].sent == [row["owed_line"] if why == "busy" else row["line"]]


@pytest.mark.parametrize("reason, delivered, line", [
    ("gateway restart, retry spent", True,
     "boomerang-wake {tid}: helper cut by a gateway restart (retry spent); " + boom.HANDED_OVER),
    ("gateway restart, redispatch failed", False,
     "⚠️ boomerang-wake lost {tid} (reason: gateway restart, redispatch failed); the wake was NOT delivered"),
    ("timeout", True, "boomerang-wake {tid}: no helper result (timeout); " + boom.HANDED_OVER),
    ("timeout", False, "⚠️ boomerang-wake lost {tid} (reason: timeout)"),
])
def test_lost_line_says_whether_the_wake_was_delivered(env, caplog, reason, delivered, line):
    """t_42fb9f29: "lost" with a warning sign only when the owner session did not get the wake. The log line,
    which scripts read, is the same in both cases."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = 0 if delivered else 1
    with caplog.at_level("INFO", logger="gateway.kanban_boomerang_wake"):
        asyncio.run(ah._lost(env["runner"], entry, reason, ah.BoomerangWakeState()))
    assert env["adapter"].sent == [line.format(tid=tid)]
    assert [t.text for t in env["adapter"].handled] == ([f"Task {tid} wake"] if delivered else [])
    assert (f"kanban boomerang-wake: {tid} lost reason={reason} resurfaced delivered={delivered} "
            f"delegation={entry['delegation_id']}") in caplog.messages


@pytest.mark.parametrize("home_gone", [False, True])
@pytest.mark.parametrize("line_retried", [False, True])
def test_a_subscribed_chat_that_is_not_the_owners_is_not_told_it_has_the_wake(env, monkeypatch, line_retried, home_gone):
    """Prism d7b5cdb7cf11: the line goes to the claim's route, the wake to the card's home. Neither route changes."""
    owner = env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id="1553876718639390763", chat_type="group", user_id=boom.HUMAN))
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, home_sid=owner.session_key)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    env["adapter"].fail_sends = int(line_retried)
    chats, send, admit = [], env["adapter"].send, ah.resurface

    async def spy(chat_id, *args, **kw):
        chats.append(chat_id)
        return await send(chat_id, *args, **kw)

    async def turn_then_home_gone(*args, **kw):
        ok = await admit(*args, **kw)
        if home_gone:   # after the turn's receipt
            monkeypatch.setattr(ah, "_entry_home", lambda *_a: None)
        return ok

    monkeypatch.setattr(env["adapter"], "send", spy)
    monkeypatch.setattr(ah, "resurface", turn_then_home_gone)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    asyncio.run(ah.reconcile(env["runner"]))
    assert [(t.text, t.source.chat_id) for t in env["adapter"].handled] == [(f"Task {tid} wake", owner.origin.chat_id)]
    assert env["adapter"].sent == [f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was "
                                   "handed over to the card's owner session, not to this chat; whether a turn ran on it is not known"]
    assert set(chats) == {boom.CHAT}
    assert ah.BoomerangWakeState().handbacks() == {}


def _two_wakes(env):
    """One card with the claims of two events, both children running."""
    tid = boom._card(env)
    boom._worker_close(tid)
    first = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "completed", {})
    return tid, first, boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)


@pytest.mark.parametrize("turn_refused", [False, True])
def test_the_recorded_restart_says_a_later_wake_is_queued(env, turn_refused):
    """2026-12-30 03:48, t_2c73d6d7: a restart cut two helpers of one card. The first wake got the card's one retry and
    waited in the queue, so the second was `retry spent` and re-surfaced (delivered=True); 0.3 s later the retry
    started. The chat was told `lost` and nothing about the retry."""
    tid, first, second = _two_wakes(env)
    boom._kill(env, first)
    boom._kill(env, second)
    env["adapter"].fail_turns = int(turn_refused)
    assert boom._reconcile(env) == 2
    assert env["dispatched"][-1]["key"] == f"{first['key']}#restart1"
    line = (f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered" if turn_refused
            else f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}")
    assert env["adapter"].sent == [f"{line}; a later wake for this card is queued"]
    boom._reconcile(env)   # a refused turn is still owed; the line is not
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"] and len(env["adapter"].sent) == 1


@pytest.mark.parametrize("lost, other, says", [
    ("first", {"state": "claimed"}, "; a later wake for this card is queued"),
    ("first", {"state": "running"}, "; a later wake for this card has started"),
    ("first", {"state": "terminal", "outcome": "surfaced", "resurface_delivered": True}, ""),
    ("second", {"state": "running"}, ""),   # the other wake is the earlier one
    ("first", None, ""),   # the claims cannot be read
])
def test_another_wake_of_the_card_never_removes_the_line(env, monkeypatch, lost, other, says):
    tid, *pair = _two_wakes(env)
    mine, its = pair if lost == "first" else pair[::-1]
    state = ah.BoomerangWakeState()
    if other:
        state.update_claim(its["key"], **other)
    else:
        monkeypatch.setattr(ah.BoomerangWakeState, "claims", lambda _self: 1 / 0)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], mine, "timeout", state))
    assert env["adapter"].sent == [f"⚠️ boomerang-wake lost {tid} (reason: timeout){says}"]


@pytest.mark.parametrize("turn, says", [
    ("ran", f"boomerang-wake {{tid}}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"),
    ("never ran", f"boomerang-wake {{tid}}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"),
    ("refused", "⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"),
])
def test_an_accepted_wake_is_handed_over_whether_or_not_its_turn_ran(env, monkeypatch, turn, says):
    """The line is posted by the same reconcile in every case; only a refusal changes its words."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    adapter, admit, ran = env["adapter"], env["adapter"].handle_message, []
    adapter.fail_turns = int(turn == "refused")

    async def handle(event):
        await admit(event)
        if turn == "ran":
            agent = SimpleNamespace(run_conversation=lambda text: ran.append(text) or {"api_calls": 1, "completed": True})
            token = _SESSION_TURN_EVENT.set(event)
            try:
                run_as_claimed(agent, event.text, {})
            finally:
                _SESSION_TURN_EVENT.reset(token)

    monkeypatch.setattr(adapter, "handle_message", handle)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    assert ran == ([f"Task {tid} wake"] if turn == "ran" else [])
    assert adapter.sent == [says.format(tid=tid)]


OLD = "boomerang-wake t_1: helper cut by a gateway restart (retry spent); the wake was delivered to "
ROWS = {
    "cut": wq.lost_lines("t_1", "gateway restart, retry spent"),
    "no result": wq.lost_lines("t_1", "timeout"),
    "stored before t_b43bcc62": {**wq.lost_lines("t_1", "gateway restart, retry spent"),
                                 "delivered_line": OLD + "this session",
                                 "delivered_away_line": OLD + "the card's owner session, not to this chat"},
    "busy": wq.no_helper_lines("t_1", "child failed: dispatch failed: busy", 300.0),
    "not handled": wq.no_helper_lines("t_1", "child failed: rate_limit"),
    "busy, stored before t_b43bcc62": {
        "line": "⚠️ boomerang-wake failed t_1: busy",
        "delivered_line": "boomerang-wake t_1: no helper ran (this session was busy for 300 s); the wake was delivered "
                          "here instead"},
}


@pytest.mark.parametrize("later", ["", "; a later wake for this card is queued"])
@pytest.mark.parametrize("home", [True, False, None])   # None: not read
@pytest.mark.parametrize("row", ROWS)
def test_no_line_of_an_accepted_wake_says_delivered(monkeypatch, row, home, later):
    """``send_part`` is the only sender of these lines, so this holds for every row that can reach a chat."""
    def is_home(*_args):
        if home is None:
            raise OSError("no board")
        return home

    monkeypatch.setattr(wq, "_route_is_home", is_home)
    monkeypatch.setattr(wq, "_later_wake", lambda *_a: later)
    post = AsyncMock(return_value=True)
    monkeypatch.setattr(ah, "post_line", post)
    handback = {"task_id": "t_1", "delegation_id": "d", **ROWS[row]}
    assert asyncio.run(wq.send_part(None, None, handback, ah.PART_LINE, {}, handled=False, arrived=True, turn_failure=None))
    text = post.await_args.args[2]
    assert "delivered" not in text.lower()
    assert "the wake was handed over" in text and "; whether a turn ran on it is not known" in text


@pytest.mark.parametrize("read", ["_route_is_home", "_later_wake"])
def test_a_board_that_does_not_answer_does_not_hold_the_line(env, monkeypatch, read):
    """With ``records.owed_wakes`` on, both reads can ask a board on another computer (ssh, up to 600 s each)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    answer, posted_first, send = threading.Event(), [], env["adapter"].send

    def hangs(*_args):
        answer.wait(30)
        return True if read == "_route_is_home" else "; late"

    async def post(*args, **kw):
        posted_first.append(not answer.is_set())
        answer.set()   # so that the loop can close
        return await send(*args, **kw)

    hangs.__name__ = read
    monkeypatch.setattr(wq, read, hangs)
    monkeypatch.setattr(wq, "WORDING_WAIT_S", 0.05)
    monkeypatch.setattr(env["adapter"], "send", post)
    asyncio.run(ah._lost(env["runner"], entry, "timeout", ah.BoomerangWakeState()))
    where = "" if read == "_route_is_home" else " to this session"   # unread: the line names no session
    assert env["adapter"].sent == [f"boomerang-wake {tid}: no helper result (timeout); the wake was handed over"
                                   f"{where}; whether a turn ran on it is not known"]
    assert posted_first == [True]


def test_a_read_that_never_returns_keeps_one_thread_and_no_later_line_waits_for_it(monkeypatch):
    """Prism 06d30d8e3226: the wait ends, the read does not, so a second line must not start or await another."""
    release, started, waits = threading.Event(), [], []

    def hangs(*_args):
        started.append(threading.current_thread())
        release.wait(30)
        return True

    async def lines():
        for _ in range(5):
            began = time.monotonic()
            await wq.send_part(None, None, {"task_id": "t_1", "delegation_id": "d", **ROWS["cut"]}, ah.PART_LINE, {},
                               handled=False, arrived=True, turn_failure=None)
            waits.append(time.monotonic() - began)

    monkeypatch.setattr(wq, "_route_is_home", hangs)
    monkeypatch.setattr(wq, "_later_wake", hangs)
    monkeypatch.setattr(wq, "WORDING_WAIT_S", 1.0)
    post = AsyncMock(return_value=True)
    monkeypatch.setattr(ah, "post_line", post)
    try:
        asyncio.run(lines())
        assert len(started) == 1
        assert [c.args[2] for c in post.await_args_list] == [
            "boomerang-wake t_1: helper cut by a gateway restart (retry spent); the wake was handed over; whether a turn "
            "ran on it is not known"] * 5
        assert sum(waits) < 2.0   # one wait in all, not one for each read
    finally:
        release.set()
    wq._unanswered.result(5)
    monkeypatch.setattr(wq, "_route_is_home", lambda *_a: True)
    monkeypatch.setattr(wq, "_later_wake", lambda *_a: "")
    asyncio.run(lines())   # it ended: the next line reads again
    assert post.await_args.args[2].endswith(boom.HANDED_OVER)


def test_twenty_lines_at_once_share_one_read_that_never_returns(monkeypatch):
    release, started = threading.Event(), []

    def hangs(*_args):
        started.append(threading.current_thread())
        release.wait(30)

    async def lines():
        began = time.monotonic()
        await asyncio.gather(*(wq.send_part(
            None, None, {"task_id": f"t_{n}", "delegation_id": "d", **wq.lost_lines(f"t_{n}", "timeout")}, ah.PART_LINE, {},
            handled=False, arrived=True, turn_failure=None) for n in range(20)))
        return time.monotonic() - began

    monkeypatch.setattr(wq, "_route_is_home", hangs)
    monkeypatch.setattr(wq, "_later_wake", hangs)
    monkeypatch.setattr(wq, "WORDING_WAIT_S", 1.0)
    post = AsyncMock(return_value=True)
    monkeypatch.setattr(ah, "post_line", post)
    try:
        took = asyncio.run(lines())
        assert sorted(c.args[2] for c in post.await_args_list) == sorted(
            f"boomerang-wake t_{n}: no helper result (timeout); the wake was handed over; whether a turn ran on it is not known"
            for n in range(20))
        assert len(started) == 1
        assert len([t for t in threading.enumerate() if t.name.startswith("wake-line-read")]) == 1
        assert took < 10.0   # they wait side by side, not one after another
    finally:
        release.set()
    wq._unanswered.result(5)


@pytest.mark.parametrize("call", ["reconcile", "dispatch"])
def test_a_slow_board_read_that_holds_the_state_lock_does_not_stop_the_loop(env, call):
    """t_5d874120: both built their state object on the loop, and building it takes ``_LOCK``."""
    tid = boom._card(env)
    boom._worker_close(tid)
    boom._kill(env, boom._claimed_entry(env, tid, state=ah.STATE_RUNNING))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "completed", {})
        event = kb.list_events(conn, tid)[-1]
    held, release = threading.Event(), threading.Event()

    def slow_read():
        with ah._LOCK:
            held.set()
            release.wait(5)   # a loop that is stopped cannot set it

    async def go():
        ah._INFLIGHT.clear()
        if call == "reconcile":
            work = asyncio.ensure_future(ah.reconcile(env["runner"]))
        else:
            work = asyncio.ensure_future(ah.dispatch(
                env["runner"], board=None, task={"id": tid, "title": "card"}, event_id=event.id, kind="completed",
                event_ts=event.created_at, disposition=boom.Disposition("auto", "fork", 4, "completed"), wake_text="wake",
                home_sid=env["group"].session_id, route={"platform": "discord", "chat_id": boom.CHAT}, path="test"))
        for _ in range(20):
            await asyncio.sleep(0.01)
        ticked_while_held = ah._LOCK.locked() and not release.is_set() and not work.done()
        release.set()
        result = await work
        await asyncio.gather(*ah._INFLIGHT.values())
        return ticked_while_held, result

    holder = threading.Thread(target=slow_read)
    holder.start()
    assert held.wait(5)
    try:
        ticked_while_held, result = asyncio.run(go())
    finally:
        release.set()
        holder.join(5)
    assert ticked_while_held
    assert result == 1   # and the work itself is done: the cut wake is taken up, the event is claimed
