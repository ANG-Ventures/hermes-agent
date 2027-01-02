"""What a store whose occurrence rows decide owes its jobs (t_48a95c4a)."""
import contextlib
import errno
import json
import sqlite3
import time
from datetime import datetime, timedelta

import pytest

from cron import (executions, jobs, occurrence_store, quota_hold, run_outcome, shutdown_replay, skew_cuts,
                  store_health, store_pair, unreachable_retry)
from cron import runtime_state as rs
from tests.cron import test_occurrence_shadow as shadow
from tests.cron.test_occurrence_shadow import _claim, _dispatch, _fields_decide, _job, _sql

clock, fresh_process, home = shadow.clock, shadow.fresh_process, shadow.home  # its fixtures
COUNTS = "SELECT writes, mismatches FROM occurrence_stats"


def _said(caplog, text):
    return [r.getMessage() for r in caplog.records if text in r.getMessage()]


def _hold(clock, seconds=3600, **job):
    """A job in a quota hold: its first slot failed on a closed provider."""
    jid = _job(**{"schedule": "*/5 * * * *", **job})
    clock["now"] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=seconds)
    return jid


@contextlib.contextmanager
def _locked(home):
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        yield
        other.execute("ROLLBACK")


# --- what fires ---


@pytest.mark.parametrize("cut", [None, run_outcome.RunOutcome("cut_off", cut_by="code_skew", refire=True, cut_s=10)],
                         ids=["restart", "deploy"])
def test_a_restart_refire_rearms_an_interval_job_like_any_tick_fire(home, clock, cut):
    jid = _job(schedule="every 30m")
    clock["now"] += timedelta(minutes=30)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    with run_outcome.scope(jid):
        if cut:
            run_outcome.note(cut)
        assert jobs.mark_job_run(jid, False, expected_fire_owner=owner)
    assert bool(skew_cuts.open_cut(jobs.get_job(jid))) == bool(cut)
    assert jobs.request_restart_requeue(jid, "restart")
    clock["now"] += timedelta(minutes=1)
    fired = clock["now"]
    assert _dispatch() == [jid]
    clock["now"] += timedelta(seconds=7)  # a worker takes it a moment after the tick
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    # Half a tick early, so that the tick 30 minutes on finds it due.
    assert datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]) == fired + timedelta(minutes=29, seconds=30)


def test_a_refire_refused_by_a_live_claim_is_kept(home, clock):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert _claim(jid)  # and no outcome: killed
    assert jobs.request_restart_requeue(jid, "restart")
    done = 0
    for _ in range(40):
        for due in _dispatch():
            if claimed := jobs.claim_job_for_fire(due, return_job=True):
                done += 1
                assert jobs.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
        clock["now"] += timedelta(minutes=10)
    assert done == 1


@pytest.mark.parametrize("schedule", ["every 30m", "0 9 * * *"])
def test_a_retry_fire_is_one(home, clock, schedule):
    jid = _job(schedule=schedule)
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), model_unreachable=True)
    job = jobs.get_job(jid)
    assert unreachable_retry.is_retry_fire(job, job["next_run_at"])


def test_a_run_ahead_of_its_slot_does_not_use_the_slot_up(home, clock, monkeypatch):
    """A job in error is run at once under the name of its next slot. That run ends before the slot, so it is no
    proof that the slot, or a retry before it, is over (``occurrences.proves_slot``)."""
    monkeypatch.setattr(occurrence_store, "_now", lambda: clock["now"].isoformat())
    jid = _hold(clock, schedule="every 5m")
    clock["now"] = datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]) + timedelta(minutes=1)
    jobs.update_job(jid, {"schedule": "every 15m"})
    clock["now"] += timedelta(minutes=15)
    assert _dispatch() == [jid]
    assert _claim(jid)  # and it hangs
    clock["now"] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), model_unreachable=True)
    retry = datetime.fromisoformat(jobs.get_job(jid)["next_run_at"])
    assert _sql(home, "SELECT max(due_at) FROM occurrences WHERE state='done'")[0][0] > retry.isoformat()
    clock["now"] = retry
    assert _dispatch() == [jid]


