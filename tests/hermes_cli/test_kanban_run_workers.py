"""``run_workers`` (ontology D3, slice D3-03): each worker process of a run keeps its row, with its exit."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from tests.waiting import wait_until
from hermes_cli import kanban_continuation as kcont
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_run_workers as krw
from hermes_cli import kanban_worker_exit as kwe
from hermes_cli.kanban_db_connect import on_commit
from hermes_cli.kanban_worker_exit import exit_file, write_exit_status

POOL = "pool-a"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    rec.switch(home, run_workers="shadow")
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


@pytest.fixture
def worker():
    """Start a process that lives until its stdin closes, then exits with the given code."""
    procs = []

    def start(code=0):
        procs.append(subprocess.Popen([sys.executable, "-c", f"import sys; sys.stdin.read(); sys.exit({code})"],
                                      stdin=subprocess.PIPE, start_new_session=True))
        return procs[-1]
    yield start
    for proc in procs:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        kb._worker_processes.pop(proc.pid, None)
        kb._worker_identities.pop(proc.pid, None)


def _claimed(conn, host=POOL):
    """A card claimed by this dispatcher and placed, as the launch path leaves it just before the worker starts."""
    tid = kb.create_task(conn, title="alpha card", body="synthetic fixture note", assignee="worker")
    assert kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    assert kcont.record_placement(conn, tid, run_id, host)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "worker_allocated", {"host": host, "placement_reservation": "r1",
                                                         "placement_reservation_via": "alloc_client"}, run_id=run_id)
    return tid, run_id


def _finish(conn, tid, run_id):
    assert kb.complete_task(conn, tid, summary="ok", metadata={"verified": "x"}, force=True)
    _age(conn, run_id)


def _age(conn, run_id):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET ended_at = ended_at - 600 WHERE id = ?", (run_id,))


def _stamp(conn, tid, run_id, proc):
    """What a launch does: ``_default_spawn`` retains the child, then the board gets its pid."""
    with kb._worker_processes_lock:
        kb._recent_worker_exits.pop(proc.pid, None)
        kb._worker_processes[proc.pid] = proc
    kb._register_worker_identity(proc.pid, tid, run_id, 0.0)
    return kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)


def _exit(proc):
    proc.stdin.close()
    proc.wait()
    kbd.reap_worker_zombies()


def _receipt(tid, run_id, code):
    path = exit_file(kb.kanban_db_path(), tid, run_id)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"exit_code": code}), encoding="utf-8")


def _exits(conn, run_id):
    return [(w.pid, w.state, w.exit_reason, w.exit_code) for w in krw.for_run(conn, run_id)]


def _indexes(conn):
    return {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL "
                                       "AND tbl_name = 'run_workers'")}


def _mismatches(caplog):
    return [r.getMessage() for r in caplog.records if "record_mismatch" in r.getMessage()]


# --- spawn to reap --------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_after_the_reaper_the_run_still_names_its_process_and_its_exit(home, conn, worker, caplog, mode):
    rec.switch(home, run_workers=mode)
    tid, run_id = _claimed(conn)
    proc = worker(3)
    assert _stamp(conn, tid, run_id, proc)
    _finish(conn, tid, run_id)
    _exit(proc)
    kbd.reap_terminal_workers(conn)
    assert conn.execute("SELECT worker_pid FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0] is None
    (row,) = krw.for_run(conn, run_id)
    assert (row.task_id, row.pid, row.process_host, row.exec_host) == (tid, proc.pid, "studio", POOL)
    assert (row.state, row.exit_reason, row.exit_code) == ("ended", "nonzero", 3) and row.ended_at >= row.spawned_at
    assert (row.pgid, row.sid, row.recorded_by, row.claim_lost) == (proc.pid, proc.pid, "launcher", 0)
    assert (row.reservation_id, row.reservation_via) == ("r1", "alloc_client")
    assert _mismatches(caplog) == []


@pytest.mark.parametrize("late", [False, True])
def test_a_worker_the_reaper_kills_keeps_the_status_it_died_with(conn, worker, monkeypatch, late):
    """Prism 57cec5e69f53: the child is polled before its row ends. ``late``: that poll had no answer yet."""
    tid, run_id = _claimed(conn, host=None)
    proc = worker()
    assert _stamp(conn, tid, run_id, proc)
    _finish(conn, tid, run_id)

    def kill(pid, sig):
        os.kill(pid, sig)
        assert wait_until(lambda: not kb._pid_alive(pid))
    with monkeypatch.context() as busy:
        if late:
            busy.setattr(proc, "poll", lambda: None)
        assert kbd.reap_terminal_workers(conn, signal_fn=kill) == [tid]
    (row,) = krw.for_run(conn, run_id)
    assert (row.state, row.exit_reason, row.exit_code) == ("ended", "reaped", None if late else -signal.SIGTERM)
    assert row.process_host == row.exec_host == "studio"
    for code in (None, 3):   # the next tick fills it in; nothing overwrites it
        kbd.reap_worker_zombies()
        if code is not None:
            kb._record_worker_returncode(proc.pid, code)
        kbd.reap_terminal_workers(conn)
        assert _exits(conn, run_id) == [(proc.pid, "ended", "reaped", -signal.SIGTERM)]


@pytest.mark.parametrize("handler", [False, True])
def test_a_signal_after_the_signed_receipt_is_how_the_worker_ended(conn, monkeypatch, handler):
    """Prism c1239cbc9609: it signs its receipt, hangs, and the reaper stops it. ``handler``: it catches the signal,
    signs 128+signum and exits 0, so only the receipt names the signal."""
    tid, run_id = _claimed(conn)
    path = exit_file(kb.kanban_db_path(), tid, run_id)
    path.parent.mkdir(exist_ok=True)
    env = {**os.environ, "HERMES_KANBAN_EXIT_FILE": str(path), "HERMES_KANBAN_TASK": tid,
           "HERMES_KANBAN_RUN_ID": str(run_id), "PYTHONPATH": os.getcwd()}
    script = ("import os, signal, sys, time; os.environ['HERMES_KANBAN_OWNER_PID'] = str(os.getpid()); from hermes_cli.kanban_worker_exit import write_exit_status as w\n"
              "if sys.argv[1] == 'True': signal.signal(signal.SIGTERM, lambda s, f: "
              "(w(128 + s, exit_class='signaled'), os._exit(0)))\n"
              "w(0); print('signed', flush=True); time.sleep(60)")
    proc = subprocess.Popen([sys.executable, "-c", script, str(handler)], stdout=subprocess.PIPE,
                            env=env, start_new_session=True)
    try:
        assert _stamp(conn, tid, run_id, proc)
        assert proc.stdout.readline() == b"signed\n"
        _finish(conn, tid, run_id)

        def kill(pid, sig):
            os.kill(pid, sig)
            assert wait_until(lambda: not kb._pid_alive(pid))
        assert kbd.reap_terminal_workers(conn, signal_fn=kill) == [tid]
        assert _exits(conn, run_id) == [(proc.pid, "ended", "reaped", -signal.SIGTERM)]
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


@pytest.mark.parametrize("sweep", [kbd.detect_crashed_workers, kbd._reclaim_dead_workers])
@pytest.mark.parametrize("code, reason", [(0, "protocol_violation"), (7, "nonzero"),
                                          (kb.KANBAN_RATE_LIMIT_EXIT_CODE, "quota"), (None, "lost")])
def test_a_dead_worker_s_row_ends_as_the_sweep_books_it(conn, worker, caplog, sweep, code, reason):
    tid, run_id = _claimed(conn)
    proc = worker(code or 0)
    stamp = kbd._set_worker_pid if code is None else None
    assert stamp(conn, tid, proc.pid, run_id=run_id) if stamp else _stamp(conn, tid, run_id, proc)
    if code is None:   # nobody saw this one exit
        proc.kill()
        proc.wait()
    else:
        _exit(proc)
    sweep(conn)
    assert _exits(conn, run_id) == [(proc.pid, "ended", reason, code)]
    _age(conn, run_id)
    kbd.reap_terminal_workers(conn)   # finds the row ended, and compares it with the sweep's event
    assert _exits(conn, run_id) == [(proc.pid, "ended", reason, code)] and _mismatches(caplog) == []


def test_off_writes_no_row(home, conn, worker):
    rec.switch(home, run_workers="off")
    tid, run_id = _claimed(conn)
    proc = worker()
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    _finish(conn, tid, run_id)
    assert not kbd.adopt_worker_pid(conn, tid, run_id, os.getpid())
    _exit(proc)
    kbd.reap_terminal_workers(conn)
    assert krw.for_run(conn, run_id) == [] and _indexes(conn) == set()
    rec.switch(home, run_workers="shadow")
    kbd.reap_terminal_workers(conn)
    assert _indexes(conn) == {"idx_run_workers_task", "idx_run_workers_live"}


def test_off_leaves_the_exit_receipt_as_it_is(home, monkeypatch, tmp_path, kanban_worker):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_11111111")
    monkeypatch.setenv("HERMES_KANBAN_EXIT_FILE", str(tmp_path / "r.json"))
    for mode, signed in (("off", False), ("shadow", True)):
        rec.switch(home, run_workers=mode)
        write_exit_status(0)
        assert ("process" in json.loads((tmp_path / "r.json").read_text())) is signed


# --- two writers, two processes -------------------------------------------------------------------

def test_a_late_spawn_has_a_row_that_ends_once_the_process_is_gone(conn, worker):
    tid, run_id = _claimed(conn)
    proc = worker(5)
    _finish(conn, tid, run_id)
    assert not _stamp(conn, tid, run_id, proc)
    (row,) = krw.for_run(conn, run_id)
    assert (row.pid, row.claim_lost, row.state) == (proc.pid, 1, "live")
    kbd.reap_terminal_workers(conn)
    assert proc.poll() is None and _exits(conn, run_id) == [(proc.pid, "live", None, None)]
    _exit(proc)
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == [(proc.pid, "ended", "nonzero", 5)]


def test_a_worker_that_lost_its_run_records_itself(conn):
    tid, run_id = _claimed(conn)
    _finish(conn, tid, run_id)
    assert not kbd.adopt_worker_pid(conn, tid, run_id, os.getpid())
    (row,) = krw.for_run(conn, run_id)
    assert (row.pid, row.recorded_by, row.claim_lost, row.sid) == (os.getpid(), "worker", 1, os.getsid(0))


def test_a_worker_from_another_machine_is_not_on_the_dispatcher_s_host(conn):
    tid, run_id = _claimed(conn)
    _finish(conn, tid, run_id)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET claim_lock = 'elsewhere:1' WHERE id = ?", (run_id,))
    assert not kbd.adopt_worker_pid(conn, tid, run_id, os.getpid())
    assert [w.process_host for w in krw.for_run(conn, run_id)] == [kb._host_prefix()[:-1]]


def test_the_worker_and_its_launcher_record_one_process(conn, worker, monkeypatch):
    """The worker is first, before the reservation is on the run, and a clock step moves the launcher's reading."""
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    proc = worker()
    assert kbd.adopt_worker_pid(conn, tid, run_id, proc.pid)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "local_admitted", {"host": "local", "placement_reservation": "r2"}, run_id=run_id)
    boot, _, start = kbd._process_fingerprint(proc.pid).rpartition("|")
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda pid: f"{boot}|{int(start) + 100}")
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    (row,) = krw.for_run(conn, run_id)
    assert (row.recorded_by, row.reservation_id, row.reservation_via) == ("worker", "r2", None)
    monkeypatch.undo()


