"""The scheduler keeps the occurrence rows in step with the job's slot fields (ontology A1)."""
import contextlib
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta

import pytest

from cron import jobs as cj
from cron import occurrence_store, quota_hold
from cron import runtime_state as rs
from cron import scheduler_tick, shutdown_replay, unreachable_retry

DAILY = "0 9 * * *"
START = "2026-12-28T08:00:00+00:00"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    (path / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    return path


@pytest.fixture
def clock(home, monkeypatch):
    state = {"now": datetime.fromisoformat(START)}
    for module in (cj, quota_hold, unreachable_retry):
        monkeypatch.setattr(module, "_hermes_now", lambda: state["now"])
    return state


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    for name, empty in (("_occ_said", set()), ("_occ_pruned_at", {})):
        monkeypatch.setattr(cj, name, empty, raising=False)


def _no_rows(home):
    """The store as a build that kept no rows left it: the fields hold all there is."""
    jobs = {job["id"]: job for job in cj.load_jobs() if job.get("id")}
    with rs.transaction(home / "cron") as conn:
        for jid, rows in occurrence_store.deciding(conn).items():
            occurrence_store.project(jobs[jid], rows)
            rs.upsert_rows(conn, {jid: rs.split_job(jobs[jid])[1]})
        conn.execute("DELETE FROM occurrences")
        conn.execute("DELETE FROM mirror_state WHERE k GLOB 'occ:*'")


def _fields_decide(home):
    """As a write leaves it that was made while the rows could not be read."""
    with rs.transaction(home / "cron") as conn:
        conn.execute("DELETE FROM mirror_state WHERE k GLOB 'occ:*'")


def _rows(home, job_id=None):
    """(cause, state, due HH:MM) in the order the rows were made."""
    with sqlite3.connect(home / "cron" / rs.DB_NAME) as conn:
        found = conn.execute("SELECT cause, state, substr(due_at, 9, 8) FROM occurrences WHERE ? IS NULL OR job_id=?"
                             " ORDER BY rowid", (job_id, job_id)).fetchall()
    return [(cause, state, at.replace("T", " ")) for cause, state, at in found]


def _sql(home, sql, *args):
    with sqlite3.connect(home / "cron" / rs.DB_NAME) as conn:
        return conn.execute(sql, args).fetchall()


def _quiet(caplog):
    said = [r.getMessage() for r in caplog.records if "cron_occurrences" in r.getMessage()]
    assert said == []


def _job(**kw):
    return cj.create_job(kw.pop("prompt", "x"), kw.pop("schedule", DAILY), name=kw.pop("name", "j"), **kw)["id"]


def _dispatch():
    due = [job["id"] for job in cj.get_due_jobs()]
    cj.advance_next_runs(due)
    return due


def _claim(job_id, **kw):
    return cj.claim_job_for_fire(job_id, return_job=True, **kw)["fire_claim"]["by"]


@pytest.mark.parametrize("left", ["off", "shadow", "on"])
def test_a_switch_left_in_the_config_changes_nothing(home, clock, left):
    (home / "config.yaml").write_text(f"records: {{cron_occurrences: '{left}'}}\n", encoding="utf-8")
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("schedule", "due", "29 09:00")]


def test_a_tick_leaves_rows_that_agree_at_every_step(home, clock, caplog):
    jid = _job()
    assert _rows(home) == [("schedule", "due", "28 09:00")]
    clock["now"] += timedelta(hours=1, seconds=20)
    assert _dispatch() == [jid]
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("schedule", "due", "29 09:00")]
    owner = _claim(jid)
    assert _rows(home)[0] == ("schedule", "claimed", "28 09:00")
    assert _sql(home, "SELECT owner FROM occurrences WHERE state='claimed'") == [(owner,)]
    assert cj.mark_job_run(jid, True, expected_fire_owner=owner)
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("schedule", "due", "29 09:00")]
    # A slot nobody may catch up is missed; so is one a run still sat on.
    cj.update_job(jid, {"catch_up": False})
    clock["now"] += timedelta(days=1, hours=5)
    assert _dispatch() == []
    assert _rows(home)[1:] == [("schedule", "missed", "29 09:00"), ("schedule", "due", "30 09:00")]
    _quiet(caplog)