@pytest.mark.parametrize("then", [None, "row lost", "taken over", "cancelled"])
def test_a_slot_whose_only_run_came_early_still_fires(home, clock, monkeypatch, then):
    """As above, but the early run succeeds and the job waits for the very slot it was booked on."""
    monkeypatch.setattr(occurrence_store, "_now", lambda: clock["now"].isoformat())
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])
    jid = _job(schedule="every 2h")
    clock["now"] += timedelta(hours=2)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid))
    clock["now"] += timedelta(minutes=59, seconds=30)
    jobs.update_job(jid, {"schedule": "every 30m"})
    clock["now"] += timedelta(seconds=30)
    fires = []
    for _ in range(4):
        for due in _dispatch():
            assert jobs.mark_job_run(due, True, expected_fire_owner=_claim(due))
            fires.append(clock["now"].strftime("%H:%M"))
        if then == "row lost" and len(fires) == 1:  # a store left so by a build that made no second row
            with rs.transaction(home / "cron") as conn:
                conn.execute("DELETE FROM occurrences WHERE state='due'")
        elif then == "taken over" and len(fires) == 1:
            _fields_decide(home)  # the slot waits in a second row, a retry of its own early run
        elif then and len(fires) == 1:  # a store stuck so by a build that cancelled that row at the takeover
            with rs.transaction(home / "cron") as conn:
                assert conn.execute("UPDATE occurrences SET state='cancelled' WHERE state='due'").rowcount == 1
        clock["now"] += timedelta(minutes=30)
    assert fires == ["11:00", "11:30", "12:00", "12:30"]


def test_a_quota_recovery_fire_runs_in_a_zone_off_utc(home, clock):
    """``quota_hold.is_recovery_fire`` compares the hold with ``next_run_at`` as text."""
    clock["now"] = datetime.fromisoformat("2026-12-28T08:00:00-08:00")
    jid = _job(timezone="America/Los_Angeles")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=3600,
                             recover_consumed_fire=True)
    clock["now"] += timedelta(minutes=30)
    assert _dispatch() == []
    held = jobs.get_job(jid)
    assert held["quota_hold_until"] == held["next_run_at"]
    clock["now"] = datetime.fromisoformat(held["next_run_at"])  # 10:01, off the 09:00 lattice
    assert _dispatch() == [jid]


@pytest.mark.parametrize("early_ok", [True, False])
def test_a_store_set_back_to_a_slot_that_was_run_again_goes_on(home, clock, monkeypatch, early_ok):
    """The slot's own row ended early, the run at the slot has a row of its own: that one proves the slot."""
    monkeypatch.setattr(occurrence_store, "_now", lambda: clock["now"].isoformat())
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])
    jid = _job(schedule="every 2h")

    def tick(ok=True):
        due = _dispatch()
        for _ in due:
            at = jobs.get_job(jid)["pending_slot"]["scheduled_at"]
            run = executions.create_execution(jid, source="tick", scheduled_instant=at)["id"]
            assert jobs.mark_job_run(jid, ok, expected_fire_owner=_claim(jid))
            executions.finish_execution(run, success=ok)
        return len(due)

    clock["now"] += timedelta(hours=2)
    assert tick(ok=False) == 1
    clock["now"] += timedelta(minutes=59, seconds=30)
    jobs.update_job(jid, {"schedule": "every 30m"})
    clock["now"] += timedelta(seconds=30)
    assert tick(ok=early_ok) == 1  # booked on the slot at 11:29:30
    slot = jobs.get_job(jid)["next_run_at"]
    clock["now"] += timedelta(minutes=30)
    assert tick() == 1
    clock["now"] += timedelta(minutes=5)
    with jobs._jobs_lock():
        stored = jobs.load_jobs()
        stored[0]["next_run_at"] = slot
        jobs.save_jobs(stored)
    assert tick() == 0  # it ran
    assert datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]) > clock["now"]
    clock["now"] += timedelta(minutes=30)
    assert tick() == 1


