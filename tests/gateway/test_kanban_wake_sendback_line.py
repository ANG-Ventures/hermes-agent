"""``kanban.wake_window.sendback_line_only``: a send-back whose worker is on it again starts no turn (t_0671a813).

A real notifier tick, wake state, window and card runs against a temp board, as in ``test_kanban_wake_route``.
"""
from __future__ import annotations

import pytest

from gateway.kanban_wake_window import LINE_ONLY, _store
from tests.gateway._kanban_wake_tick import tick
from tests.gateway.test_kanban_boomerang_wake_dispatch import _raw_event, ah, env as wake_env, kb  # noqa: F401
from tests.gateway.test_kanban_wake_route import EVENTS, _claim, _open_card, _release, _status, _window, _write

SAID = {"changes_requested": "the lock is never released", "prism-sendback": "open P1 9"}


@pytest.fixture
def env(request):
    return request.getfixturevalue("wake_env")


def _cards(env, n=1, **keys) -> list:
    """Cards with a handed-back PR, then the window and the switch on."""
    cards = [_open_card(env) for _ in range(n)]
    _window(**{"straight_to_chat": list(EVENTS), "min_wait": 120, "max_wait": 600, "sendback_line_only": True, **keys})
    return cards


def _send_back(tid, name="changes_requested") -> int:
    if name == "prism-sendback":   # the reviewer returns the card, then tells the chat
        _raw_event(tid, "sendback", {"v": 1})
    event = _write(tid, EVENTS[name][0])
    _status(tid, "ready")
    return event


def _start(tid) -> int:
    with kb.connect_closing() as conn:
        task = kb.claim_task(conn, tid)
    assert task is not None and task.current_run_id is not None
    return task.current_run_id


def _end(tid, outcome, status):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._end_run(conn, tid, outcome=outcome)
        conn.execute("UPDATE tasks SET status = ?, claim_lock = NULL WHERE id = ?", (status, tid))


@pytest.mark.parametrize("quiet_first", [0, 600])
@pytest.mark.parametrize("name", SAID)
def test_a_running_worker_makes_the_send_back_a_line_that_starts_no_turn(env, name, quiet_first):
    tid, other = _cards(env, 2, quiet_first=quiet_first)
    event = _send_back(tid, name)
    run = _start(tid)
    assert tick(env) == [] and _release(env) == [] and env["dispatched"] == []
    row = _claim(tid, event)
    assert row["outcome"] == "straight_to_chat"
    assert row["reason"] == (f"worker run {run} is open since this send-back: "
                             "the line waits for the chat's next card message and starts no turn")
    _write(other, EVENTS["detached-run-ok"][0])   # the next message takes it along
    tick(env)
    (text,) = _release(env, after=20_000.0)
    assert f"- {tid}" in text and SAID[name] in text and f"- {other}" in text
    assert _store(env["runner"]).window == []


def test_a_worker_that_starts_while_the_line_waits_makes_it_line_only(env):
    """The usual order: the notifier sees the send-back some seconds before the dispatcher starts the worker."""
    (tid,) = _cards(env)
    event = _send_back(tid)
    assert tick(env) == []
    assert "starts no turn" not in _claim(tid, event)["reason"]
    _start(tid)
    assert _release(env) == [] and "starts no turn" in _claim(tid, event)["reason"]


def test_a_worker_that_starts_right_before_the_release_is_seen(env):
    """The last answer is younger than ``ASK_S`` when the wait ends: it does not stand (Prism a52229daf200)."""
    (tid,) = _cards(env, min_wait=5)
    event = _send_back(tid)
    assert tick(env) == []
    _start(tid)
    assert _release(env, after=6.0) == [] and "starts no turn" in _claim(tid, event)["reason"]


