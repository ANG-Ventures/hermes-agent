"""Upstream's cron store health (v0.21.6) fitted to the fork's SQLite runtime split (parity slice 1).

Upstream's own tests run with the store in one JSON file. These run in the fork's default mode, where the
hot fields live in ``cron/runtime_state.db`` and jobs.json holds the definitions.
"""

import errno
import time
from datetime import timedelta

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    from cron import jobs, store_health

    store_health._degraded.clear()
    store_health._recovered.clear()
    jobs.create_job(prompt="tick", schedule="every 5m", name="seed")
    yield jobs, store_health, jobs._current_cron_store().cron_dir
    store_health._degraded.clear()
    store_health._recovered.clear()


def _outage(store_health, cron_dir, site):
    store_health.note_unwritable(OSError(errno.ENOSPC, "No space left on device"), "test", site, cron_dir=cron_dir)


def test_a_full_disk_in_sqlite_surfaces_as_an_unwritable_store(store):
    jobs, _health, _dir = store
    with pytest.raises(OSError) as caught:
        with jobs._runtime_txn() as conn:
            conn.execute("CREATE TABLE filler (x)")
            conn.execute("PRAGMA max_page_count = 1")  # clamps to the current size: the next page is "disk full"
            conn.execute("INSERT INTO filler VALUES (zeroblob(1000000))")
    assert caught.value.errno == errno.ENOSPC


def test_a_row_commit_ends_only_an_outage_that_stopped_dispatch(store):
    jobs, health, cron_dir = store
    _outage(health, cron_dir, "scan")  # only jobs.json failed: SQLite committing proves nothing about it
    with jobs._runtime_txn():
        pass
    assert health.degraded_record(cron_dir) is not None

    _outage(health, cron_dir, "claim")
    with jobs._runtime_txn(lands=False):
        pass
    assert health.degraded_record(cron_dir) is not None
    with jobs._runtime_txn():
        pass
    assert health.degraded_record(cron_dir) is None


def test_the_first_step_of_a_two_phase_save_does_not_end_the_outage(store, monkeypatch):
    jobs, health, cron_dir = store
    _outage(health, cron_dir, "claim")

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(jobs, "_stage_jobs_payload", full)
    records = jobs.load_jobs()
    records[0]["name"] = "renamed"  # a definition change writes both the rows and jobs.json
    with pytest.raises(OSError), jobs._jobs_lock():
        jobs.save_jobs(records)
    assert health.degraded_record(cron_dir) is not None


def test_an_idle_recheck_confirms_recovery_with_an_unchanged_save(store):
    jobs, health, cron_dir = store
    _outage(health, cron_dir, "scan")
    health.recheck_idle()
    assert health.degraded_record(cron_dir) is None


def test_a_scan_keeps_the_recovery_window_for_the_other_lanes_one_shot(store):
    jobs, health, cron_dir = store
    from cron.lanes import job_lane

    due = jobs._hermes_now() - timedelta(minutes=1)
    job = jobs.create_job(prompt="once", schedule=(due + timedelta(hours=1)).isoformat(), name="agent-once")
    records = jobs.load_jobs()
    for record in records:
        if record["id"] == job["id"]:
            record["next_run_at"] = record["schedule"]["run_at"] = due.isoformat()
    lane = job_lane(next(r for r in records if r["id"] == job["id"]))
    with jobs._jobs_lock():
        jobs.save_jobs(records)
    _outage(health, cron_dir, "claim")
    health._degraded[health._key(cron_dir)].since = time.time() - 600
    health.note_writable(cron_dir)

    with jobs._jobs_lock():
        jobs._get_due_jobs_locked("script" if lane == "agent" else "agent")
    assert health.outage_covers(cron_dir, due.timestamp(), 0)


def test_correcting_a_counted_run_clears_the_failure_it_stamped(store):
    jobs, _health, _dir = store
    job_id = jobs.load_jobs()[0]["id"]
    jobs.mark_job_run(job_id, False, "interrupted")
    failed = jobs.get_job(job_id)
    assert failed["last_failure"]

    assert jobs.correct_counted_run_outcome(job_id, True, None, last_run_at=failed["last_run_at"])
    assert jobs.get_job(job_id)["last_failure"] is None
