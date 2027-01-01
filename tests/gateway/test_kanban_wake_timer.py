"""t_ab4a0ffa: the end of a parked card's timer starts no helper once ``boomerang_wake_rows.timer_end`` is false.

A park that runs out writes a return to review and a ``schedule_elapsed``. Real board, real notifier and owner-wake.
"""
from __future__ import annotations

import time

import pytest
import yaml

from gateway import kanban_boomerang_wake as ah
from hermes_cli import kanban_db as kb
from hermes_constants import get_hermes_home

from tests.gateway import test_kanban_boomerang_wake_dispatch as dispatch
from tests.gateway._kanban_wake_tick import tick

env = dispatch.env
REASON = "wait for the readback"


def _switch(on: bool, **kanban) -> None:
    rows = {"boomerang_wake_rows": {"timer_end": False}} if on else {}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"kanban": {**rows, **kanban}}), encoding="utf-8")


def _parked(env, result=None, **kw) -> str:
    tid = dispatch._card(env, **kw)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:apollo', result = ? WHERE id = ?", (result, tid))
    with kb.connect_closing() as conn:
        assert kb.schedule_task(conn, tid, reason=REASON, wake_at=int(time.time()) + 3600)
    dispatch._sub(tid)
    return tid


def _timer_ends(*tids) -> None:
    with kb.connect_closing() as conn:
        assert sorted(kb.wake_due_scheduled(conn, now=int(time.time()) + 3600)) == sorted(tids)


def _helpers(env) -> list:
    return [(e["row"], e["task_id"]) for e in env["dispatched"]]


@pytest.mark.parametrize("merged_pr", [False, True])
def test_a_timer_end_starts_no_helper_and_is_one_line_in_the_chat(env, merged_pr):
    if merged_pr:
        env["health"][(dispatch.REPO, 71)] = {"state": "merged", "merged": True, "failing": [], "head": "d" * 40}
    _switch(True)
    tid = _parked(env, result=f"PR {dispatch.REPO}#71 merged" if merged_pr else None)
    _timer_ends(tid)
    (turn,) = tick(env)
    assert env["dispatched"] == []
    assert tid in turn.text and "scheduled wake elapsed" in turn.text and REASON in turn.text
    (claim,) = ah.BoomerangWakeState().claims().values()
    assert (claim["state"], claim["outcome"]) == ("terminal", "dropped") and "timer" in claim["reason"]
    env["adapter"].handled.clear()
    assert tick(env) == [] and env["dispatched"] == [], "told once"


def test_the_switch_is_off_by_default(env):
    tid = _parked(env)
    _timer_ends(tid)
    (turn,) = tick(env)
    assert _helpers(env) == [("review_park_return", tid)] and "scheduled wake elapsed" in turn.text


def test_a_park_a_person_ends_keeps_its_helper(env):
    _switch(True)
    tid = _parked(env)
    with kb.connect_closing() as conn:
        assert kb.unblock_task(conn, tid)
    assert tick(env) == [] and _helpers(env) == [("review_park_return", tid)]


def test_other_events_keep_their_helper(env):
    _switch(True)
    tid = dispatch._card(env)
    dispatch._sub(tid)
    dispatch._worker_close(tid)
    assert tick(env) == [] and _helpers(env) == [("completed", tid)]


@pytest.mark.parametrize("why", ["owner_wake_off", "wake_off_on_card", "home_is_no_chat", "home_is_another_chat"])
def test_with_no_owner_wake_to_this_chat_the_event_itself_wakes_it(env, why):
    """The line is never left to a second wake that does not come."""
    _switch(True, **({"wake_owner_session": False} if why == "owner_wake_off" else {}))
    tid = _parked(env, **({"body": "wake: off"} if why == "wake_off_on_card" else {}))
    if why == "home_is_no_chat":
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET session_id = ? WHERE id = ?", (dispatch.WORKER_SID, tid))
    if why == "home_is_another_chat":
        env["group"].origin.chat_id = "1553876718639390999"
    _timer_ends(tid)
    turns = tick(env)
    here = [t for t in turns if str(t.source.chat_id) == dispatch.CHAT]
    assert len(here) == 1 and tid in here[0].text and env["dispatched"] == [], [t.text for t in turns]


def test_a_board_that_cannot_be_read_costs_no_wake(env):
    _switch(True)
    tid = _parked(env)
    _timer_ends(tid)

    def broken(*_a):
        raise OSError("disk I/O error")

    env["monkeypatch"].setattr("gateway.kanban_wake_timer.is_timer_end", broken)
    tick(env)
    assert _helpers(env) == [("review_park_return", tid)]