def _record(conn, run_id, pid, fingerprint):
    with kb.write_txn(conn):
        return krw.record(conn, run_id=run_id, task_id="t_1", process_host="studio", exec_host=None, pid=pid,
                          fingerprint=fingerprint, recorded_by="launcher")


def test_a_reused_pid_does_not_end_another_process_s_row(conn):
    """Prism 55e9d625a476 on #1295."""
    first, second = _record(conn, 1, 77, "boot-a|1000"), _record(conn, 1, 77, "boot-b|1000")
    assert first != second
    with kb.write_txn(conn):
        assert not krw.end(conn, run_id=1, pid=77, fingerprint="boot-c|1000", exit_reason="clean", exit_code=0)
        assert not krw.end(conn, run_id=1, pid=77, fingerprint="unverified", exit_reason="clean", exit_code=0)
        assert krw.end(conn, run_id=1, pid=77, fingerprint="boot-b|1000", exit_reason="clean", exit_code=0)
        assert not krw.end(conn, run_id=1, pid=77, fingerprint="boot-b|1000", exit_reason="lost")
    assert [(w.id, w.state, w.exit_reason) for w in krw.for_run(conn, 1)] == [(first, "live", None),
                                                                              (second, "ended", "clean")]


SWEEPS = pytest.mark.parametrize("sweep", [None, kbd.detect_crashed_workers, kbd._reclaim_dead_workers])