# --- cost, and a store that cannot be read ---


def test_a_scan_opens_the_database_as_often_for_eight_jobs_as_for_one(home, clock, monkeypatch):

    def fail(name):  # a job whose last run failed is looked at for a hold in every scan
        jid = _job(name=name)
        assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid, manual=True))

    fail("j0")
    opens, connect = [], rs.connect
    monkeypatch.setattr(rs, "connect", lambda *a, **kw: opens.append(1) or connect(*a, **kw))

    def scan():
        opens.clear()
        assert jobs.get_due_jobs() == []
        return len(opens)

    scan()
    one = scan()
    for n in range(1, 8):
        fail(f"j{n}")
    scan()
    assert scan() == one


@pytest.mark.parametrize("damage", ["locked", sqlite3.DatabaseError("file is not a database"),
                                    OSError(errno.ENOSPC, "disk is full"), jobs.CronLockDegraded("degraded")],
                         ids=lambda d: d if isinstance(d, str) else type(d).__name__)
def test_a_store_that_refuses_the_row_read_does_not_stop_the_due_scan(home, clock, caplog, monkeypatch, damage):
    jid = _hold(clock)
    assert jobs.get_due_jobs() == []
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 60.0)
    caplog.clear()
    started = time.monotonic()
    with monkeypatch.context() as gap, _locked(home):
        if damage != "locked":  # after the job fields were read: they are in the same file
            def refuse(*a, **kw):
                raise damage
            gap.setattr(rs, "transaction", refuse)
        assert jobs.get_due_jobs() == []
        assert jobs.get_due_jobs() == []
    assert time.monotonic() - started < 50
    assert len(_said(caplog, "cron_occurrences")) == 1
    clock["now"] = datetime.fromisoformat(jobs.get_job(jid)["next_run_at"])
    assert _dispatch() == [jid]


def test_a_scan_that_could_not_read_the_rows_keeps_the_recovery_window(home, clock, monkeypatch):
    """Such a scan does not look at one-shots, so one that came due in a store outage still waits for its late fire."""
    jid = _job(schedule="2026-12-28T09:00:00+00:00", catch_up=False)
    assert jobs.get_due_jobs() == []
    due = clock["now"] + timedelta(hours=1)
    clock["now"] = due + timedelta(hours=2)
    store = store_health.store_key(home)
    ended = store_health.StoreDegraded(store, due.timestamp() - 60, "x", recovered_at=clock["now"].timestamp())
    monkeypatch.setattr(store_health, "_recovered", {store: ended})
    monkeypatch.setattr(jobs, "_OCC_SCAN_BUSY_S", 0.2)
    with _locked(home):
        assert jobs.get_due_jobs() == []
    assert _dispatch() == [jid]
    assert store_health._recovered == {}


@pytest.mark.parametrize("damage", ["locked", "not a database"])
def test_a_row_that_cannot_be_read_leaves_the_fields_in_charge(home, clock, caplog, monkeypatch, damage):
    """The planners ask for a row in the middle of a scan, and from code that holds no lock."""
    jid = _hold(clock)
    assert jobs.get_due_jobs() == []
    job = jobs.get_job(jid)
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.2)
    monkeypatch.setattr(jobs, "_OCC_SCAN_BUSY_S", 0.2, raising=False)
    caplog.clear()
    path = home / "cron" / rs.DB_NAME
    rs.release_anchor(path.parent)
    if damage == "locked":
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as other:
            other.execute("PRAGMA locking_mode=EXCLUSIVE")
            other.execute("PRAGMA journal_mode=DELETE")
            other.execute("BEGIN EXCLUSIVE")
            answers = [quota_hold.hold_active(job) for _ in range(3)]
    else:
        path.write_bytes(b"not a database" * 1000)
        answers = [quota_hold.hold_active(job) for _ in range(3)]
    assert answers == [True] * 3
    assert len(_said(caplog, "cron_occurrences")) == 1