def test_a_manual_run_is_a_row_of_its_own(home, clock, caplog):
    jid = _job()
    cj.trigger_job(jid, extra_prompt="only today")
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("manual", "due", "28 08:00")]
    assert _sql(home, "SELECT prompt FROM occurrences ORDER BY rowid") == [(None,), ("only today",)]
    assert _dispatch() == [jid]
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("manual", "done", "28 08:00")]
    assert _sql(home, "SELECT count(*) FROM occurrences WHERE prompt IS NOT NULL") == [(0,)]
    # The direct run-now, and one released before it started.
    clock["now"] += timedelta(minutes=1)
    claimed = cj.claim_job_for_fire(jid, manual=True, return_job=True)
    assert _rows(home)[2:] == [("manual", "claimed", "28 08:01")]
    assert cj.extra_fire.release_unstarted_manual_claim(claimed)
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("manual", "done", "28 08:00"),
                           ("manual", "cancelled", "28 08:01")]
    _quiet(caplog)


def test_a_run_killed_by_a_restart_is_repeated_by_a_row_that_names_it(home, clock, caplog):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, False, "Script exited with code -15", expected_fire_owner=_claim(jid))
    assert cj.request_restart_requeue(jid, "drain")
    assert _rows(home) == [("schedule", "interrupted", "28 09:00"), ("schedule", "due", "29 09:00")]
    clock["now"] += timedelta(minutes=2)
    assert [job["id"] for job in cj.get_due_jobs()] == [jid]
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("schedule", "cancelled", "29 09:00"),
                           ("requeue", "due", "28 09:02")]
    assert cj.advance_next_runs([jid]) == 0  # the re-fire waits for its claim: a crash here does not lose it
    assert _rows(home)[2:] == [("requeue", "due", "28 09:02")]
    owner = _claim(jid)
    assert _rows(home)[1:] == [("schedule", "due", "29 09:00"), ("requeue", "claimed", "28 09:02")]
    assert _sql(home, "SELECT b.due_at=a.due_at, a.attempt FROM occurrences a JOIN occurrences b ON b.id=a.retry_of") == [(0, 2)]
    assert cj.mark_job_run(jid, True, expected_fire_owner=owner)
    assert _rows(home)[1:] == [("schedule", "due", "29 09:00"), ("requeue", "done", "28 09:02")]
    _quiet(caplog)


CHILD = """
import os, sys, signal
from datetime import datetime, timedelta
from cron import jobs as cj
mode, jid = sys.argv[1:]
due = [j["id"] for j in cj.get_due_jobs()]
cj.advance_next_runs(due)
if mode == "dispatched":
    os.kill(os.getpid(), signal.SIGKILL)
claimed = cj.claim_job_for_fire(jid, return_job=True)
if mode.startswith("ended"):
    cj.mark_job_run(jid, mode == "ended", expected_fire_owner=claimed["fire_claim"]["by"])
os.kill(os.getpid(), signal.SIGKILL)
"""


def _killed(home, mode, jid):
    cj.update_job(jid, {"next_run_at": (cj._hermes_now() - timedelta(seconds=30)).isoformat()})
    child = subprocess.run([sys.executable, "-c", CHILD, mode, jid], env={**os.environ, "PYTHONPATH": os.getcwd()},
                           capture_output=True, text=True, timeout=120)
    assert child.returncode == -signal.SIGKILL, child.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("ended", ["ended", "ended badly"])
@pytest.mark.parametrize("schedule", ["every 5m", DAILY])
def test_a_run_that_ended_before_its_scheduler_was_killed_is_done(home, caplog, schedule, ended):
    jid = _job(schedule=schedule)
    _killed(home, ended, jid)
    assert shutdown_replay.release_orphaned_claims() == []
    assert cj.get_due_jobs() == []
    assert Counter(state for _, state, _ in _rows(home) if state != "cancelled") == {"done": 1, "due": 1}
    _quiet(caplog)


def test_a_claim_that_never_ran_is_not_done_because_the_run_before_it_was(home, clock, caplog):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    clock["now"] += timedelta(hours=12)
    claimed = cj.claim_job_for_fire(jid, manual=True, return_job=True)
    assert cj.extra_fire.release_unstarted_manual_claim(claimed)
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("schedule", "due", "29 09:00"),
                           ("manual", "cancelled", "28 21:00")]
    _quiet(caplog)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("died", ["dispatched", "running"])
