"""A busy board never holds a worker's turn (t_49f10888): on 2026-12-26 the auto-heartbeat waited for the board's write
lock on the turn thread, up to 720 s, and the turn liveness watchdog killed the run at 600 s."""
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from agent.activity_tracking import ActivityTrackingMixin
from agent.turn_liveness import TurnLivenessWatchdog
from tests.waiting import wait_until
from tools import kanban_tools as kt
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

pytestmark = pytest.mark.usefixtures("execution_from_env")  # the tests play a worker by its variables

LIMIT = 3.0     # the watchdog's 600 s, shortened


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """This process as the worker of a claimed card on a scratch board; yields the card id."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="busy board", assignee="alpha")
        task = kb.claim_task(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", float("-inf"))
    monkeypatch.setattr(kt, "_AUTO_HEARTBEAT_MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(kt, "_comment_poll_last_attempt", float("-inf"))
    monkeypatch.setattr(kt, "_COMMENT_POLL_MIN_INTERVAL_SECONDS", 0.0)
    return tid


class Agent(ActivityTrackingMixin):
    def steer(self, text):
        return True


def _beats(tid):
    with kbc.connect_closing(readonly=True) as conn:
        return [json.loads(r[0])["progress_at"] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'heartbeat' ORDER BY id", (tid,))]


def test_a_turn_makes_progress_while_the_board_is_locked_for_longer_than_the_watchdog_limit(worker):
    locked, release, done, aborts = threading.Event(), threading.Event(), threading.Event(), []

    def hold():
        conn = sqlite3.connect(kb.kanban_db_path(), isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        locked.set()
        release.wait(60)
        conn.execute("ROLLBACK")
        conn.close()

    def abort(snapshot, _message):
        aborts.append(snapshot.idle_seconds)
        release.set()       # so a turn that is held gets out and the test ends
        return True

    holder = threading.Thread(target=hold)
    holder.start()
    assert locked.wait(30)
    agent = Agent()
    started = time.time()
    agent._last_activity_ts = started
    watch = TurnLivenessWatchdog(
        agent, session_id="s", timeout_s=LIMIT, poll_s=0.05, stop_event=done,
        activity_lock=agent._liveness_activity_lock(), is_turn_active=lambda: not done.is_set(),
        commit_abort=abort, deactivate_turn=lambda: None).schedule()
    in_flight = []
    try:
        while time.time() < started + 2 * LIMIT and not release.wait(0.05):
            agent._touch_activity("receiving stream response")
            in_flight.append(sum(t.name == "kanban-heartbeat" for t in threading.enumerate()))
        assert aborts == []
        assert _beats(worker) == []
        assert max(in_flight) == 1
    finally:
        release.set()
        done.set()
        watch.cancel()
        holder.join(30)
    landed = wait_until(lambda: _beats(worker), timeout=30)
    assert landed[0] >= int(started + LIMIT)        # the newest progress, not that of the time it began to wait
    wait_until(lambda: not kt._auto_heartbeat.busy, timeout=30)
    with kbc.connect_closing(readonly=True) as conn:
        assert kb.get_task(conn, worker).last_heartbeat_at >= int(started + LIMIT)


def test_a_call_that_raises_or_finds_the_last_one_running_is_skipped():
    from hermes_cli.kanban_off_turn import OffTurn
    calls = OffTurn("probe")
    assert calls.run(lambda: 1 / 0) is None
    assert calls.run(lambda: calls.run(lambda: "second")) is None
    assert calls.run(lambda: "next") == "next"