@pytest.mark.parametrize("call", ["edit", "claim"])
def test_an_edit_and_a_claim_wait_for_a_locked_database_once(home, clock, monkeypatch, call):
    jid = _job()
    assert jobs.get_due_jobs() == []
    clock["now"] += timedelta(hours=1)
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.2)
    waits, transaction = [], rs.transaction
    monkeypatch.setattr(rs, "transaction", lambda *a, **kw: waits.append(1) or transaction(*a, **kw))
    with _locked(home), pytest.raises(sqlite3.OperationalError, match="locked"):
        if call == "edit":
            jobs.note_fire_forward_failure(jid, "x")
        else:
            jobs.claim_job_for_fire(jid)
    assert waits == [1]
    assert _dispatch() == [jid]
    assert _claim(jid)


def test_a_kept_connection_does_not_keep_the_wait_of_its_last_user(home, clock):
    _job()

    def wait(**kw):
        with rs.connect(home / "cron", **kw) as conn:
            return id(conn), conn.execute("PRAGMA busy_timeout").fetchone()[0]

    with rs.one_connection():
        scan, edit, again = wait(busy_timeout_s=2.0), wait(), wait(busy_timeout_s=2.0)
    assert (scan[1], edit[1], again[1]) == (2000, rs.BUSY_TIMEOUT_S * 1000, 2000)
    assert scan[0] == edit[0] == again[0]  # one connection


# --- the first load of a store that never had rows ---


def _legacy(home, next_run_at, **more):
    """A 2-hourly job in the file of a build that kept no rows, loaded and not yet scanned."""
    expr = "40 */2 * * *"
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{
        "id": "legacy000001", "name": "legacy", "prompt": "x", "enabled": True, "state": "scheduled",
        "schedule": {"kind": "cron", "expr": expr}, "schedule_display": expr, "deliver": "local",
        "repeat": {"times": None, "completed": 0}, "created_at": "2026-12-01T00:00:00+00:00",
        "next_run_at": next_run_at, **more}]}), encoding="utf-8")
    jobs.load_jobs()
    assert _sql(home, "SELECT count(*) FROM occurrences") == [(0,)]
    return "legacy000001"


def _held(until, deadline):
    return {"quota_hold_until": f"2026-12-{until}:00+00:00", "quota_hold_deadline": {"at": f"2026-12-{deadline}:00+00:00"}}


@pytest.mark.parametrize("hold, want", [
    ({}, ["03 20:40", "03 22:40", "04 00:40", "04 02:40", "04 04:40", "04 06:40"]),
    (_held("04T07:10", "03T19:15"), ["03 20:40", "03 22:40", "04 00:40", "04 02:40", "04 04:40", "04 06:40"]),
    (_held("04T07:10", "04T01:15"), ["04 02:40", "04 04:40", "04 06:40"]),  # no run while the provider is closed
], ids=["no hold", "the provider has reopened", "the provider is still closed"])
def test_a_schedule_edited_before_the_first_load_misses_no_run(home, clock, hold, want):
    clock["now"] = datetime.fromisoformat("2026-12-03T19:16:00+00:00")
    jid = _legacy(home, "2026-12-04T07:10:00+00:00", **hold)  # a slot of "10 7 */3 * *"; nothing on the job says so
    fired = []
    while clock["now"] <= datetime.fromisoformat("2026-12-04T07:16:00+00:00"):
        if _dispatch():
            assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
            fired.append(clock["now"].strftime("%d %H:%M"))
        clock["now"] += timedelta(minutes=2)
    assert fired == want


