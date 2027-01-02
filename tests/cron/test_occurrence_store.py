"""The ``occurrences`` table of runtime_state.db and its store (ontology A1, slice C1)."""
import sqlite3
import threading

import pytest

from cron import jobs as cj
from cron import occurrence_store as store
from cron import runtime_state as rs
from cron import store_pair
from cron.occurrences import LedgerUnavailable

JOB = "jjjjjjjjjjjj"
KEY = "0 9 * * *"
LEASE = "2026-12-28T09:05:00+00:00"


def _slot(day, hour=9):
    return f"2026-12-{day:02d}T{hour:02d}:00:00+00:00"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    (path / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    return path


@pytest.fixture
def conn(home):
    with rs.transaction(home / "cron") as c:
        yield c


def _finish(conn, day, *, cause="schedule", to="done", hour=9):
    occ = store.plan(conn, JOB, _slot(day, hour), cause, schedule_key=KEY)
    assert store.move(conn, occ.id, expect="due", to=to)
    return occ.id


def _ids(conn):
    return {r[0] for r in conn.execute("SELECT id FROM occurrences")}


def test_two_schedulers_claim_one_slot_and_one_wins(home):
    with rs.transaction(home / "cron") as c:
        occ = store.plan(c, JOB, _slot(28), "schedule", schedule_key=KEY)
    won, start = {}, threading.Barrier(2)

    def scheduler(owner):
        start.wait()
        with rs.transaction(home / "cron") as c:
            won[owner] = store.claim(c, occ.id, owner=owner, lease_until=LEASE)

    threads = [threading.Thread(target=scheduler, args=(owner,)) for owner in ("studio:1", "laptop:1")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(won.values()) == [False, True]
    with rs.transaction(home / "cron") as c:
        (row,) = store.open_for(c, JOB)
        assert (row.state, won[row.owner], row.lease_until) == ("claimed", True, LEASE)
        # Two schedulers can carry one HERMES_MACHINE_ID: the same owner does not win twice either.
        assert not store.claim(c, occ.id, owner=row.owner, lease_until=LEASE)


def test_second_scheduled_row_for_a_slot_is_refused_and_the_transaction_goes_on(conn):
    first = store.plan(conn, JOB, _slot(28), "schedule", schedule_key=KEY)
    with pytest.raises(sqlite3.IntegrityError):
        store.plan(conn, JOB, "2026-12-28T01:00:00-08:00", "schedule", schedule_key=KEY)  # the same instant
    again = store.plan(conn, JOB, _slot(28), "requeue", schedule_key=KEY, retry_of=first.id)
    assert (first.attempt, again.attempt, again.retry_of) == (1, 2, first.id)
    store.plan(conn, "another-job", _slot(28), "schedule", schedule_key=KEY)
    assert store.open_for(conn, JOB) == [first, again]


def test_plan_refuses_an_instant_without_zone_and_an_unknown_parent(conn):
    with pytest.raises(ValueError, match="due_at"):
        store.plan(conn, JOB, "2026-12-28T09:00:00", "schedule", schedule_key=KEY)
    with pytest.raises(ValueError, match="retry_of"):
        store.plan(conn, JOB, _slot(28), "retry", schedule_key=KEY, retry_of="occ_gone")
    assert store.open_for(conn, JOB) == []


def test_move_is_compare_and_set(conn):
    occ = store.plan(conn, JOB, _slot(28), "manual", schedule_key=KEY)
    conn.execute("UPDATE occurrences SET prompt='extra'")
    assert not store.move(conn, occ.id, expect="running", to="done")
    assert store.claim(conn, occ.id, owner="studio:1", lease_until=LEASE)
    assert store.move(conn, occ.id, expect="claimed", to="running", execution_id="exec-1", owner="studio:1")
    (row,) = store.open_for(conn, JOB)
    assert (row.state, row.owner, row.execution_id, row.prompt) == ("running", "studio:1", "exec-1", "extra")
    assert store.move(conn, occ.id, expect="running", to="done")
    assert not store.move(conn, occ.id, expect="running", to="interrupted")
    assert store.open_for(conn, JOB) == []
    assert conn.execute("SELECT state, owner, lease_until, prompt, execution_id FROM occurrences").fetchall() == [
        ("done", None, None, None, "exec-1")]
    with pytest.raises(ValueError, match="claim"):
        store.move(conn, occ.id, expect="due", to="claimed")


def test_an_owner_that_lost_its_claim_cannot_move_the_new_owners_run(conn):
    occ = store.plan(conn, JOB, _slot(28), "schedule", schedule_key=KEY)
    assert store.claim(conn, occ.id, owner="studio:1", lease_until=LEASE)
    assert store.move(conn, occ.id, expect="claimed", to="due")  # its lease ran out
    assert store.claim(conn, occ.id, owner="laptop:1", lease_until=LEASE)
    assert not store.move(conn, occ.id, expect="claimed", to="running", owner="studio:1")
    assert store.move(conn, occ.id, expect="claimed", to="running", owner="laptop:1")


def test_a_stale_worker_cannot_finish_the_next_claim_of_its_own_scheduler(conn, monkeypatch):
    monkeypatch.setenv("HERMES_MACHINE_ID", "studio")  # one process, or two that carry one id
    occ = store.plan(conn, JOB, _slot(28), "schedule", schedule_key=KEY)
    stale, current = store.claim_owner(), store.claim_owner()
    assert stale.startswith("studio:") and current.startswith("studio:")
    assert store.claim(conn, occ.id, owner=stale, lease_until=LEASE)
    assert store.move(conn, occ.id, expect="claimed", to="due")  # its lease ran out
    assert store.claim(conn, occ.id, owner=current, lease_until=LEASE)
    assert store.move(conn, occ.id, expect="claimed", to="running", execution_id="exec-b", owner=current)
    assert not store.move(conn, occ.id, expect="running", to="done", execution_id="exec-a", owner=stale)
    (row,) = store.open_for(conn, JOB)
    assert (row.state, row.owner, row.execution_id) == ("running", current, "exec-b")


def test_next_run_at_is_the_earliest_open_start(conn):
    assert store.next_run_at(conn, JOB) is None
    held = store.plan(conn, JOB, _slot(28), "retry", schedule_key=KEY, not_before=_slot(30), hold_reason="quota")
    assert held.state == "held" and not store.claim(conn, held.id, owner="studio:1", lease_until=LEASE)
    assert store.next_run_at(conn, JOB) == _slot(30)
    store.plan(conn, JOB, _slot(29), "schedule", schedule_key=KEY)
    assert store.next_run_at(conn, JOB) == _slot(29)
    assert store.move(conn, held.id, expect="held", to="due")  # released early: the hold is gone
    assert store.next_run_at(conn, JOB) == _slot(28)


def test_prune_keeps_the_newest_done_slot_and_every_open_row(conn):
    old_done, newest_done = _finish(conn, 1), _finish(conn, 2)
    still_open = store.plan(conn, JOB, _slot(1), "requeue", schedule_key=KEY).id
    later = [_finish(conn, day, to="missed") for day in range(3, 8)]
    manual = [_finish(conn, 10, cause="manual", hour=hour) for hour in range(5)]
    assert store.prune(conn) == 0
    assert store.prune(conn, keep_per_job=2) == 1 + len(later) + 3
    assert _ids(conn) == {newest_done, still_open, *manual[-2:]}
    assert store.prune(conn, keep_per_job=0) == 1
    assert _ids(conn) == {newest_done, still_open, manual[-1]}
    assert old_done not in _ids(conn)


def test_prune_keeps_the_scheduled_slot_when_a_manual_run_was_requeued(conn):
    _finish(conn, 1)
    manual = _finish(conn, 2, cause="manual")
    again = store.plan(conn, JOB, _slot(3), "requeue", schedule_key=KEY, retry_of=manual)
    assert store.move(conn, again.id, expect="due", to="done")
    store.prune(conn, keep_per_job=0)
    with pytest.raises(sqlite3.IntegrityError):  # the slot of day 1 ran and cannot be planned again
        store.plan(conn, JOB, _slot(1), "schedule", schedule_key=KEY)


def test_prune_keeps_a_scheduled_slot_that_only_its_requeue_finished(conn):
    slot = store.plan(conn, JOB, _slot(1), "schedule", schedule_key=KEY)
    assert store.move(conn, slot.id, expect="due", to="running")
    assert store.move(conn, slot.id, expect="running", to="interrupted")
    finished = store.plan(conn, JOB, _slot(1), "requeue", schedule_key=KEY, retry_of=slot.id)
    assert store.move(conn, finished.id, expect="due", to="done")
    manual = _finish(conn, 2, cause="manual")
    again = store.plan(conn, JOB, _slot(2), "requeue", schedule_key=KEY, retry_of=manual)
    assert store.move(conn, again.id, expect="due", to="done")
    _finish(conn, 3, cause="manual")  # a newer one: nothing but its requeue keeps the manual run of day 2
    for _ in range(2):  # the second prune still knows which requeue came from a manual run
        store.prune(conn, keep_per_job=0)
        assert {slot.id, finished.id, manual, again.id} <= _ids(conn)
    assert store.move(conn, slot.id, expect="interrupted", to="missed")
    store.prune(conn, keep_per_job=0)
    assert finished.id in _ids(conn)


CALLS = {
    "open_for": lambda c: store.open_for(c, JOB),
    "plan": lambda c: store.plan(c, JOB, _slot(29), "schedule", schedule_key=KEY),
    "claim": lambda c: store.claim(c, "occ_1", owner="studio:1", lease_until=LEASE),
    "move": lambda c: store.move(c, "occ_1", expect="due", to="missed"),
    "next_run_at": lambda c: store.next_run_at(c, JOB),
    "prune": lambda c: store.prune(c),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_an_unreadable_store_raises(tmp_path, call):
    path = tmp_path / rs.DB_NAME
    with sqlite3.connect(path) as c:
        c.executescript(rs._SCHEMA)
        size = c.execute("PRAGMA page_size").fetchone()[0]
        pages = [r[0] for r in c.execute("SELECT rootpage FROM sqlite_master WHERE tbl_name='occurrences'")]
    c.close()
    with open(path, "r+b") as fh:
        for page in pages:
            fh.seek((page - 1) * size)
            fh.write(b"\xff" * size)
    damaged = sqlite3.connect(path, isolation_level=None)
    try:
        damaged.execute("BEGIN IMMEDIATE")
        with pytest.raises(LedgerUnavailable):
            call(damaged)
    finally:
        damaged.close()


def test_a_full_disk_still_reaches_store_health_as_an_oserror(home):
    with pytest.raises(OSError, match="full"), cj._runtime_txn() as c:
        c.execute(f"PRAGMA max_page_count={c.execute('PRAGMA page_count').fetchone()[0]}")
        for day in range(1, 29):
            for hour in range(24):
                store.plan(c, JOB, _slot(day, hour), "schedule", schedule_key=KEY)


def test_an_older_database_gains_the_table_and_keeps_its_rows(home):
    cron_dir = home / "cron"
    rs.write_rows(cron_dir, {JOB: {"last_status": "ok"}, "k": {"next_run_at": _slot(28)}})
    with rs.transaction(cron_dir) as c:
        c.execute("DROP TABLE occurrences")
        before = c.execute("SELECT * FROM job_runtime ORDER BY job_id").fetchall()
    with rs.connect(cron_dir) as c:
        assert store.open_for(c, JOB) == []
        assert c.execute("SELECT * FROM job_runtime ORDER BY job_id").fetchall() == before
        assert {r[1] for r in c.execute("PRAGMA index_list(occurrences)")} >= {"idx_occ_slot", "idx_occ_open"}


def test_store_pair_captures_and_restores_occurrences(home, tmp_path):
    job = cj.create_job(prompt="p", schedule="every 5m", name="n")["id"]
    with cj._runtime_txn() as c:
        before = store.open_for(c, job)  # its own slot
        captured = store.plan(c, job, _slot(28), "schedule", schedule_key="every 5m")
    assert store_pair.capture(home, tmp_path / "snap") == ["jobs.json", "runtime_state.db"]
    with cj._runtime_txn() as c:
        assert store.move(c, captured.id, expect="due", to="cancelled")
        store.plan(c, job, _slot(29), "schedule", schedule_key="every 5m")
    store_pair.restore(tmp_path / "snap", home)
    with cj._runtime_txn() as c:
        assert store.open_for(c, job) == sorted([captured, *before], key=lambda row: row.due_at)