def test_lines_take_the_room_the_other_cards_leave(env):
    """Older lines that fill a message by themselves do not keep each other back (Prism cb4bddea4cea)."""
    *lines, other = _cards(env, 3, max_cards=2)
    for tid in lines:
        _send_back(tid)
        _start(tid)
    assert tick(env) == [] and _release(env) == []
    _write(other, EVENTS["detached-run-ok"][0])
    tick(env)
    (text,) = _release(env, after=20_000.0)
    assert f"- {other}" in text and sum(f"- {tid}" in text for tid in lines) == 1
    assert len(_store(env["runner"]).window) == 1


@pytest.mark.parametrize("case", ["no run", "an older run", "a reviewer's run", "key off", "no window"])
def test_otherwise_the_send_back_starts_a_turn_as_before(env, case):
    (tid,) = _cards(env)
    if case == "an older run":   # it took its context before the send-back
        _status(tid, "ready")
        _start(tid)
        event = _raw_event(tid, *EVENTS["changes_requested"][0])
    else:
        event = _send_back(tid)
    if case == "a reviewer's run":
        _status(tid, "review")
        with kb.connect_closing() as conn:
            assert kb.claim_review_task(conn, tid)
    if case in ("key off", "no window"):
        _start(tid)
        _window(**({"sendback_line_only": False} if case == "key off" else {"min_wait": 0}))
    turns = [e.text for e in tick(env)]
    assert turns == [] or case == "no window"
    (text,) = turns or _release(env)
    assert SAID["changes_requested"] in text
    assert "changes_requested is on kanban.wake_window.straight_to_chat" == _claim(tid, event)["reason"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("outcome", ["crashed", "timed_out", "reclaimed"])
def test_a_run_that_dies_later_gives_the_chat_its_turn(env, outcome, restart):
    (tid,) = _cards(env)
    event = _send_back(tid)
    run = _start(tid)
    assert tick(env) == [] and _release(env) == []
    _end(tid, outcome, "ready")
    if restart:   # the next gateway has only the file
        if _store(env["runner"]).unsaved:   # what the watch does after its pass
            _store(env["runner"]).write()
        del env["runner"]._kanban_pending_wakes
    (text,) = _release(env, after=10_060.0)
    assert SAID["changes_requested"] in text
    assert _claim(tid, event)["reason"] == f"worker run {run} ended ({outcome}) since this send-back: the line may start a turn again"


def test_a_run_that_handed_the_work_back_has_answered_the_send_back(env):
    (tid,) = _cards(env)
    event = _send_back(tid)
    run = _start(tid)
    assert tick(env) == [] and _release(env) == []
    _end(tid, "review_requested", "review")
    assert _release(env, after=10_060.0) == []
    assert f"worker run {run} ended (review_requested)" in _claim(tid, event)["reason"]


@pytest.mark.parametrize("how", ["key off", "board unread"])
def test_a_waiting_line_leaves_when_it_can_no_longer_be_judged(env, how):
    (tid,) = _cards(env)
    _send_back(tid)
    _start(tid)
    assert tick(env) == [] and _release(env) == []
    if how == "key off":
        _window(sendback_line_only=False)
    else:
        def unread(_card):
            raise OSError("no board")
        env["monkeypatch"].setattr("gateway.kanban_wake_window.worker_on_it", unread)
    (text,) = _release(env, after=10_060.0)
    assert SAID["changes_requested"] in text


def test_a_line_does_not_leave_alone_when_what_it_would_ride_with_is_closed(env):
    tid, other = _cards(env, 2)
    _send_back(tid)
    _start(tid)
    _write(other, EVENTS["detached-run-ok"][0])
    assert tick(env) == []
    _status(other, "done")
    assert _release(env) == []
    (row,) = _store(env["runner"]).window
    assert row[LINE_ONLY]


def test_a_waiting_line_of_a_closed_card_takes_no_turn(env):
    (tid,) = _cards(env)
    _send_back(tid)
    _start(tid)
    assert tick(env) == [] and _release(env) == []
    _end(tid, "completed", "done")
    assert _release(env, after=10_060.0) == [] and _store(env["runner"]).window == []
