"""A run's capacity reservation is read from its ``run_workers`` row (ontology D3, slice D3-07).

The card is started by a real dispatcher tick whose take is booked by a fake allocd (loopback), and the run ends through
``complete_task``: what is asserted is the ``/release`` allocd gets and what is left in its ledger."""
from __future__ import annotations

import sqlite3
import time

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_allocd_route import _dispatch_on, _releases, allocd  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_headroom_placement import home  # noqa: F401  (fixture)
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_headroom as kh
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_run_workers as krw
from hermes_cli.fleet_placement import placement

VIA = kh.VIA_ALLOC_CLIENT


@pytest.fixture
def run(home, allocd, monkeypatch):  # health: allow F811 -- pytest fixture
    """``start(mode)`` -> ``(conn, task id, run id, reservation id)`` of a card this tick started on a pool host."""
    conns = []
    monkeypatch.setattr(kh, "measure_run_footprint", lambda fp: (_ for _ in ()).throw(RuntimeError("no ssh here")))

    def start(mode):
        rec.switch(home, run_workers=mode)
        conn, tid, run_id, rid, _host, _target = _dispatch_on(home)
        conns.append(conn)
        return conn, tid, run_id, rid
    yield start
    for conn in conns:
        conn.close()


def _readmitted(root, conn, tid, old):
    """What a renewal leaves when allocd re-admitted the lease under a new id."""
    path = root / placement.RESERVATIONS_REL
    row = next(r for r in placement._read_ledger(path)["rows"] if r["id"] == old)
    new = placement.reserve(row["host"], "kanban", placement._row_footprint(row), ttl_s=600, job_id=row["job_id"],
                            path=path)
    placement.release(old, path=path)
    assert kh.record_replacement(conn, tid, old, new)
    return new


def _forget(conn, tid, *kinds):
    with kb.write_txn(conn):
        for kind in kinds or ("worker_allocated", kh.RESERVATION_REPLACED_EVENT):
            conn.execute("DELETE FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind))


def _live(root):
    return placement.live_reservations(root / placement.RESERVATIONS_REL)


def _row_ids(conn, run_id):
    return [w.reservation_id for w in krw.for_run(conn, run_id)]


def _said(caplog, what="record_mismatch"):
    return [r.getMessage() for r in caplog.records if what in r.getMessage()]


# --- on: the row --------------------------------------------------------------------------------------------

def test_a_run_without_its_events_is_released_once_under_its_replaced_id(home, allocd, run):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, old = run("on")
    new = _readmitted(home, conn, tid, old)
    _forget(conn, tid)
    assert kh.running_reservations(conn) == [(tid, new, VIA)]
    assert kh.run_reservation(conn, tid, run_id) == (new, VIA)
    assert kb.complete_task(conn, tid, summary="done")
    assert len(_releases(allocd, new)) == 1 and not _releases(allocd, old)
    assert not _live(home)
    assert kh.running_reservations(conn) == []


def test_the_door_s_lease_stays_the_door_s(home, allocd, run):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, rid = run("on")
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "door_authorized", {"reservation_id": rid}, run_id=run_id)
    assert _row_ids(conn, run_id) == [rid]
    assert kh.run_reservation(conn, tid, run_id) == (None, None) and kh.running_reservations(conn) == []
    assert kb.complete_task(conn, tid, summary="done")
    assert not _releases(allocd, rid)


@pytest.mark.parametrize("left", ["DELETE FROM run_workers", "UPDATE run_workers SET reservation_id = NULL"])
def test_a_run_whose_row_names_no_reservation_uses_its_events(home, run, left):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, old = run("on")
    new = _readmitted(home, conn, tid, old)
    with kb.write_txn(conn):
        conn.execute(left)
    assert kh.run_reservation(conn, tid, run_id) == (new, VIA)
    assert kh.running_reservations(conn) == [(tid, new, VIA)]


def test_a_row_that_missed_its_replacement_still_leads_to_the_live_lease(home, run):  # health: allow F811 -- pytest fixture
    """The switch was off, or the shadow write failed, when allocd re-admitted the lease."""
    conn, tid, run_id, old = run("shadow")
    rec.switch(home, run_workers="off")
    new = _readmitted(home, conn, tid, old)
    assert _row_ids(conn, run_id) == [old]
    rec.switch(home, run_workers="on")
    assert kh.run_reservation(conn, tid, run_id) == (new, VIA)
    assert kh.running_reservations(conn) == [(tid, new, VIA)]


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_row_that_missed_a_replacement_takes_the_next_one(home, allocd, run, mode):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, first = run("shadow")
    rec.switch(home, run_workers="off")
    second = _readmitted(home, conn, tid, first)
    assert _row_ids(conn, run_id) == [first]
    rec.switch(home, run_workers=mode)
    third = _readmitted(home, conn, tid, second)
    assert _row_ids(conn, run_id) == [third]
    rec.switch(home, run_workers="on")
    _forget(conn, tid, kh.RESERVATION_REPLACED_EVENT)
    assert kb.complete_task(conn, tid, summary="done")
    assert [len(_releases(allocd, rid)) for rid in (first, second, third)] == [0, 0, 1]
    assert not _live(home)