def test_a_killed_scheduler_leaves_rows_the_next_one_agrees_with(home, died, caplog):
    jid = _job(schedule="every 5m")
    _killed(home, died, jid)
    states = Counter(state for _, state, _ in _rows(home))
    assert states["claimed"] == (died == "running") and states["due"] == {"dispatched": 2, "running": 1}[died]
    # The boot order of the gateway, then its first scan.
    assert shutdown_replay.release_orphaned_claims() == ([jid] if died == "running" else [])
    assert [j["id"] for j in cj.get_due_jobs()] == ([] if died == "running" else [jid])
    job = cj.get_job(jid)
    waiting = {cj._occ_instant(job[k]) for k in ("next_run_at", "manual_run_restore_at") if job.get(k)}
    assert {at for at, in _sql(home, "SELECT due_at FROM occurrences WHERE state='due'")} == waiting
    assert _sql(home, "SELECT 1 FROM occurrences WHERE state IN ('claimed','running','interrupted')") == []
    _quiet(caplog)


def test_an_expression_changed_in_the_file_moves_the_slot_at_the_next_scan(home, clock, caplog):
    jid = _job()
    path = home / "cron" / "jobs.json"
    path.write_text(path.read_text(encoding="utf-8").replace(DAILY, "30 10 * * *"), encoding="utf-8")
    assert _dispatch() == []
    assert _rows(home) == [("schedule", "cancelled", "28 09:00"), ("schedule", "due", "28 10:30")]
    assert _sql(home, "SELECT schedule_key FROM occurrences ORDER BY rowid") == [(DAILY,), ("30 10 * * *",)]
    cj.update_job(jid, {"schedule": DAILY})  # back on a slot it had left: the same row
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("schedule", "cancelled", "28 10:30")]
    _quiet(caplog)


def test_one_shots_end_done_or_missed_and_a_removed_job_owes_nothing(home, clock, caplog):
    ran, late, gone = (_job(schedule="2026-12-28T09:00:00+00:00", name=n) for n in ("ran", "late", "gone"))
    cj.update_job(late, {"catch_up": False})
    cj.remove_job(gone)
    clock["now"] += timedelta(hours=1)
    assert sorted(_dispatch()) == sorted([ran, late])
    owner = _claim(ran)
    assert _rows(home, ran) == [("schedule", "claimed", "28 09:00")]
    assert cj.mark_job_run(ran, True, expected_fire_owner=owner)
    cj.clear_run_claim(late)  # its dispatch failed; past its grace it is not run any more
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == []
    assert [_rows(home, j)[0][1] for j in (ran, late, gone)] == ["done", "missed", "cancelled"]
    _quiet(caplog)


def test_turned_on_later_the_first_scan_makes_the_rows_of_every_job(home, clock, caplog):
    idle, busy = _job(schedule="0 23 * * *", name="idle"), _job(name="busy")
    clock["now"] += timedelta(hours=1)
    _dispatch()
    owner = _claim(busy)
    _no_rows(home)
    assert _dispatch() == []
    assert _rows(home, idle) == [("schedule", "due", "28 23:00")]
    assert sorted(_rows(home, busy)) == [("schedule", "claimed", "28 09:00"), ("schedule", "due", "29 09:00")]
    assert cj.mark_job_run(busy, True, expected_fire_owner=owner)
    assert _rows(home, busy)[0][1] == "done"
    _quiet(caplog)


def test_a_miss_found_by_the_first_scan_that_keeps_rows_has_a_row(home, clock, caplog):
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    cj.update_job(jid, {"catch_up": False})
    _no_rows(home)
    clock["now"] += timedelta(hours=2)
    assert _dispatch() == [] and cj.get_job(jid) is None
    assert _rows(home) == [("schedule", "missed", "28 09:00")]
    _quiet(caplog)


def test_a_job_without_an_id_does_not_cost_the_others_their_rows(home, clock, caplog):
    jid = _job()
    path = home / "cron" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["jobs"].append({k: v for k, v in data["jobs"][0].items() if k != "id"} | {"name": "no id"})
    path.write_text(json.dumps(data), encoding="utf-8")
    _no_rows(home)
    _dispatch()
    assert _rows(home, jid) == [("schedule", "due", "28 09:00")]
    _quiet(caplog)


