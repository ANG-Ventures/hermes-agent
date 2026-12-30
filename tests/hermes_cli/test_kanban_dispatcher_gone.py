"""Claims a dispatcher left when it was killed in the middle of a tick (t_d5adfc2f).

A claim the tick made carries the dispatcher's pid and start fingerprint and the reservation it booked. When that
dispatcher is gone, the next tick looks for the run's worker among this host's processes: found, it keeps the claim
with its pid on the card; not found, the claim and the reservation are released at once and nothing is charged.

"Not found" is proven per claim: a process started before the claim is not its worker; one started after it whose
environment cannot be read, or reads empty, may be, and holds that claim (and no other) until its TTL.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatcher_gone as gone
from hermes_cli import kanban_headroom as kh
from hermes_cli.kanban_continuation import record_placement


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


def _claim(c, *, dispatcher, reservation=None, marked=True, begun=False, age=0, ancestors=None):
    """A card claimed as a tick of ``dispatcher`` (a pid) claims it; unmarked = a claim by hand from that pid.
    ``begun``: the tick had begun the card's start. ``age``: seconds ago the claim was written. ``ancestors``:
    the dispatcher's, as its claim lists them (the default is this process, the parent of what a test starts)."""
    tid = kb.create_task(c, title="card", assignee="alpha")
    extra = {gone.MARK: {"pid": dispatcher, "fingerprint": kbd._process_fingerprint(dispatcher) or "boot|1",
                         "ancestors": [os.getpid()] if ancestors is None else ancestors,
                         **({kh.RESERVATION_KEY: reservation} if reservation else {})}} if marked else None
    task = kb.claim_task(c, tid, claimer=f"{kb._host_prefix()}{dispatcher}", event_extra=extra)
    assert task is not None
    if begun:
        assert record_placement(c, tid, task.current_run_id, "a-box")
    if age:
        with kb.write_txn(c):
            c.execute("UPDATE task_events SET created_at = created_at - ? WHERE task_id = ? AND kind = 'claimed'",
                      (age, tid))
    return task


@pytest.fixture
def table(monkeypatch):
    """The process table as the recovery reads it, cut down to the pids a test names: what else runs on the
    host is not the test's."""
    seen: set[int] = set()
    real = psutil.process_iter
    monkeypatch.setattr(gone.psutil, "process_iter", lambda attrs=None: (p for p in real(attrs) if p.pid in seen))
    return seen


@pytest.fixture
def proc(table, monkeypatch):
    """Start a process the recovery will see. ``reads``: what its environment reads as, when not what it is
    (an empty one cannot be had for real here: the suite adds a variable to every child's environment)."""
    started = []
    reads: dict[int, object] = {}
    real = psutil.Process.environ

    def environ(self):
        got = reads.get(self.pid, real)
        if isinstance(got, Exception):
            raise got
        return real(self) if got is real else got
    monkeypatch.setattr(psutil.Process, "environ", environ)

    def start(env=None, reads_as=real):
        p = subprocess.Popen([sys.executable, "-S", "-E", "-c", "import sys; sys.stdin.read()"],
                             stdin=subprocess.PIPE, start_new_session=True, env=env)
        started.append(p)
        table.add(p.pid)
        reads[p.pid] = reads_as
        return p
    start.reads = reads
    yield start
    for p in started:
        p.kill()
        p.wait()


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
    task = _claim(conn, dispatcher=_dead_pid(), begun=True)

    def unreadable(attrs=None):
        raise OSError("process table")
    monkeypatch.setattr(gone.psutil, "process_iter", unreadable)
    assert gone.recover(conn) == 0 and _card(conn, task.id)["status"] == "running"


def test_an_empty_environment_started_after_the_claim_holds_that_claim_and_no_other(conn, proc):
    """On macOS every ``ssh [mux]`` master reads an empty environment with no error, and a worker's stub is an
    ssh: such a process may be the worker of any claim whose start had begun before it."""
    dispatcher = _dead_pid()
    before = _claim(conn, dispatcher=dispatcher, begun=True, age=10)
    never_begun = _claim(conn, dispatcher=dispatcher, age=10)
    maybe = proc(reads_as={})
    after = _claim(conn, dispatcher=dispatcher, begun=True, age=-10)    # written 10 s after the process started
    assert gone.recover(conn) == 2
    assert _card(conn, before.id)["status"] == "running" and _card(conn, before.id)["consecutive_failures"] == 0
    assert _card(conn, never_begun.id)["status"] == _card(conn, after.id)["status"] == "ready"
    maybe.kill()
    maybe.wait()
    assert gone.recover(conn) == 1 and _card(conn, before.id)["status"] == "ready"