@SWEEPS
def test_what_a_run_with_two_processes_leaves_has_no_owner(conn, worker, caplog, sweep):
    """Prism 1372bdbbf7e1. The run's event keeps the unsigned receipt's 9; no row borrows it, on any path."""
    tid, run_id = _claimed(conn)
    procs = [worker(), worker()]
    for proc in procs:
        assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    _receipt(tid, run_id, 9)
    if sweep is None:
        _finish(conn, tid, run_id)
    for proc in procs:
        proc.kill()
        proc.wait()
    if sweep is not None:
        sweep(conn)
        _age(conn, run_id)
    caplog.clear()
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == [(p.pid, "ended", "lost", None) for p in procs] and _mismatches(caplog) == []
    if sweep is kbd.detect_crashed_workers:
        assert '"exit_code": 9' in conn.execute("SELECT payload FROM task_events WHERE run_id = ? AND kind = 'crashed'",
                                                (run_id,)).fetchone()[0]


@pytest.mark.parametrize("race", [False, True])
def test_a_signed_receipt_goes_to_the_process_that_signed_it(conn, monkeypatch, race):
    """Nobody here retained these two: the state after a gateway restart. ``race``, Prism bdd21cc00c68: the other
    worker replaces the shared receipt as soon as the first one's has been read."""
    tid, run_id = _claimed(conn)
    path = exit_file(kb.kanban_db_path(), tid, run_id)
    path.parent.mkdir(exist_ok=True)
    env = {**os.environ, "HERMES_KANBAN_EXIT_FILE": str(path), "HERMES_KANBAN_TASK": tid,
           "HERMES_KANBAN_RUN_ID": str(run_id), "PYTHONPATH": os.getcwd()}
    code = ("import os, sys; os.environ['HERMES_KANBAN_OWNER_PID'] = str(os.getpid()); from hermes_cli import kanban_worker_exit as x; sys.stdin.read(); "
            "x.write_exit_status(int(sys.argv[1])); sys.exit(int(sys.argv[1]))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(n)], stdin=subprocess.PIPE, env=env) for n in (5, 6)]
    five, six = procs

    def leave(proc):
        proc.stdin.close()
        proc.wait()
    for proc in (six, five):   # the run names the last one, which the reaper reads first
        assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    _finish(conn, tid, run_id)
    if not race:
        leave(six)
    leave(five)   # its receipt is the one on disk
    read = kwe._read_receipt

    def then_the_other_leaves(file):
        receipt = read(file)
        if six.returncode is None and receipt.get("exit_code") == 5:
            leave(six)
        return receipt
    monkeypatch.setattr(kwe, "_read_receipt", then_the_other_leaves)
    kbd.reap_terminal_workers(conn)
    assert (five.returncode, six.returncode) == (5, 6)
    assert _exits(conn, run_id) == [(six.pid, "ended", *(("nonzero", 6) if race else ("lost", None))),
                                    (five.pid, "ended", "nonzero", 5)]


@pytest.mark.parametrize("stamped", [False, True])
@SWEEPS
def test_the_exit_of_a_process_that_reused_the_pid_is_not_the_old_worker_s(conn, worker, monkeypatch, sweep, stamped):
    """Send-back of e001fc4a42f, reader item 3. ``stamped``: the replacement reached the board before it exited."""
    (tid, run_id), (tid2, run2), proc = _claimed(conn), _claimed(conn), worker(44)
    with monkeypatch.context() as earlier:   # the old worker held the replacement's pid
        earlier.setattr(kbd, "_process_fingerprint", lambda pid: "boot|1000")
        assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    if stamped:
        assert _stamp(conn, tid2, run2, proc)
    else:
        with monkeypatch.context() as launch:   # as far as the launch got: spawned, not stamped
            launch.setattr(kbd, "_set_worker_pid", lambda *a, **kw: True)
            assert _stamp(conn, tid2, run2, proc)
    _exit(proc)
    if sweep is None:
        _finish(conn, tid, run_id)
        _finish(conn, tid2, run2)
        kbd.reap_terminal_workers(conn)
    else:
        sweep(conn)
    assert _exits(conn, run_id) == [(proc.pid, "ended", "lost", None)]
    assert _exits(conn, run2) == ([(proc.pid, "ended", "nonzero", 44)] if stamped else [])


def test_a_worker_whose_pid_was_reused_keeps_its_own_exit(conn, worker):
    tid, run_id = _claimed(conn)
    proc = worker(5)
    assert _stamp(conn, tid, run_id, proc)
    _finish(conn, tid, run_id)
    _exit(proc)
    kb._recent_worker_exits[proc.pid] = (44, 0.0, None)   # the replacement's, at the same pid
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == [(proc.pid, "ended", "nonzero", 5)]


def test_an_exit_seen_while_a_stranger_holds_the_pid_is_unknown(conn, monkeypatch):
    pid, (tid, run_id) = 98765432, _claimed(conn)
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda pid: "boot|1000")
    assert kbd._set_worker_pid(conn, tid, pid, run_id=run_id)
    _finish(conn, tid, run_id)
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda pid: "boot|99999")
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    kb._record_worker_returncode(pid, 44)
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == [(pid, "ended", "lost", None)]