@pytest.mark.parametrize("now, slot, stamp, want", [
    ("2026-12-03T19:16", "2026-12-04T07:10", {"next_run_expr": "10 7 */3 * *"}, "2026-12-03T20:40"),
    ("2026-12-04T07:11", "2026-12-04T07:10", {}, "2026-12-04T08:40"),  # due, and not run for the old expression
    ("2026-12-03T19:16", "2026-12-03T22:40", {}, "2026-12-03T22:40"),  # a slot of the present one is kept
    ("2026-12-03T19:16", "2026-12-03T22:40", _held("03T22:40", "03T21:15"), "2026-12-03T22:40"),
    ("2026-12-03T19:16", "2026-12-03T21:15", _held("03T21:15", "03T21:15"), "2026-12-03T21:15"),  # the deadline itself
], ids=["stamped edit", "due slot of the old expression", "slot of the present expression", "held to such a slot",
        "held to the deadline"])
def test_the_first_load_settles_which_slot_a_job_waits_for(home, clock, now, slot, stamp, want):
    clock["now"] = datetime.fromisoformat(now + ":00+00:00")
    jid = _legacy(home, slot + ":00+00:00", **stamp)
    assert jobs.get_due_jobs() == []
    assert datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]) == datetime.fromisoformat(want + ":00+00:00")


@pytest.mark.parametrize("failed, want", [("09:00", ["04 11:02"]), ("10:00", [])],
                         ids=["the edited schedule has the failed slot", "it has not"])
def test_an_edit_before_the_first_load_keeps_the_recovery_it_owes(home, clock, failed, want):
    """Edited from hourly to daily at 09:00; the record of the hold names the slot that failed."""
    clock["now"] = datetime.fromisoformat("2026-12-04T10:46:00+00:00")
    hold = _held("04T12:00", "04T11:01")
    hold["quota_hold_deadline"]["slot"] = f"2026-12-04T{failed}:00+00:00"
    jid = _legacy(home, "2026-12-04T12:00:00+00:00", schedule={"kind": "cron", "expr": "0 9 * * *"}, **hold)
    fired = []
    while clock["now"] <= datetime.fromisoformat("2026-12-04T13:00:00+00:00"):
        if _dispatch():
            assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
            fired.append(clock["now"].strftime("%d %H:%M"))
        clock["now"] += timedelta(minutes=2)
    assert fired == want
    assert datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]) == datetime.fromisoformat("2026-12-05T09:00:00+00:00")


# --- rows that were lost or fell behind ---


def test_lost_rows_are_made_again_from_the_fields(home, clock, caplog):
    ids = [_job(name=name) for name in ("a", "b", "c")]
    assert jobs.get_due_jobs() == []
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME)) as conn:
        conn.execute("DROP TABLE occurrences")
        conn.commit()
    clock["now"] += timedelta(hours=1)
    caplog.clear()
    assert jobs.claim_job_for_fire(ids[0])  # a direct claim comes before the scan
    assert _dispatch() == ids[1:]
    for jid in ids[1:]:
        assert _claim(jid)
    assert jobs.get_due_jobs() == []
    first, scan = _said(caplog, "had no row")
    assert ids[0] in first and "2 job(s)" in scan and all(jid in scan for jid in ids[1:])


def test_a_dispatched_slot_survives_the_loss_of_its_row(home, clock):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]  # advanced, not claimed: the slot is in pending_slot only
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME)) as conn:
        conn.execute("DROP TABLE occurrences")
        conn.commit()
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _dispatch() == []