def test_an_unreadable_environment_holds_the_claim_whatever_the_command_line_says(conn, proc):
    task = _claim(conn, dispatcher=_dead_pid(), begun=True, age=10)
    hidden = proc({**os.environ, "HERMES_KANBAN_TASK": task.id, "HERMES_KANBAN_RUN_ID": str(task.current_run_id)},
                  reads_as=psutil.AccessDenied())
    assert gone.recover(conn) == 0 and _card(conn, task.id)["status"] == "running"
    del proc.reads[hidden.pid]      # readable again: it is the worker
    assert gone.recover(conn) == 0 and _card(conn, task.id)["worker_pid"] == hidden.pid


def test_a_pid_the_board_holds_as_another_cards_worker_holds_no_claim(conn, proc):
    dispatcher = _dead_pid()
    other = _claim(conn, dispatcher=dispatcher, begun=True, age=10)
    task = _claim(conn, dispatcher=dispatcher, begun=True, age=10)
    theirs = proc(reads_as={})
    assert kbd.adopt_worker_pid(conn, other.id, other.current_run_id, theirs.pid)
    assert gone.recover(conn) == 1
    assert _card(conn, task.id)["status"] == "ready" and _card(conn, other.id)["worker_pid"] == theirs.pid


def test_a_process_whose_parent_the_dispatcher_never_had_holds_no_claim(conn, proc):
    """A worker is its dispatcher's child; with the dispatcher gone its parent is pid 1 or an ancestor of the
    dispatcher. Here the unreadable process is a child of this test, which the dispatcher's claim does not list."""
    dispatcher = _dead_pid()
    not_its_child = _claim(conn, dispatcher=dispatcher, begun=True, age=10, ancestors=[1])
    maybe_its_child = _claim(conn, dispatcher=dispatcher, begun=True, age=10)
    proc(reads_as=psutil.AccessDenied())
    assert gone.recover(conn) == 1
    assert _card(conn, not_its_child.id)["status"] == "ready"
    assert _card(conn, maybe_its_child.id)["status"] == "running"


def test_a_held_claim_ends_with_its_ttl_and_is_not_charged_for_a_start_that_was_never_recorded(conn, proc):
    """The TTL sweep releases what the recovery holds. The dispatcher's death is not a failed attempt of the
    card; a claim no tick made (by hand, from the same dead pid) is charged as before."""
    dispatcher = _dead_pid()
    held = _claim(conn, dispatcher=dispatcher, begun=True, age=10)
    by_hand = _claim(conn, dispatcher=dispatcher, marked=False)
    proc(reads_as={})
    assert gone.recover(conn) == 0
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET claim_expires = claim_expires - 100000")
        conn.execute("UPDATE task_runs SET started_at = started_at - 100000")
        conn.execute("UPDATE task_events SET created_at = created_at - 100000")
    assert gone.recover(conn) == 0 and kb.release_stale_claims(conn) == 2
    assert _card(conn, held.id) == {"status": "ready", "worker_pid": None, "claim_lock": None,
                                    "consecutive_failures": 0}
    assert _card(conn, by_hand.id)["consecutive_failures"] == 1


def test_of_two_processes_that_carry_the_run_the_oldest_is_the_worker(conn, proc, monkeypatch):
    """A worker's child in its own session carries the worker's environment and, after a pid wrap, a lower pid."""
    task = _claim(conn, dispatcher=_dead_pid(), begun=True)
    env = {**os.environ, "HERMES_KANBAN_TASK": task.id, "HERMES_KANBAN_RUN_ID": str(task.current_run_id)}
    pids = sorted(proc(env).pid for _ in range(2))
    monkeypatch.setattr(gone, "process_birth", lambda p: float(-p.pid))     # the higher pid started first
    assert gone.recover(conn) == 0 and _card(conn, task.id)["worker_pid"] == pids[1]


def test_a_ticks_own_claim_names_the_dispatcher_that_made_it(conn, monkeypatch):
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **kw: 4242)
    tid = kb.create_task(conn, title="card", assignee="alpha")
    kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False)
    claimed = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claimed'", (tid,)).fetchone()
    mark = json.loads(claimed["payload"])[gone.MARK]
    assert mark["pid"] == os.getpid() and not gone._gone(mark)
    assert mark["ancestors"] == [p.pid for p in psutil.Process().parents()]


def test_a_tick_stamps_a_runs_start_on_the_board_before_it_starts_the_worker(conn, monkeypatch):
    """What lets the recovery say that a claim's start never began, and so has no worker."""
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    tid = kb.create_task(conn, title="card", assignee="alpha")
    assert [r["start_host"] for r in kbd._pidless_claims(conn)] == []
    seen = []

    def spawn(task, workspace, **kw):
        with kb.connect_closing() as other:     # what another dispatcher reads while this start runs
            seen.extend(r["start_host"] for r in kbd._pidless_claims(other) if r["id"] == task.id)
        return 4242
    monkeypatch.setattr(kbd, "_default_spawn", spawn)
    kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False)
    assert len(seen) == 1 and seen[0] is not None, tid