def test_a_run_now_that_takes_no_claim_is_a_row_too(home, clock, caplog):
    """``hermes cron run --wait``: the only trace on the job is its completion."""
    jid = _job()
    assert cj.mark_job_run(jid, True, defer_to_live_fire_claim=True)
    assert _rows(home) == [("schedule", "due", "28 09:00"), ("manual", "done", "28 08:00")]
    clock["now"] += timedelta(hours=1, minutes=1)  # past the slot, the run is that slot's
    assert cj.mark_job_run(jid, True, defer_to_live_fire_claim=True)
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("manual", "done", "28 08:00"),
                           ("schedule", "due", "29 09:00")]
    once = _job(schedule="2026-12-28T09:30:00+00:00", name="once")
    for _ in range(2):  # the second time it has no slot left
        assert cj.mark_job_run(once, True, defer_to_live_fire_claim=True)
    assert _rows(home, once) == [("schedule", "cancelled", "28 09:30")] + 2 * [("manual", "done", "28 09:01")]
    _quiet(caplog)


def test_an_unclaimed_run_now_uses_up_one_slot_of_two_that_are_over(home, clock, caplog):
    jid = _job()
    clock["now"] += timedelta(minutes=55)
    cj.trigger_job(jid)
    clock["now"] += timedelta(minutes=6)  # no tick ran: the run-now and the 09:00 slot both still wait
    assert cj.mark_job_run(jid, True, defer_to_live_fire_claim=True)
    assert _rows(home) == [("schedule", "missed", "28 09:00"), ("manual", "done", "28 08:55"),
                           ("schedule", "due", "29 09:00")]
    _quiet(caplog)


def test_an_unclaimed_run_now_closes_its_slot_when_the_slot_has_no_row_yet(home, clock, caplog):
    """The first build that keeps rows came after the slot, and no scan since."""
    jid, queued = _job(), _job(name="queued")
    clock["now"] += timedelta(minutes=30)
    cj.trigger_job(queued)
    clock["now"] += timedelta(minutes=31)
    _no_rows(home)
    for job_id in (jid, queued):
        assert cj.mark_job_run(job_id, True, defer_to_live_fire_claim=True)
    assert sorted(_rows(home, jid)) == [("schedule", "done", "28 09:00"), ("schedule", "due", "29 09:00")]
    assert sorted(_rows(home, queued)) == [("manual", "done", "28 08:30"), ("schedule", "due", "29 09:00"),
                                          ("schedule", "missed", "28 09:00")]
    _quiet(caplog)


@pytest.mark.parametrize("schedule, rows", [
    (DAILY, [("manual", "done", "28 09:06"), ("schedule", "cancelled", "28 09:00"), ("schedule", "due", "29 09:00")]),
    ("2026-12-28T09:00:00+00:00", [("schedule", "done", "28 09:00")]),  # the slot is still the one-shot's own
])
def test_an_unclaimed_run_now_does_not_finish_the_run_of_an_expired_claim(home, clock, caplog, schedule, rows):
    jid = _job(schedule=schedule)
    clock["now"] += timedelta(hours=1)
    _dispatch()
    _claim(jid)  # and its scheduler is gone
    clock["now"] += timedelta(seconds=cj.FIRE_CLAIM_TTL_SECONDS + 60)
    assert cj.mark_job_run(jid, True, defer_to_live_fire_claim=True)
    assert sorted(_rows(home, jid)) == rows
    _quiet(caplog)


def test_a_claim_older_than_its_row_is_not_put_on_the_slot_of_the_run_before(home, clock, caplog):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    clock["now"] += timedelta(days=1)
    owner = _claim(jid)  # a provider's: no scan stamped its dispatch
    _no_rows(home)
    assert _dispatch() == []
    assert cj.mark_job_run(jid, True, expected_fire_owner=owner)
    assert sorted(_rows(home)) == [("schedule", "done", "29 09:00"), ("schedule", "due", "30 09:00")]
    _quiet(caplog)


@pytest.mark.parametrize("early, rows", [
    (3600, [("schedule", "due", "28 09:00"), ("manual", "done", "28 08:00")]),
    (59, [("schedule", "done", "28 09:00")]),  # within the clock skew: that slot's own fire
])
def test_a_provider_fire_ahead_of_the_slot_leaves_the_slot_due(home, clock, caplog, early, rows):
    jid = _job()
    clock["now"] += timedelta(seconds=3600 - early)
    claimed = cj.claim_job_for_fire(jid, return_job=True)
    assert (claimed["_scheduled_instant"] is None) == (early == 3600)
    clock["now"] += timedelta(seconds=early - 30)
    assert cj.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
    assert _rows(home)[0] == rows[0] and sorted(_rows(home)) == sorted(rows)
    _quiet(caplog)