@pytest.mark.parametrize("gone", ["dispatched", "next"])
def test_a_dispatched_slot_survives_the_loss_of_one_row(home, clock, caplog, gone):
    jid = _job(schedule="every 1h")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    job = jobs.get_job(jid)
    at = job["pending_slot"]["scheduled_at"] if gone == "dispatched" else job["next_run_at"]
    with rs.transaction(home / "cron") as conn:
        assert conn.execute("DELETE FROM occurrences WHERE due_at=?",
                            (occurrence_store.scheduled_instant(at),)).rowcount == 1
    clock["now"] += timedelta(minutes=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _dispatch() == []
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert len(_said(caplog, "had no row")) == (gone == "dispatched")


@pytest.mark.parametrize("by", ["scan", "claim"])
@pytest.mark.parametrize("gone", ["run-now", "slot"])
def test_a_queued_run_now_survives_the_loss_of_one_row(home, clock, caplog, gone, by):
    jid = _job(schedule="every 1h")
    assert jobs.get_due_jobs() == []
    clock["now"] += timedelta(minutes=30)
    jobs.trigger_job(jid, extra_prompt="only today")
    with rs.transaction(home / "cron") as conn:
        assert conn.execute(f"DELETE FROM occurrences WHERE cause{'=' if gone == 'run-now' else '<>'}'manual'").rowcount == 1
    if by == "scan":
        assert _dispatch() == [jid]
    assert jobs.get_job(jid)["manual_run_prompt"] == "only today"
    owner = _claim(jid)
    assert _sql(home, "SELECT cause FROM occurrences WHERE state='claimed'") == [("manual",)]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=owner)
    assert _dispatch() == []
    clock["now"] += timedelta(minutes=30)
    assert _dispatch() == [jid]  # and the slot under it
    assert len(_said(caplog, "had no row")) == (gone == "run-now")


def test_a_cancelled_slot_does_not_run_and_does_not_silence_the_job(home, clock):
    jid = _job(schedule="every 1h")
    assert jobs.get_due_jobs() == []
    with rs.transaction(home / "cron") as conn:
        row, = occurrence_store.open_for(conn, jid)
        assert occurrence_store.move(conn, row.id, expect="due", to="cancelled")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == []
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]


@pytest.mark.parametrize("skipped", ["rows unreadable", "another computer's"])
def test_a_row_behind_the_fields_does_not_decide(home, clock, monkeypatch, caplog, skipped):
    from cron import runs_on

    jid = _hold(clock)
    until = datetime.fromisoformat(jobs.get_job(jid)["quota_hold_until"])
    later = until + timedelta(hours=5)
    with rs.transaction(home / "cron") as conn:
        conn.execute("UPDATE occurrences SET not_before=? WHERE hold_reason='quota'", (later.isoformat(),))
    with monkeypatch.context() as gap:  # a write that leaves the rows alone, for each of its reasons
        if skipped == "rows unreadable":
            def unreadable(*a, **kw):
                raise occurrence_store.LedgerUnavailable("offline")
            gap.setattr(occurrence_store, "reconcile", unreadable)
        else:
            gap.setattr(runs_on, "rows_for_this_host", lambda rows, **kw: [])
        assert jobs.note_fire_forward_failure(jid, "x")
    assert _sql(home, "SELECT not_before FROM occurrences WHERE hold_reason='quota'") == [(later.isoformat(),)]
    clock["now"] = until + timedelta(minutes=1)
    assert not quota_hold.hold_active(jobs.get_job(jid))
    assert _dispatch() == [jid]
    assert _sql(home, COUNTS) == [(1, 1)]
    assert len(_said(caplog, "record_mismatch")) == 1


def test_a_run_that_reached_the_model_ends_the_hold_of_an_edited_job(home, clock, monkeypatch):
    monkeypatch.setattr(occurrence_store, "_now", lambda: clock["now"].isoformat())
    jid = _hold(clock)
    jobs.get_due_jobs()
    jobs.update_job(jid, {"schedule": "*/2 * * * *"})
    clock["now"] += timedelta(seconds=30)
    claimed = jobs.claim_job_for_fire(jid, manual=True, return_job=True)
    assert jobs.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
    due = jobs.get_job(jid)["next_run_at"]
    clock["now"] = datetime.fromisoformat(due)
    assert _dispatch() == [jid]