def test_an_unreadable_row_keeps_the_lease(home, allocd, run, caplog):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, rid = run("on")
    conn.execute("DROP TABLE run_workers")
    assert kh.running_reservations(conn) == [(tid, rid, VIA)]   # a live run's lease is kept by renewing it
    assert kh.run_reservation(conn, tid, run_id) == (None, None)
    assert kb.complete_task(conn, tid, summary="done")
    assert not _releases(allocd, rid) and _live(home)
    assert _said(caplog, "its event is used") and _said(caplog, "its lease is kept")


# --- the replacement's write --------------------------------------------------------------------------------

def test_the_row_and_the_event_of_a_replacement_are_one_write(run, caplog):
    conn, tid, run_id, old = run("on")
    conn.execute("CREATE TRIGGER deny BEFORE UPDATE ON run_workers BEGIN SELECT RAISE(ABORT, 'denied'); END")
    before = len(list(journal.read_entries(None)))
    assert not kh.record_replacement(conn, tid, old, "r-new")
    assert kh.run_reservation(conn, tid, run_id) == (old, VIA)
    assert len(list(journal.read_entries(None))) == before and _said(caplog, "not recorded: denied")
    conn.execute("DROP TRIGGER deny")
    append = kb._append_event
    with pytest.MonkeyPatch.context() as m:
        def refuse(c, t, kind, *a, **kw):
            if kind == kh.RESERVATION_REPLACED_EVENT:
                raise sqlite3.OperationalError("boom")
            return append(c, t, kind, *a, **kw)
        m.setattr(kb, "_append_event", refuse)
        assert not kh.record_replacement(conn, tid, old, "r-new")
    assert _row_ids(conn, run_id) == [old]
    assert kh.record_replacement(conn, tid, old, "r-new") and _row_ids(conn, run_id) == ["r-new"]


def test_a_replacement_of_an_earlier_run_s_lease_leaves_the_row(run):
    conn, tid, run_id, rid = run("on")
    assert kh.record_replacement(conn, tid, "lease-of-the-run-before", "r-new")
    assert _row_ids(conn, run_id) == [rid] and kh.run_reservation(conn, tid, run_id) == (rid, VIA)


# --- shadow and off ----------------------------------------------------------------------------------------

def test_shadow_uses_the_event_and_names_the_difference(home, allocd, run, caplog):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, old = run("shadow")
    new = _readmitted(home, conn, tid, old)
    assert _row_ids(conn, run_id) == [new]
    assert kh.running_reservations(conn) == [(tid, new, VIA)] and kh.run_reservation(conn, tid, run_id) == (new, VIA)
    assert _said(caplog) == []
    with kb.write_txn(conn):
        conn.execute("UPDATE run_workers SET reservation_id = 'other'")
    pid = krw.for_run(conn, run_id)[0].pid
    line = f"record_mismatch name=run_workers key={run_id}:{pid} field=reservation_id old={new!r} new='other'"
    assert kh.running_reservations(conn) == [(tid, new, VIA)] and _said(caplog) == [line]
    said = []
    conn.set_trace_callback(said.append)
    assert kb.complete_task(conn, tid, summary="done")
    conn.set_trace_callback(None)
    assert _said(caplog) == [line, line] and len(_releases(allocd, new)) == 1
    # nothing reads the table inside the board's own write: a damaged page of it would end that transaction
    writes = [w.split("COMMIT")[0] for w in "\n".join(said).split("BEGIN IMMEDIATE")[1:]]
    assert not [w for w in writes if "run_workers" in w and "UPDATE task" in w]
    _forget(conn, tid)
    caplog.clear()
    assert kh.run_reservation(conn, tid, run_id) == (None, None)   # the lost event: what ``on`` repairs
    assert [m.split(" field=")[1] for m in _said(caplog)] == ["reservation_id old=None new='other'",
                                                              f"reservation_via old=None new={VIA!r}"]