@pytest.mark.parametrize("stamped", [True, False])
@pytest.mark.parametrize("lock", ["elsewhere:1", None])
def test_a_row_ends_with_its_run_where_the_reaper_does_not_reach(conn, worker, lock, stamped):
    """The reaper skips a run this machine did not claim, also when the run names the pid."""
    tid, run_id = _claimed(conn)
    proc = worker()
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET claim_lock = ? WHERE id = ?", (lock, run_id))
        if not stamped:
            conn.execute("UPDATE task_runs SET worker_pid = NULL WHERE id = ?", (run_id,))
    live, lost = [(proc.pid, "live", None, None)], [(proc.pid, "ended", "lost", None)]
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == live   # the run is open
    _finish(conn, tid, run_id)
    kbd.reap_terminal_workers(conn)
    if lock is None:   # this machine's process: its row ends once it is gone
        assert _exits(conn, run_id) == live
        proc.kill()
        proc.wait()
        kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == lost


def test_the_first_end_of_a_row_stands(conn, worker, monkeypatch):
    """Prism 726f88194843: another dispatcher ends the row between the sweep's read and its write."""
    tid, run_id = _claimed(conn)
    proc = worker()
    _finish(conn, tid, run_id)
    assert not kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    proc.kill()
    proc.wait()

    def ended_meanwhile(pid, fingerprint):
        with kb.connect_closing() as other, kb.write_txn(other):
            assert krw.end(other, run_id=run_id, pid=pid, fingerprint=fingerprint, exit_reason="nonzero", exit_code=7)
        return False
    monkeypatch.setattr(kbd, "_worker_alive", ended_meanwhile)
    kbd.reap_terminal_workers(conn)
    assert _exits(conn, run_id) == [(proc.pid, "ended", "nonzero", 7)]