def test_a_scan_does_not_leave_the_owner_a_database_of_another_user(home, clock, monkeypatch):
    """A scan as root, over a store of the profile's user."""
    assert cj.get_due_jobs() == []
    assert not (home / "cron" / rs.DB_NAME).exists()
    handed_back = []
    monkeypatch.setattr(cj, "_secure_runtime_db", lambda: handed_back.append((home / "cron" / rs.DB_NAME).exists()))
    with cj._occurrence_txn():
        pass
    assert handed_back == [True]


def test_a_run_now_that_takes_a_one_shot_past_its_time_is_one_row(home, clock, caplog):
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    clock["now"] += timedelta(hours=1, seconds=30)
    cj.trigger_job(jid)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    assert _rows(home) == [("schedule", "missed", "28 09:00"), ("manual", "claimed", "28 09:00")]
    assert cj.mark_job_run(jid, True, expected_fire_owner=owner)
    assert _rows(home)[1:] == [("manual", "done", "28 09:00")]
    _quiet(caplog)


def test_a_difference_is_counted_each_time_and_logged_once_per_job_and_field(home, clock, caplog):
    jid = _job()
    for hour in (10, 11):
        _sql(home, "UPDATE occurrences SET due_at=? WHERE state='due'", f"2026-12-28T{hour}:00:00+00:00")
        _fields_decide(home)
        assert cj.get_due_jobs() == []
    said = [r.getMessage() for r in caplog.records if "record_mismatch" in r.getMessage()]
    assert said == [f"record_mismatch name=cron_occurrences key={jid} field=open old=['2026-12-28T09:00:00+00:00']"
                    " new=['2026-12-28T10:00:00+00:00']",
                    f"record_mismatch name=cron_occurrences key={jid} field=next_run_at"
                    " old='2026-12-28T09:00:00+00:00' new='2026-12-28T10:00:00+00:00'"]
    assert _sql(home, "SELECT mismatches FROM occurrence_stats") == [(4,)]


def test_a_record_with_a_text_schedule_does_not_stop_a_save(home, clock):
    """An older writer's. The scan repairs it; a save can come before."""
    jid = _job()
    cj.save_jobs([*cj.load_jobs(), {"id": "text", "name": "t", "prompt": "x", "schedule": "every 15m",
                                    "next_run_at": "2026-12-28T08:15:00+00:00"}])
    cj.update_job("text", {"name": "renamed"})
    assert cj.get_job("text")["name"] == "renamed"
    clock["now"] += timedelta(hours=1)
    assert jid in _dispatch()


@pytest.mark.parametrize("journal, lock", [("wal", "IMMEDIATE"), ("delete", "IMMEDIATE"), ("delete", "EXCLUSIVE")])
@pytest.mark.parametrize("opened", [False, True], ids=["opens", "kept"])
def test_a_locked_database_holds_the_prune_up_for_a_moment_only(home, clock, caplog, monkeypatch, journal, lock, opened):
    """Also while the prune has to open the database first. In a rollback journal a writer that commits shuts readers
    out too, so there the open itself meets the lock."""
    (home / "config.yaml").write_text(f"database: {{journal_mode: {journal}}}\n", encoding="utf-8")
    _job()
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 3.0)  # what the job's own writes wait, 30 s outside this test
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME, isolation_level=None)) as other:
        if not opened:
            rs.release_anchor(home / "cron")
        other.execute(f"BEGIN {lock}")
        began = time.monotonic()
        cj.prune_occurrences()
        held = time.monotonic() - began
        other.execute("ROLLBACK")
    assert held < 0.5
    assert "database is locked" in caplog.text