def test_shadow_names_a_row_without_the_reservation_its_event_has(run, caplog):
    conn, tid, run_id, rid = run("shadow")
    with kb.write_txn(conn):
        conn.execute("UPDATE run_workers SET reservation_id = NULL, reservation_via = NULL")
    pid = krw.for_run(conn, run_id)[0].pid
    assert kh.run_reservation(conn, tid, run_id) == (rid, VIA)
    line = f"record_mismatch name=run_workers key={run_id}:{pid} field=reservation_id old={rid!r} new=None"
    assert _said(caplog) == [line]
    assert kh.running_reservations(conn) == [(tid, rid, VIA)] and _said(caplog) == [line, line]
    caplog.clear()
    _forget(conn, tid)   # neither side names one
    assert kh.run_reservation(conn, tid, run_id) == (None, None) and _said(caplog) == []


def test_shadow_says_nothing_of_a_run_from_before_the_switch(home, run, caplog):  # health: allow F811 -- pytest fixture
    conn, tid, run_id, rid = run("off")
    rec.switch(home, run_workers="shadow")
    assert krw.for_run(conn, run_id) == [] and kh.run_reservation(conn, tid, run_id) == (rid, VIA)
    assert kh.running_reservations(conn) == [(tid, rid, VIA)] and _said(caplog) == []


def test_off_reads_and_writes_no_row(run):
    conn, tid, run_id, rid = run("off")
    said = []
    conn.set_trace_callback(said.append)
    assert kh.record_replacement(conn, tid, rid, "r-new")
    assert kh.run_reservation(conn, tid, run_id) == ("r-new", VIA)
    assert kh.running_reservations(conn) == [(tid, "r-new", VIA)]
    conn.set_trace_callback(None)
    assert not [s for s in said if "run_workers" in s]


# --- the last placed host ----------------------------------------------------------------------------------

def test_the_last_placed_host_is_the_run_s(home):  # health: allow F811 -- pytest fixture
    rec.switch(home, run_workers="on")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha")
        for host, refused in (("ace-media", None), ("studio", None), ("ace-ai", "refused")):
            with kb.write_txn(conn):
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, host, "
                             "no_worker_class) VALUES (?, 'alpha', 'blocked', ?, ?, ?, ?)",
                             (tid, int(time.time()), int(time.time()), host, refused))
        assert kh.previous_host(conn, tid) == "ace-media"   # not the local run, nor the one no worker started on
        rec.switch(home, run_workers="off")
        assert kh.previous_host(conn, tid) is None          # today's source: the event


def _ran(conn, tid, host, *, refused=None):
    """An ended run on ``host``; a pool placement also left its event, a local start leaves none."""
    with kb.write_txn(conn):
        run_id = conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, host, "
                              "no_worker_class) VALUES (?, 'alpha', 'blocked', ?, ?, ?, ?)",
                              (tid, int(time.time()), int(time.time()), host, refused)).lastrowid
        if host != "studio":
            kb._append_event(conn, tid, "worker_allocated", {"host": host}, run_id=run_id)


def test_shadow_compares_the_last_placed_host(home, caplog):  # health: allow F811 -- pytest fixture
    rec.switch(home, run_workers="shadow")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha")
        assert kh.previous_host(conn, tid) is None and _said(caplog) == []      # never ran
        _ran(conn, tid, "ace-media")
        assert kh.previous_host(conn, tid) == "ace-media" and _said(caplog) == []
        _ran(conn, tid, "studio")   # the newest run was local: both sides still name the last pool host
        assert kh.previous_host(conn, tid) == "ace-media" and _said(caplog) == []
        _ran(conn, tid, "ace-ai", refused="refused")   # placed, and no worker started: the intended difference
        assert kh.previous_host(conn, tid) == "ace-ai"                          # shadow answers from the event
        assert _said(caplog) == [f"record_mismatch name=run_workers key={tid} field=last_pool_host "
                                 "old='ace-ai' new='ace-media'"]
        caplog.clear()
        rec.switch(home, run_workers="on")
        assert kh.previous_host(conn, tid) == "ace-media" and _said(caplog) == []
        rec.switch(home, run_workers="off")
        assert kh.previous_host(conn, tid) == "ace-ai" and _said(caplog) == []


def test_a_failed_host_comparison_leaves_the_event_s_answer(home, caplog):  # health: allow F811 -- pytest fixture
    rec.switch(home, run_workers="shadow")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha")
        _ran(conn, tid, "ace-media")
        conn.execute("ALTER TABLE task_runs RENAME COLUMN no_worker_class TO gone")
        assert kh.previous_host(conn, tid) == "ace-media" and _said(caplog, "not compared")
