"""Claims a dispatcher left when it was killed in the middle of a tick (t_d5adfc2f).

A claim the tick made carries the dispatcher's pid and start fingerprint and the reservation it booked. When that
dispatcher is gone, the next tick looks for the run's worker among this host's processes: found, it keeps the claim
with its pid on the card; not found, the claim and the reservation are released at once and nothing is charged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatcher_gone as gone
from hermes_cli import kanban_headroom as kh


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as c:
        kb.create_board(slug="default", name="Test")
        yield c


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _claim(c, *, dispatcher, reservation=None, marked=True):
    """A card claimed as a tick of ``dispatcher`` (a pid) claims it; unmarked = a claim by hand from that pid."""
    tid = kb.create_task(c, title="card", assignee="alpha")
    extra = {gone.MARK: {"pid": dispatcher, "fingerprint": kbd._process_fingerprint(dispatcher) or "boot|1",
                         **({kh.RESERVATION_KEY: reservation} if reservation else {})}} if marked else None
    task = kb.claim_task(c, tid, claimer=f"{kb._host_prefix()}{dispatcher}", event_extra=extra)
    assert task is not None
    return task


def _card(c, tid):
    return dict(c.execute("SELECT status, worker_pid, claim_lock, consecutive_failures FROM tasks WHERE id = ?",
                          (tid,)).fetchone())


def test_a_claim_of_a_gone_dispatcher_with_no_worker_is_released_at_once_uncharged_with_its_reservation(
        conn, monkeypatch):
    released = []
    monkeypatch.setattr(kh, "release_reservation", lambda rid, *a, **kw: released.append(rid) or True)
    task = _claim(conn, dispatcher=_dead_pid(), reservation="rid-1")
    assert gone.recover(conn) == 1
    assert _card(conn, task.id) == {"status": "ready", "worker_pid": None, "claim_lock": None,
                                    "consecutive_failures": 0}
    assert released == ["rid-1"]
    run = conn.execute("SELECT outcome, ended_at FROM task_runs WHERE id = ?", (task.current_run_id,)).fetchone()
    assert run["outcome"] == "reclaimed" and run["ended_at"] is not None


def test_the_worker_of_a_gone_dispatcher_keeps_the_claim_and_is_not_started_again(conn, monkeypatch):
    """Killed between the start of the process and the write of its pid: the process is found by its
    environment, its pid goes on the card, and the next tick starts nothing for that card."""
    task = _claim(conn, dispatcher=_dead_pid())
    worker = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True,
        env={**os.environ, "HERMES_KANBAN_TASK": task.id, "HERMES_KANBAN_RUN_ID": str(task.current_run_id)})
    try:
        assert gone.recover(conn) == 0
        card = _card(conn, task.id)
        assert card["status"] == "running" and card["worker_pid"] == worker.pid
        started = []
        monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **kw: started.append(a) or 4242)
        res = kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False)
        assert started == [] and res.spawned == [] and _card(conn, task.id)["worker_pid"] == worker.pid
    finally:
        worker.kill()
        worker.wait()


def test_a_worker_that_was_recorded_and_is_gone_with_its_dispatcher_is_charged(conn):
    task = _claim(conn, dispatcher=_dead_pid())
    with kb.write_txn(conn):
        kb._append_event(conn, task.id, kb._kwh.PLACED_EVENT, {"host": "a-box", "pid": _dead_pid()},
                         run_id=task.current_run_id)
    assert gone.recover(conn) == 1
    card = _card(conn, task.id)
    assert card["status"] == "ready" and card["consecutive_failures"] == 1


def test_a_claim_is_left_alone_while_its_dispatcher_runs_or_when_no_tick_made_it(conn):
    alive = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        running = _claim(conn, dispatcher=alive.pid)
        by_hand = _claim(conn, dispatcher=_dead_pid(), marked=False)
        assert gone.recover(conn) == 0
        assert _card(conn, running.id)["status"] == _card(conn, by_hand.id)["status"] == "running"
    finally:
        alive.kill()
        alive.wait()


def test_a_process_table_that_cannot_be_read_releases_nothing(conn, monkeypatch):
    task = _claim(conn, dispatcher=_dead_pid())
    monkeypatch.setattr(gone, "_workers", lambda claims: None)
    assert gone.recover(conn) == 0 and _card(conn, task.id)["status"] == "running"


def test_a_ticks_own_claim_names_the_dispatcher_that_made_it(conn, monkeypatch):
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **kw: 4242)
    tid = kb.create_task(conn, title="card", assignee="alpha")
    kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False)
    claimed = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claimed'", (tid,)).fetchone()
    mark = json.loads(claimed["payload"])[gone.MARK]
    assert mark["pid"] == os.getpid() and not gone._gone(mark)