def _simulated_day(clock, monkeypatch, seed):
    """Two days of ticks with random edits, run-nows, failures and restarts. Returns every fire and the number of runs
    that ended."""
    rng, n = random.Random(seed), iter(range(10**6))
    monkeypatch.setattr(cj.uuid, "uuid4", lambda: type("U", (), {"hex": f"{next(n):012x}" + "0" * 20, "__str__": lambda s: s.hex})())
    jobs = [_job(name=f"j{i}", schedule=when, **kw) for i, (when, kw) in enumerate((
        (DAILY, {}), ("*/30 * * * *", {}), ("every 45m", {}), ("0 */3 * * *", {"catch_up": False}),
        ("2026-12-28T12:10:00+00:00", {}), ("every 2h", {"repeat": 6})))]
    fires, running, ended = [], {}, 0
    for _ in range(100):
        clock["now"] += timedelta(minutes=rng.choice((1, 7, 20, 20, 60)))
        for jid in [j for j in running if rng.random() < 0.7]:
            ok = rng.random() < 0.7
            ended += cj.mark_job_run(jid, ok, None if ok else "Script exited with code -15",
                            expected_fire_owner=running.pop(jid), model_unreachable=not ok and rng.random() < 0.3,
                            quota_hold_seconds=9000 if not ok and rng.random() < 0.3 else None)
            if not ok and rng.random() < 0.5:
                cj.request_restart_requeue(jid, "drain")
        jid, act = rng.choice(jobs), rng.random()
        if cj.get_job(jid) and not cj.is_terminal_job(cj.get_job(jid)):
            if act < 0.12:
                cj.trigger_job(jid, extra_prompt="p" if act < 0.06 else None)
            elif act < 0.2:
                cj.pause_job(jid, "sim")
            elif act < 0.4:
                cj.resume_job(jid) if cj.get_job(jid)["state"] == "paused" and jid != jobs[4] else None
            elif act < 0.45 and jid == jobs[0]:
                cj.update_job(jid, {"schedule": rng.choice((DAILY, "15 * * * *"))})
            elif act < 0.5 and jid not in running and (got := cj.claim_job_for_fire(jid, manual=True, return_job=True)):
                fires.append((clock["now"], "manual", jid))
                running[jid] = got["fire_claim"]["by"]
            elif 0.5 < act < 0.56 and jid not in running and (got := cj.claim_job_for_fire(jid, return_job=True)):
                fires.append((clock["now"], "provider", jid))
                running[jid] = got["fire_claim"]["by"]
            elif 0.56 < act < 0.62 and jid not in running:
                ended += cj.mark_job_run(jid, True, defer_to_live_fire_claim=True)
        for due in _dispatch():
            if rng.random() < 0.9 and due not in running and (got := cj.claim_job_for_fire(due, return_job=True)):
                fires.append((clock["now"], "tick", due))
                running[due] = got["fire_claim"]["by"]
    return fires, ended


@pytest.mark.parametrize("seed", range(4))
def test_two_busy_days_leave_one_row_for_each_run(home, clock, monkeypatch, caplog, seed):
    fires, ended = _simulated_day(clock, monkeypatch, seed)
    assert len(fires) > 40
    assert sum(state in ("done", "interrupted") for _, state, _ in _rows(home)) == ended
    assert {"schedule", "manual", "requeue", "retry"} >= {cause for cause, _, _ in _rows(home)} > {"schedule"}
    assert _sql(home, "SELECT job_id, due_at FROM occurrences WHERE state='done' AND cause='schedule'"
                      " GROUP BY 1, 2 HAVING count(*) > 1") == []
    _quiet(caplog)


def _old_closed_rows(home, jid):
    _sql(home, "INSERT INTO occurrences (id, job_id, due_at, cause, state, schedule_key, created_at, updated_at)"
               " WITH RECURSIVE n(i) AS (SELECT 1 UNION SELECT i+1 FROM n WHERE i<80)"
               " SELECT 'old'||i, ?, '2025-01-01T00:00:'||i, 'manual', 'cancelled', '', '', '' FROM n", jid)


def _json_mode(monkeypatch, on=True):
    monkeypatch.setenv(rs.ENV_MODE, "json") if on else monkeypatch.delenv(rs.ENV_MODE)
    return cj.load_jobs()


def test_the_json_kill_switch_keeps_the_rows_of_runs_that_are_over(home, clock, caplog, monkeypatch):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    before = cj.get_job(jid) | {"next_run_expr": DAILY}  # which only its row said
    assert _json_mode(monkeypatch) == [before]
    assert not cj._split_store()  # the switch is in effect
    assert json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"] == [before]
    assert _rows(home) == [("schedule", "done", "28 09:00")] and _sql(home, "SELECT * FROM job_runtime") == []
    clock["now"] += timedelta(days=1)  # a run in json mode has no row
    assert _dispatch() == [jid]
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _json_mode(monkeypatch)[0]["last_run_at"] == clock["now"].isoformat()
    assert _rows(home) == [("schedule", "done", "28 09:00")]
    _json_mode(monkeypatch, on=False)
    assert _dispatch() == []
    assert _rows(home) == [("schedule", "done", "28 09:00"), ("schedule", "due", "30 09:00")]
    _quiet(caplog)