def test_carry_run_moves_the_row(home, clock):
    jid = _job(schedule="every 1h")
    start = clock["now"]
    assert jobs.get_due_jobs() == []
    assert jobs.carry_run(jid, {"last_run_at": (start + timedelta(minutes=61)).isoformat(),
                                "next_run_at": (start + timedelta(hours=2)).isoformat(), "last_status": "ok"})
    clock["now"] = start + timedelta(minutes=65)
    assert jobs.get_due_jobs() == []  # the slot that ran on the other computer
    assert not jobs.claim_job_for_fire(jid, occurrence=(start + timedelta(hours=1)).isoformat())
    clock["now"] = start + timedelta(hours=2)
    assert _dispatch() == [jid]
    assert _sql(home, "SELECT state FROM occurrences ORDER BY due_at") == [("cancelled",), ("due",), ("due",)]


# --- the count and the replay ---


def test_an_older_interruption_does_not_retire_a_oneshot_cut_off_now(home, clock, monkeypatch):
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *a: pytest.fail("paged"))
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    run = executions.create_execution(jid, source="tick")["id"]
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id=run)
    executions.finish_execution(run, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    with rs.transaction(home / "cron") as conn:  # left open by an older interruption
        old = occurrence_store.plan(conn, jid, "2026-12-27T09:00:00+00:00", "manual", schedule_key="x")
        assert occurrence_store.move(conn, old.id, expect="due", to="interrupted", execution_id="older")
    assert shutdown_replay.consume_replay_markers()["replayed"] == [jid]
    assert _dispatch() == [jid]


def test_a_new_interruption_closes_an_older_one(home, clock):
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    with rs.transaction(home / "cron") as conn:
        old = occurrence_store.plan(conn, jid, "2026-12-27T09:00:00+00:00", "manual", schedule_key="x")
        assert occurrence_store.move(conn, old.id, expect="due", to="interrupted", execution_id="older")
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id="now")
    assert _sql(home, "SELECT execution_id, state FROM occurrences ORDER BY due_at") == [
        ("older", "done"), ("now", "interrupted")]


def test_the_newest_interruption_is_the_last_one_cut_not_the_latest_slot(home, clock, monkeypatch):
    at = {"now": "2026-12-28T12:00:00+00:00"}
    monkeypatch.setattr(occurrence_store, "_now", lambda: at["now"])
    jid = _job()
    with rs.transaction(home / "cron") as conn:
        for cut, slot, run in (("12:00", "12:10", "older"), ("12:06", "12:05", None)):
            at["now"] = f"2026-12-28T{cut}:00+00:00"
            row = occurrence_store.plan(conn, jid, f"2026-12-28T{slot}:00+00:00", "manual", schedule_key="x")
            assert occurrence_store.move(conn, row.id, expect="due", to="interrupted", execution_id=run)
        occurrence_store.stamp_interruption(conn, jid, {"restart_requeue": {"at": at["now"], "run_id": "now"}}, "x")
    assert _sql(home, "SELECT execution_id, state FROM occurrences WHERE cause='manual' ORDER BY due_at") == [
        ("now", "interrupted"), ("older", "done")]


def test_the_count_table_is_part_of_the_schema(home, clock):
    directory = home / "cron"
    _job()
    assert _sql(home, COUNTS) == []  # there before anything is counted
    with contextlib.closing(sqlite3.connect(directory / rs.DB_NAME)) as conn:  # a database from before the table
        conn.execute("DROP TABLE occurrence_stats")
        conn.commit()
    with rs.connect(directory):
        pass
    assert _sql(home, COUNTS) == []
    with rs.transaction(directory) as conn:  # one that has it keeps its count, over a prune too
        occurrence_store.record_comparison(conn, 3)
        occurrence_store.prune(conn)
    with rs.connect(directory):
        pass
    assert _sql(home, COUNTS) == [(1, 3)]
    store_pair.capture(home, home.parent / "backup")
    with rs.transaction(directory) as conn:
        occurrence_store.record_comparison(conn, 2)
    store_pair.restore(home.parent / "backup", home)
    assert _sql(home, COUNTS) == [(1, 3)]  # a restore brings the count of the backup back with its rows