def test_a_later_reading_replaces_one_that_failed(conn, worker, monkeypatch):
    tid, run_id = _claimed(conn)
    proc = worker()
    with monkeypatch.context() as unreadable:
        unreadable.setattr(kbd, "_process_fingerprint", lambda pid: None)
        assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    assert [w.fingerprint for w in krw.for_run(conn, run_id)] == [kbd._process_fingerprint(proc.pid)]


# --- what a shadow row may cost -------------------------------------------------------------------

def _fill(conn):
    """The board file at its page limit, with no room left on the pages of ``run_workers``."""
    conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        for n in range(1, 10_000):
            conn.execute("INSERT INTO run_workers (run_id, task_id, process_host, pid, fingerprint, recorded_by, state, "
                         "spawned_at) VALUES (?, 't_11111111', 'studio', 1, 'boot|1', 'launcher', 'ended', 1)", (-n,))


def _pids(conn, tid, run_id):
    return (kb.get_task(conn, tid).worker_pid,
            conn.execute("SELECT worker_pid FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0])


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("stamp", [lambda c, t, r, p: kbd._set_worker_pid(c, t, p, run_id=r), kbd.adopt_worker_pid])
def test_a_full_board_file_costs_the_row_and_no_pid_stamp(home, conn, worker, mode, stamp):
    rec.switch(home, run_workers=mode)
    tid, run_id = _claimed(conn)
    proc = worker()
    _fill(conn)
    assert stamp(conn, tid, run_id, proc.pid) and _pids(conn, tid, run_id) == (proc.pid, proc.pid)
    assert krw.for_run(conn, run_id) == []


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_full_board_file_does_not_stop_the_reaper(home, conn, worker, mode):
    tid, run_id = _claimed(conn)
    proc = worker(7)
    assert _stamp(conn, tid, run_id, proc)
    _finish(conn, tid, run_id)
    _exit(proc)
    _fill(conn)
    filler = conn.execute("SELECT MAX(id) FROM run_workers").fetchone()[0]
    with contextlib.suppress(sqlite3.OperationalError):   # and none on the row's own page
        for size in range(1, 200):
            conn.execute("UPDATE run_workers SET reservation_id = ? WHERE id = ?", ("x" * size, filler))
    rec.switch(home, run_workers=mode)
    kbd.reap_terminal_workers(conn)
    assert _pids(conn, tid, run_id) == (None, None)


def _spawn(conn, tid, run_id, proc):
    assert _stamp(conn, tid, run_id, proc)


def _adopt(conn, tid, run_id, proc):
    assert kbd.adopt_worker_pid(conn, tid, run_id, proc.pid)


def _late_spawn(conn, tid, run_id, proc):
    _finish(conn, tid, run_id)
    assert not _stamp(conn, tid, run_id, proc)


def _lost_run(conn, tid, run_id, proc):
    _finish(conn, tid, run_id)
    assert not kbd.adopt_worker_pid(conn, tid, run_id, proc.pid)


def _reap(conn, tid, run_id, proc):
    _finish(conn, tid, run_id)
    _exit(proc)
    kbd.reap_terminal_workers(conn)


def _crash(conn, tid, run_id, proc):
    _exit(proc)
    kbd.detect_crashed_workers(conn)


def _reclaim(conn, tid, run_id, proc):
    _exit(proc)
    kbd._reclaim_dead_workers(conn)


MOMENTS = pytest.mark.parametrize("moment", [_spawn, _adopt, _late_spawn, _lost_run, _reap, _crash, _reclaim])
STAMPED = (_reap, _crash, _reclaim)


@MOMENTS
def test_a_denied_row_that_ends_its_transaction_costs_the_board_nothing(home, conn, worker, caplog, moment):
    """Send-back of e001fc4a42f, reader item 2: no savepoint survives ``RAISE(ROLLBACK)``."""
    def board(mode):
        rec.switch(home, run_workers=mode)
        tid, run_id = _claimed(conn)
        proc = worker(7)
        if moment in STAMPED:
            _spawn(conn, tid, run_id, proc)
        if mode == "shadow":
            for verb in ("INSERT", "UPDATE"):
                conn.execute(f"CREATE TRIGGER deny_{verb} BEFORE {verb} ON run_workers "
                             "BEGIN SELECT RAISE(ROLLBACK, 'denied'); END")
        moment(conn, tid, run_id, proc)
        return ([pid and pid == proc.pid for pid in _pids(conn, tid, run_id)], kb.get_task(conn, tid).status,
                [k for (k,) in conn.execute("SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))])
    assert board("shadow") == board("off")
    assert "denied" in caplog.text


@MOMENTS
def test_shadow_does_not_touch_the_table_inside_a_board_write(conn, worker, moment):
    """The same for every fault at once, a read's too: an I/O error on any page of it ends the transaction it is in."""
    tid, run_id = _claimed(conn)
    proc = worker(7)
    if moment in STAMPED:
        _spawn(conn, tid, run_id, proc)
    said = []
    conn.set_trace_callback(said.append)
    moment(conn, tid, run_id, proc)
    conn.set_trace_callback(None)
    writes = [w.split("COMMIT")[0] for w in "\n".join(said).split("BEGIN IMMEDIATE")[1:]]
    ours = [w for w in writes if "run_workers" in w]
    assert ours and not [w for w in ours if "task_events (" in w or "UPDATE task" in w]


def test_a_row_waits_briefly_for_the_lock_and_leaves_the_connection_as_it_was(conn, worker, caplog, monkeypatch):
    monkeypatch.setattr(krw, "_LOCK_WAIT_MS", 1)
    tid, run_id = _claimed(conn)
    waits = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    with kb.connect_closing() as other:
        with kb.write_txn(conn):   # another writer takes the lock as soon as the board's write is in
            on_commit(conn, lambda: other.execute("BEGIN IMMEDIATE"))
            krw.started(conn, tid, run_id, krw.start_facts(worker().pid, "boot|1"), recorded_by="launcher")
        other.execute("ROLLBACK")
    assert "database is locked" in caplog.text and krw.for_run(conn, run_id) == []
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == waits


@pytest.mark.parametrize("fault, left", [("UPDATE run_workers SET fingerprint = x'FF'", ("ended", "nonzero", 7)),
                                         ("DROP TABLE run_workers", None)])
def test_a_reap_warns_once(conn, worker, caplog, fault, left):
    tid, run_id = _claimed(conn)
    proc = worker(7)
    assert _stamp(conn, tid, run_id, proc)
    _finish(conn, tid, run_id)
    _exit(proc)
    conn.execute(fault)
    caplog.clear()
    kbd.reap_terminal_workers(conn)
    assert len([r for r in caplog.records if "run_workers" in r.getMessage()]) == 1
    assert _pids(conn, tid, run_id) == (None, None)
    if left:   # the row still ends, by its id
        assert _exits(conn, run_id) == [(proc.pid, *left)]


# --- switch ---------------------------------------------------------------------------------------

def test_shadow_reads_the_event_and_names_the_difference_on_reads_the_row(home, conn, worker, caplog):
    tid, run_id = _claimed(conn)
    proc = worker()
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    assert krw.spawn_group(conn, tid, run_id, str(proc.pid)) == proc.pid and _mismatches(caplog) == []
    with kb.write_txn(conn):
        conn.execute("UPDATE run_workers SET pgid = 5, exec_host = 'x'")
    assert krw.spawn_group(conn, tid, run_id, proc.pid) == proc.pid
    _finish(conn, tid, run_id)
    _exit(proc)
    kbd.reap_terminal_workers(conn)
    key = f"record_mismatch name=run_workers key={run_id}:{proc.pid} "
    assert _mismatches(caplog) == [f"{key}field=pgid old={proc.pid} new=5", f"{key}field=exec_host old='{POOL}' new='x'"]
    rec.switch(home, run_workers="on")
    assert krw.spawn_group(conn, tid, run_id, proc.pid) == 5
    with kb.write_txn(conn):
        conn.execute("DELETE FROM run_workers")
    assert krw.spawn_group(conn, tid, run_id, proc.pid) == proc.pid   # none recorded: the old source


def test_a_failed_row_costs_shadow_nothing_and_fails_the_write_in_on(home, conn, worker, monkeypatch, caplog):
    def boom(*a, **kw):
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(krw, "record", boom)
    proc = worker()
    tid, run_id = _claimed(conn)
    assert kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    assert "failed in shadow" in caplog.text and kb.get_task(conn, tid).worker_pid == proc.pid
    rec.switch(home, run_workers="on")
    tid, run_id = _claimed(conn)
    before = len(list(journal.read_entries(None)))
    with pytest.raises(sqlite3.OperationalError):
        kbd._set_worker_pid(conn, tid, proc.pid, run_id=run_id)
    assert kb.get_task(conn, tid).worker_pid is None
    assert len(list(journal.read_entries(None))) == before   # replay must not bring the refused spawn back


def test_a_refused_end_leaves_no_line_of_the_sweep_in_the_journal(home, conn, worker, monkeypatch):
    rec.switch(home, run_workers="on")
    for _ in range(2):   # the first card's event is written before the second card's row fails
        tid, run_id = _claimed(conn)
        proc = worker(7)
        assert _stamp(conn, tid, run_id, proc)
        _exit(proc)
    real, calls = krw._close, []

    def second_fails(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("boom")
        return real(*a, **kw)
    monkeypatch.setattr(krw, "_close", second_fails)
    before = len(list(journal.read_entries(None)))
    with pytest.raises(sqlite3.OperationalError):
        kbd.detect_crashed_workers(conn)
    assert len(calls) == 2 and len(list(journal.read_entries(None))) == before


# --- schema, delete, Linear -----------------------------------------------------------------------

def test_a_hard_delete_finds_the_card_s_rows_by_index_after_a_tick(conn):
    kbd.reap_terminal_workers(conn)
    plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN DELETE FROM run_workers WHERE task_id = 't_1'"))
    assert "idx_run_workers_task" in plan


def test_a_linear_backed_board_gets_the_same_rows_and_a_rebuilt_one_reads_none(home, worker, monkeypatch):
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()

    def board(name):
        kb.init_db(home / name)
        conn = kb.connect(home / name)
        transport = wire._transport(conn, fake)
        e = cap.enrollment(conn)
        return conn, transport, lin.InEnrollment(e.namespace, e.enrollment_id,
                                                 intake.Enrollment(wire.NS, wire.ORG, wire.TEAM))
    a, transport, _enr = board("a.db")
    tid, run_id = _claimed(a)
    proc = worker(3)
    assert _stamp(a, tid, run_id, proc)
    _finish(a, tid, run_id)
    _exit(proc)
    kbd.reap_terminal_workers(a)
    assert _exits(a, run_id) == [(proc.pid, "ended", "nonzero", 3)]
    lo.flush(a, tid, transport)
    fake.person_edit(wire._rid(a, "card", tid))
    b, transport, enr = board("b.db")
    lin.rebuild(b, enr, transport)
    (card,) = kb.list_tasks(b, include_archived=True)
    assert "alpha card" in card.title and b.execute("SELECT COUNT(*) FROM run_workers").fetchone()[0] == 0
    assert krw.for_run(b, run_id) == [] and krw.spawn_group(b, card.id, run_id, proc.pid) is None
    a.close()
    b.close()


def test_a_board_without_the_table_is_unreadable_not_empty(conn):
    conn.execute("DROP TABLE run_workers")
    with pytest.raises(kr.RecordsUnreadable):
        krw.for_run(conn, 1)