def test_the_json_kill_switch_prunes_none_of_the_rows_it_kept(home, clock, monkeypatch):
    jid = _job()
    _old_closed_rows(home, jid)
    jobs = _json_mode(monkeypatch)
    cj.save_jobs(jobs)
    cj.prune_occurrences()
    assert len(_rows(home)) == 80
    _json_mode(monkeypatch, on=False)
    cj.prune_occurrences()
    assert len(_rows(home)) == 10


def test_a_locked_database_of_history_does_not_stop_json_mode(home, clock, monkeypatch):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    cj.save_jobs(_json_mode(monkeypatch))  # a new jobs.json: the next load looks at the database again
    clock["now"] += timedelta(days=1)
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.2)
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert _dispatch() == [jid]
        assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
        other.execute("ROLLBACK")
    assert _rows(home) == [("schedule", "done", "28 09:00")]


def test_a_replay_marker_read_in_json_mode_leaves_the_kept_rows_alone(home, clock, monkeypatch):
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    before = _sql(home, "SELECT * FROM occurrences")
    assert [row[4] for row in before] == ["done"]
    jobs = _json_mode(monkeypatch)
    jobs[0][shutdown_replay.REPLAY_PENDING_KEY] = {"run_id": "run-b", "marked_at": clock["now"].isoformat()}
    cj.save_jobs(jobs)
    assert sum(map(len, shutdown_replay.consume_replay_markers().values())) == 1
    assert _sql(home, "SELECT * FROM occurrences") == before


@pytest.mark.parametrize("schedule, recorded", [("2026-12-28T09:00:00+00:00", False), (DAILY, True), (DAILY, False)])
def test_a_run_cut_off_in_json_mode_is_not_taken_for_an_older_run_that_ended(home, clock, monkeypatch, schedule,
                                                                             recorded):
    monkeypatch.setattr(occurrence_store, "_now", lambda: cj._occ_instant(clock["now"].isoformat()))
    jid = _job(schedule=schedule)
    cj.trigger_job(jid)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    ended = "SELECT * FROM occurrences WHERE due_at='2026-12-28T08:00:00+00:00'"
    before = _sql(home, ended)
    assert _rows(home)[1:] == [("manual", "done", "28 08:00")]
    _json_mode(monkeypatch)
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    if schedule == DAILY:
        if recorded:  # the runner watchdog asks for the re-fire of a run whose end nobody wrote down
            assert cj.mark_job_run(jid, False, "Script exited with code -15", expected_fire_owner=owner)
        assert cj.request_restart_requeue(jid, "drain")
    else:
        assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id="run-b")
    _json_mode(monkeypatch, on=False)
    shutdown_replay.consume_replay_markers()
    cj.get_due_jobs()
    assert _sql(home, ended) == before
    assert ("manual", "done", "28 09:00") in _rows(home)  # the cut run has a row of its own


def test_a_retiring_export_names_the_runs_it_would_lose_and_the_way_to_drop_them(home, clock):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    _dispatch()
    assert cj.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    before = (home / "cron" / "jobs.json").read_bytes()
    with pytest.raises(cj.RuntimeRetireRefused, match=r"1 cron occurrence\(s\) that are over.*--drop-orphans"):
        cj.export_runtime_to_json(retire=True)
    assert (home / "cron" / "jobs.json").read_bytes() == before and len(_rows(home)) == 2
    assert cj.export_runtime_to_json(retire=True, drop_orphans=True) == 1
    assert not (home / "cron" / rs.DB_NAME).exists()


def test_old_closed_rows_are_pruned_by_the_tick(home, clock, monkeypatch):
    jid = _job()
    _old_closed_rows(home, jid)
    monkeypatch.setattr(scheduler_tick, "_tick_admitted", lambda *a, **k: 7)
    assert scheduler_tick.tick() == 7
    assert len(_rows(home)) == 11  # 10 closed, and the slot that is due
