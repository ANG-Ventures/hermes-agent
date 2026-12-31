"""A sweep acts on the run it read, never on what the card became meanwhile (t_40bdfaf3).

``detect_stale_running`` re-reads the card right before it signals: an earlier kill in the same pass can wait
seconds, and a worker that beat meanwhile is healthy. The timeout, crash and TTL sweeps count a failure in a second
transaction, after the one that freed the card: a run claimed in between owns the card, its counter and its breaker.

Every worker is a real child of the test, the board is a throwaway file, and signals are really delivered unless
a test says otherwise.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatcher_gone as gone
from hermes_cli import kanban_worker_exit

STALE_AFTER = 4 * 3600
SILENT = kbd._STALE_HEARTBEAT_GAP_SECONDS + 60
RECEIPT = {"tests_run": 1, "tests_passed": 1}     # what a completion must hand in to be accepted


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.discard(str(kb.kanban_db_path(board="default").resolve()))
    kb.init_db()
    with kb.connect() as c:
        yield c


@pytest.fixture
def spawn():
    children: list[subprocess.Popen] = []

    def _spawn() -> subprocess.Popen:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        children.append(child)
        return child

    yield _spawn
    for child in children:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def _start_run(conn, tid, child) -> int:
    assert kb.claim_task(conn, tid) is not None
    assert kbd._set_worker_pid(conn, tid, child.pid)
    return _row(conn, tid)["current_run_id"]


def _card(conn, spawn, **kwargs):
    tid = kb.create_task(conn, title="card", assignee="a", **kwargs)
    child = spawn()
    _start_run(conn, tid, child)
    return tid, child


def _silent_card(conn, spawn):
    """A run past the stale timeout whose last beat is past the heartbeat window."""
    tid, child = _card(conn, spawn)
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?", (now - SILENT, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE task_id = ?", (now - STALE_AFTER - 60, tid))
    return tid, child


def _row(conn, tid):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


def _kinds(conn, tid):
    return [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _end(child):
    child.kill()
    child.wait(timeout=10)


def _assert_kept(conn, tid, child):
    row = _row(conn, tid)
    assert child.poll() is None, "a healthy worker was killed"
    assert (row["status"], row["worker_pid"]) == ("running", child.pid)


# --- the stale sweep -------------------------------------------------------------------------------------------

def test_stale_sweep_keeps_the_workers_that_beat_while_it_waited_on_an_earlier_kill(conn, spawn):
    cards = dict(_silent_card(conn, spawn) for _ in range(4))
    pids = {child.pid: tid for tid, child in cards.items()}
    signalled: list[str] = []

    def beat_while_killing(pid, sig):
        if pid in pids and pids[pid] not in signalled:
            signalled.append(pids[pid])
            if len(signalled) == 1:
                with kb.connect() as other:
                    for tid in cards.keys() - set(signalled):
                        assert kbd.heartbeat_worker(other, tid)
        os.kill(pid, sig)

    assert kbd.detect_stale_running(conn, stale_timeout_seconds=STALE_AFTER, signal_fn=beat_while_killing) == signalled

    assert len(signalled) == 1
    for tid in cards.keys() - set(signalled):
        _assert_kept(conn, tid, cards[tid])


def test_stale_sweep_neither_signals_nor_frees_a_run_that_replaced_the_one_it_read(conn, spawn):
    cards = dict(_silent_card(conn, spawn) for _ in range(2))
    successor: dict = {}
    signalled: list[int] = []

    def replace_other_card(pid, sig):
        signalled.append(pid)
        if not successor:
            tid = next(t for t, c in cards.items() if c.pid != pid)
            successor.update(tid=tid, child=spawn())
            _end(cards[tid])
            with kb.connect() as other:
                assert kb.reclaim_task(other, tid, reason="replaced")
                successor["run"] = _start_run(other, tid, successor["child"])
        os.kill(pid, sig)

    ended = kbd.detect_stale_running(conn, stale_timeout_seconds=STALE_AFTER, signal_fn=replace_other_card)

    assert len(ended) == 1 and successor["tid"] not in ended
    assert successor["child"].pid not in signalled and cards[successor["tid"]].pid not in signalled
    _assert_kept(conn, successor["tid"], successor["child"])
    assert _row(conn, successor["tid"])["current_run_id"] == successor["run"]


def test_stale_sweep_still_ends_every_silent_run(conn, spawn):
    cards = dict(_silent_card(conn, spawn) for _ in range(2))

    assert sorted(kbd.detect_stale_running(conn, stale_timeout_seconds=STALE_AFTER)) == sorted(cards)

    for tid, child in cards.items():
        assert child.wait(timeout=10) != 0
        assert _row(conn, tid)["status"] == "ready"
        assert _kinds(conn, tid).count("stale") == 1


def test_stale_sweep_leaves_the_card_with_a_worker_that_survives_the_signal(conn, spawn):
    tid, child = _silent_card(conn, spawn)

    assert kbd.detect_stale_running(conn, stale_timeout_seconds=STALE_AFTER, signal_fn=lambda _pid, _sig: None) == []

    _assert_kept(conn, tid, child)
    assert kb.claim_task(conn, tid) is None, "a second worker got the card beside a live one"


# --- counting a failure after the card was freed ---------------------------------------------------------------

def _crash(exit_as=None, rejected=None):
    def sweep(conn, tid, child, monkeypatch):
        _end(child)
        if exit_as:
            monkeypatch.setattr(kb, "_classify_run_exit", lambda *a, **k: exit_as)
        if rejected:
            monkeypatch.setattr(kanban_worker_exit, "provider_rejected_status", lambda _log: rejected)
        assert kbd.detect_crashed_workers(conn) == [tid]
    return sweep


def _over_runtime(conn, tid, child, monkeypatch):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = ?", (tid,))
        conn.execute("UPDATE task_runs SET started_at = started_at - 60 WHERE task_id = ?", (tid,))
    assert kbd.enforce_max_runtime(conn) == [tid]


def _ttl(conn, tid, child, monkeypatch):
    _end(child)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (int(time.time()) - 10, tid))
    assert kb.release_stale_claims(conn) == 1


def _dispatcher_gone(conn, tid, child, monkeypatch):
    """The claim as a dispatcher leaves it that died after it started a worker and before it wrote the pid."""
    _end(child)
    assert kb.reclaim_task(conn, tid, reason="set up again as a dispatcher's claim")
    mark = {"pid": child.pid, "fingerprint": "boot|1", "ancestors": [os.getpid()]}
    task = kb.claim_task(conn, tid, claimer=f"{kb._host_prefix()}{child.pid}", event_extra={gone.MARK: mark})
    assert task is not None
    with kb.write_txn(conn):
        kb._append_event(conn, tid, kb._kwh.PLACED_EVENT, {"host": "a-box", "pid": child.pid},
                         run_id=task.current_run_id)
    monkeypatch.setattr(gone.psutil, "process_iter", lambda attrs=None: iter(()))
    assert gone.recover(conn) == 1


# Each is one call that counts a failure after its own release committed.
SWEEPS = pytest.mark.parametrize("sweep", [
    pytest.param(_crash(), id="crash"),
    pytest.param(_crash(("clean_exit", 0)), id="protocol_violation"),
    pytest.param(_crash(("nonzero_exit", 1), rejected="HTTP 404"), id="provider_rejected"),
    pytest.param(_crash(("terminal_provider", 78)), id="terminal_provider"),
    pytest.param(_over_runtime, id="max_runtime"),
    pytest.param(_ttl, id="ttl"),
    pytest.param(_dispatcher_gone, id="dispatcher_gone"),
])


def _between(monkeypatch, act):
    """Run ``act(connection)`` once, on another connection, between the release and the count."""
    real, done = kbd._record_task_failure, []

    def late(*args, **kwargs):
        if not done:
            done.append(True)
            with kb.connect() as other:
                act(other)
        return real(*args, **kwargs)

    monkeypatch.setattr(kbd, "_record_task_failure", late)
    monkeypatch.setattr(kb, "_record_task_failure", late)
    return done


@SWEEPS
def test_a_run_claimed_before_the_count_is_left_alone(conn, spawn, monkeypatch, sweep):
    tid, child = _card(conn, spawn, max_retries=1)      # the count alone would trip the breaker
    worker, seen = spawn(), {}

    def claim(other):
        seen["run"] = _start_run(other, tid, worker)
        seen["row"], seen["events"] = dict(_row(other, tid)), _kinds(other, tid)

    done = _between(monkeypatch, claim)
    sweep(conn, tid, child, monkeypatch)

    assert done, "the sweep never came to its count"
    assert dict(_row(conn, tid)) == seen["row"]
    assert _kinds(conn, tid) == seen["events"]
    assert kbd.heartbeat_worker(conn, tid, expected_run_id=seen["run"])
    assert kb.complete_task(conn, tid, summary="done", metadata=RECEIPT, expected_run_id=seen["run"])
    assert _row(conn, tid)["status"] == "done"


def _count_after_a_whole_run(conn, spawn, monkeypatch, sweep, end):
    """A successor is claimed and ended by ``end`` before the count: the card is not ``running`` any more, so its
    status cannot say that the count is late."""
    tid, child = _card(conn, spawn, max_retries=1)
    worker, seen = spawn(), {}

    def claim_and_end(other):
        end(other, tid, _start_run(other, tid, worker))
        seen["row"], seen["events"] = dict(_row(other, tid)), _kinds(other, tid)

    done = _between(monkeypatch, claim_and_end)
    sweep(conn, tid, child, monkeypatch)

    assert done, "the sweep never came to its count"
    assert dict(_row(conn, tid)) == seen["row"]
    assert _kinds(conn, tid) == seen["events"]


@SWEEPS
def test_a_run_that_completed_before_the_count_is_left_alone(conn, spawn, monkeypatch, sweep):
    def end(other, tid, run):
        assert kb.complete_task(other, tid, summary="done", metadata=RECEIPT, expected_run_id=run)

    _count_after_a_whole_run(conn, spawn, monkeypatch, sweep, end)


def test_a_run_that_failed_before_the_count_keeps_its_own_count(conn, spawn, monkeypatch):
    def end(other, tid, run):
        assert kbd._record_task_failure(other, tid, "its own failure", outcome="crashed", release_claim=True,
                                        end_run=True, expected_run_id=run)
        assert _row(other, tid)["consecutive_failures"] == 1

    _count_after_a_whole_run(conn, spawn, monkeypatch, _crash(), end)


@SWEEPS
def test_a_failure_with_no_newer_run_is_counted_once_and_trips(conn, spawn, monkeypatch, sweep):
    tid, child = _card(conn, spawn, max_retries=1)

    sweep(conn, tid, child, monkeypatch)

    row = _row(conn, tid)
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 1)
    assert _kinds(conn, tid).count("gave_up") == 1


def test_a_second_crash_is_the_one_that_trips_a_limit_of_two(conn, spawn, monkeypatch):
    tid, child = _card(conn, spawn, max_retries=2)
    _crash()(conn, tid, child, monkeypatch)
    assert (_row(conn, tid)["status"], _row(conn, tid)["consecutive_failures"]) == ("ready", 1)

    child = spawn()
    _start_run(conn, tid, child)
    _crash()(conn, tid, child, monkeypatch)
    assert (_row(conn, tid)["status"], _row(conn, tid)["consecutive_failures"]) == ("blocked", 2)


# --- a completion that lost its run ----------------------------------------------------------------------------

def test_a_completion_whose_run_is_replaced_before_its_write_does_not_end_the_new_run(conn, spawn, monkeypatch):
    tid, child = _card(conn, spawn)
    old_run, worker, seen = _row(conn, tid)["current_run_id"], spawn(), {}

    def replaced(*_args, **_kwargs):
        """Runs after ``complete_task`` checked the run and before it writes."""
        _end(child)
        with kb.connect() as other:
            assert kb.reclaim_task(other, tid, reason="replaced")
            seen["run"] = _start_run(other, tid, worker)

    monkeypatch.setattr(kb, "_enforce_handback_head", replaced)

    assert kb.complete_task(conn, tid, summary="late", metadata=RECEIPT, expected_run_id=old_run) is False

    assert seen, "the run was never replaced"
    _assert_kept(conn, tid, worker)
    assert _row(conn, tid)["current_run_id"] == seen["run"]
    assert "completed" not in _kinds(conn, tid)
