"""Durable cron execution-ledger behavior."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def _point_ledger(monkeypatch, tmp_path):
    from cron import executions

    monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    return executions


def test_execution_transitions_are_durable(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)

    claimed = executions.create_execution("job-1", source="builtin")
    assert claimed["status"] == "claimed"
    assert claimed["claimed_at"]
    assert claimed["started_at"] is None
    assert claimed["finished_at"] is None

    running = executions.mark_execution_running(claimed["id"])
    assert running["status"] == "running"
    assert running["started_at"]

    completed = executions.finish_execution(claimed["id"], success=True)
    assert completed["status"] == "completed"
    assert completed["finished_at"]
    assert completed["error"] is None

    persisted = executions.list_executions(job_id="job-1")
    assert persisted == [completed]


def test_fresh_external_handoff_is_not_recovered_before_worker_adopts(
    monkeypatch, tmp_path
):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("handoff-job", source="builtin")
    assert executions.mark_execution_handoff_pending(record["id"]) is not None

    monkeypatch.setattr(executions, "_PROCESS_ID", "replacement-gateway")
    monkeypatch.setattr(executions, "_owner_is_live", lambda _pid, _started: False)

    assert executions.recover_interrupted_executions() == 0
    assert executions.get_execution(record["id"])["status"] == "claimed"
    adopted = executions.adopt_claimed_execution(record["id"])
    assert adopted["status"] == "running"
    assert adopted["handoff_pending"] == 0


def test_stale_external_handoff_is_recovered_unknown(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("handoff-job", source="builtin")
    pending = executions.mark_execution_handoff_pending(record["id"])

    monkeypatch.setattr(executions, "_PROCESS_ID", "replacement-gateway")
    monkeypatch.setattr(executions, "_owner_is_live", lambda _pid, _started: False)
    monkeypatch.setattr(
        executions.time,
        "time",
        lambda: pending["handoff_started_at"]
        + executions.HANDOFF_ADOPTION_GRACE_SECONDS
        + 1,
    )

    assert executions.recover_interrupted_executions() == 1
    recovered = executions.get_execution(record["id"])
    assert recovered["status"] == "unknown"
    assert recovered["handoff_pending"] == 0


def test_recovery_does_not_overwrite_concurrent_worker_adoption(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("adoption-race", source="builtin")
    pending = executions.mark_execution_handoff_pending(record["id"])
    assert pending is not None
    monkeypatch.setattr(executions, "_PROCESS_ID", "replacement-scheduler")
    monkeypatch.setattr(
        executions.time,
        "time",
        lambda: pending["handoff_started_at"]
        + executions.HANDOFF_ADOPTION_GRACE_SECONDS
        + 1,
    )

    def adopt_while_liveness_is_checked(_pid, _started_at):
        monkeypatch.setattr(executions, "_PROCESS_ID", "external-worker")
        monkeypatch.setattr(executions.os, "getpid", lambda: 4242)
        monkeypatch.setattr(executions, "_process_start_time", lambda _pid: 9876)
        assert executions.adopt_claimed_execution(record["id"]) is not None
        return False

    monkeypatch.setattr(executions, "_owner_is_live", adopt_while_liveness_is_checked)

    assert executions.recover_interrupted_executions() == 0
    current = executions.get_execution(record["id"])
    assert current is not None
    assert current["status"] == "running"
    assert current["process_id"] == "external-worker"
    assert current["pid"] == 4242


def test_foreign_process_cannot_start_or_finish_execution(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("owner-fence", source="builtin")
    original_process_id = executions._PROCESS_ID
    original_pid = record["pid"]

    monkeypatch.setattr(executions, "_PROCESS_ID", "foreign-process")
    monkeypatch.setattr(executions.os, "getpid", lambda: original_pid + 1)
    assert executions.mark_execution_running(record["id"]) is None
    assert executions.finish_execution(record["id"], success=True) is None

    monkeypatch.setattr(executions, "_PROCESS_ID", original_process_id)
    monkeypatch.setattr(executions.os, "getpid", lambda: original_pid)
    assert executions.mark_execution_running(record["id"]) is not None
    assert executions.finish_execution(record["id"], success=True) is not None


def test_execution_ledger_follows_the_current_profile_home(monkeypatch, tmp_path):
    from cron import executions

    current_home = {"path": tmp_path / "default"}
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(executions, "get_hermes_home", lambda: current_home["path"])

    default_row = executions.create_execution("default-job", source="builtin")
    current_home["path"] = tmp_path / "worker"
    worker_row = executions.create_execution("worker-job", source="builtin")

    assert executions.list_executions() == [worker_row]
    current_home["path"] = tmp_path / "default"
    assert executions.list_executions() == [default_row]
    assert (tmp_path / "default" / "cron" / "executions.db").is_file()
    assert (tmp_path / "worker" / "cron" / "executions.db").is_file()


def test_terminal_execution_cannot_be_rewritten(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("immutable", source="builtin")
    executions.mark_execution_running(record["id"])
    executions.finish_execution(record["id"], success=True)

    assert executions.finish_execution(
        record["id"], success=False, error="late writer"
    ) is None
    assert executions.latest_execution("immutable")["status"] == "completed"


def test_retention_bounds_terminal_history_but_preserves_inflight(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 3)
    inflight = executions.create_execution("live", source="builtin")
    executions.mark_execution_running(inflight["id"])
    for index in range(8):
        row = executions.create_execution(f"done-{index}", source="builtin")
        executions.finish_execution(row["id"], success=True)

    records = executions.list_executions(limit=100)
    assert len([row for row in records if row["status"] == "completed"]) == 3
    assert executions.latest_execution("live")["status"] == "running"


def test_finish_pruning_work_is_bounded_by_history_cap_not_proof_count(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    from datetime import datetime, timezone

    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 50)
    monkeypatch.setattr(executions, "_hermes_now", lambda: datetime(2026, 1, 2, tzinfo=timezone.utc))
    work = []
    for size in (100, 10000):
        executions.close_shared_connections()
        monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_path / str(size) / "executions.db")
        with executions._transaction() as conn:
            # Seed the pre-upgrade schema so the reopen must migrate a real legacy ledger.
            conn.execute("DROP TRIGGER IF EXISTS execution_proof_insert")
            conn.execute("DROP TRIGGER IF EXISTS execution_proof_update")
            for index in conn.execute("PRAGMA index_list(executions)").fetchall():
                if index["name"] in {"idx_executions_rewind_proof", "idx_executions_prunable_finish",
                                     "idx_executions_prunable_finish_v3", "idx_executions_terminal_finish_v2"}:
                    conn.execute('DROP INDEX ' + index["name"])
            if any(r["name"] == "rewind_proof" for r in conn.execute("PRAGMA table_info(executions)")):
                conn.execute("ALTER TABLE executions DROP COLUMN rewind_proof")
            conn.executemany(
                "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,"
                "finished_at,scheduled_instant) VALUES (?,?, 'test','seed',1,'completed',?,?,?)",
                [(str(i), str(i), stamp, stamp, stamp) for i in range(size)],
            )
        # Reopen exercises the same migration as a pre-upgrade ledger, not a mock cache.
        executions.close_shared_connections()
        row = executions.create_execution("finishing", source="builtin", scheduled_instant=stamp)
        with executions._transaction() as conn:
            steps = [0]
            def progress():
                steps[0] += 1
                return 0
            conn.set_progress_handler(progress, 100)
        try:
            assert executions.finish_execution(row["id"], success=True) is not None
        finally:
            conn.set_progress_handler(None, 0)
        work.append(steps[0])
    print("SQLite VM callbacks at 100/10000 proofs:", work)
    assert work[1] <= work[0] * 3 + 100, work
    executions.close_shared_connections()


def test_incremental_prune_matches_reader_predicate_and_legacy_retention(monkeypatch, tmp_path):
    """Raw writes model an older gateway finishing during a rolling upgrade."""
    executions = _point_ledger(monkeypatch, tmp_path)
    from cron.occurrences import proves_slot, scheduled_instant
    from datetime import datetime, timedelta, timezone
    import random

    rng = random.Random(17)
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    with executions._transaction() as conn:
        for i in range(120):
            cap = (0, 1, 7, 20)[i % 4]
            monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", cap)
            slot = (now + timedelta(seconds=rng.randrange(-300, 300))).isoformat()
            finished = (None, "malformed", "2026-01-02T00:00:00", now.isoformat(),
                        now.astimezone(timezone(timedelta(hours=-5))).isoformat())[i % 5]
            status = ("completed", "completed", "failed", "unknown", "running")[i % 5]
            if i % 11 == 0:
                slot = "not-an-instant"
            conn.execute(
                "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,"
                "finished_at,scheduled_instant) VALUES (?,?, 'test','external',1,?,?,?,?)",
                (str(i), str(i % 9), status, now.isoformat(), finished, slot),
            )
            proofs = set(executions._rewind_proof_ids(conn))
            recent = {r[0] for r in conn.execute(
                "SELECT id FROM executions WHERE status IN ('completed','failed','unknown') "
                "ORDER BY julianday(finished_at) DESC, finished_at DESC, "
                "julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT ?", (cap,))}
            inflight = {r[0] for r in conn.execute(
                "SELECT id FROM executions WHERE status IN ('claimed','running')")}
            executions._prune_unlocked(conn)
            assert {r[0] for r in conn.execute("SELECT id FROM executions")} == proofs | recent | inflight
            assert {r[0] for r in conn.execute("SELECT id FROM executions WHERE rewind_proof=1")} == proofs
            for row in conn.execute("SELECT * FROM executions WHERE rewind_proof=1"):
                canonical = scheduled_instant(row["scheduled_instant"])
                assert canonical and proves_slot(row["finished_at"] or row["claimed_at"], canonical)
    assert "rewind_proof" not in executions.list_executions(limit=1)[0]
    executions.close_shared_connections()


def test_failed_runs_outlive_the_fleet_wide_cap_for_a_day(monkeypatch, tmp_path, capsys):
    """The cap is about 20 minutes on a busy host, so a morning's failures were gone by mid-morning."""
    from datetime import datetime, timedelta, timezone
    from hermes_cli.cron import cron_runs

    executions = _point_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 2)
    clock = [datetime(2026, 1, 1, 8, tzinfo=timezone.utc)]
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock[0])

    def run(job, *, success):
        row = executions.create_execution(job, source="builtin")
        clock[0] += timedelta(seconds=1)
        executions.finish_execution(row["id"], success=success, error=None if success else "cut")
        return row["id"]

    failed = run("daily", success=False)
    rerun = run("daily", success=True)
    broken = run("broken", success=False)
    clock[0] += timedelta(hours=23)
    for index in range(5):
        run(f"busy-{index}", success=True)

    cron_runs("broken")
    assert broken in capsys.readouterr().out
    assert executions.get_execution(failed) is not None
    # The good run that followed the failure is still the job's latest one.
    assert executions.latest_execution("daily")["id"] == rerun
    assert {r["job_id"] for r in executions.list_executions(limit=9)} == {"daily", "broken", "busy-3", "busy-4"}

    clock[0] += timedelta(hours=1)
    run("busy-5", success=True)
    run("busy-6", success=True)
    assert {r["job_id"] for r in executions.list_executions(limit=9)} == {"busy-5", "busy-6"}
    executions.close_shared_connections()


def test_a_failed_run_is_kept_a_full_day_across_a_dst_start(monkeypatch, tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    executions = _point_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 1)
    zone = ZoneInfo("America/New_York")
    clock = [datetime(2026, 3, 7, 12, 30, tzinfo=zone)]
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock[0])
    failed = executions.create_execution("broken", source="builtin")
    executions.finish_execution(failed["id"], success=False, error="cut")
    clock[0] = datetime(2026, 3, 8, 13, 0, tzinfo=zone)  # 23.5 hours later: the clocks went forward
    other = executions.create_execution("other", source="builtin")
    executions.finish_execution(other["id"], success=True)
    assert executions.get_execution(failed["id"]) is not None
    executions.close_shared_connections()


def test_finish_pruning_work_does_not_grow_with_the_failures_it_keeps(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    stamp = executions._hermes_now().isoformat()
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 50)
    work = []
    for size in (100, 10000):
        executions.close_shared_connections()
        monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_path / str(size) / "executions.db")
        with executions._transaction() as conn:
            conn.executemany(
                "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,finished_at) "
                "VALUES (?,?, 'test','seed',1,'failed',?,?)",
                [(str(i), str(i % 40), stamp, stamp) for i in range(size)])
            steps = [0]

            def progress():
                steps[0] += 1
                return 0
            conn.set_progress_handler(progress, 100)
            executions._prune_unlocked(conn)
            conn.set_progress_handler(None, 0)
            assert conn.execute("SELECT count(*) FROM executions").fetchone()[0] == size
        work.append(steps[0])
    assert work[1] <= work[0] * 3 + 100, work
    executions.close_shared_connections()


def test_recently_finished_long_running_execution_survives_retention(
    monkeypatch, tmp_path
):
    executions = _point_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 1)
    long_running = executions.create_execution("long-running", source="builtin")
    assert executions.mark_execution_running(long_running["id"]) is not None
    newer = executions.create_execution("newer", source="builtin")
    assert executions.finish_execution(newer["id"], success=True) is not None

    finished = executions.finish_execution(long_running["id"], success=True)

    assert finished is not None
    assert finished["status"] == "completed"
    assert executions.get_execution(long_running["id"])["status"] == "completed"
    assert executions.get_execution(newer["id"]) is None


def test_corrupt_store_fails_closed_without_overwrite(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    executions.EXECUTIONS_FILE.parent.mkdir(parents=True)
    executions.EXECUTIONS_FILE.write_bytes(b"not a sqlite database")

    with __import__("pytest").raises(sqlite3.DatabaseError):
        executions.create_execution("new", source="builtin")
    assert executions.EXECUTIONS_FILE.read_bytes() == b"not a sqlite database"


def test_cron_runs_cli_prints_execution_history(monkeypatch, tmp_path, capsys):
    executions = _point_ledger(monkeypatch, tmp_path)
    row = executions.create_execution("cli-job", source="builtin")
    executions.finish_execution(row["id"], success=False, error="boom")
    from hermes_cli.cron import cron_runs

    cron_runs("cli-job", limit=10)

    output = capsys.readouterr().out
    assert row["id"] in output
    assert "failed" in output
    assert "boom" in output


def test_quick_backup_includes_execution_ledger():
    from hermes_cli.backup import _QUICK_STATE_FILES

    assert "cron/executions.db" in _QUICK_STATE_FILES


def test_recovery_does_not_mark_live_process_execution_unknown(monkeypatch, tmp_path):
    executions = _point_ledger(monkeypatch, tmp_path)
    record = executions.create_execution("still-live", source="builtin")
    executions.mark_execution_running(record["id"])

    assert executions.recover_interrupted_executions() == 0
    assert executions.latest_execution("still-live")["status"] == "running"


def test_restart_marks_interrupted_execution_unknown_without_requeue(tmp_path):
    """Real temp-HERMES_HOME subprocess restart: in-flight is audit-only unknown."""
    home = tmp_path / "home"
    repo = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    env["PYTHONPATH"] = str(repo)

    create = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cron.executions import create_execution, mark_execution_running; "
            "r=create_execution('restart-job', source='builtin'); "
            "mark_execution_running(r['id']); print(r['id'])",
        ],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    execution_id = create.stdout.strip()

    recover = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from cron.executions import recover_interrupted_executions, list_executions; "
            "print(recover_interrupted_executions()); "
            "print(json.dumps(list_executions(job_id='restart-job'))) ",
        ],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    lines = recover.stdout.strip().splitlines()
    assert lines[0] == "1"
    records = json.loads(lines[1])
    assert len(records) == 1
    assert records[0]["id"] == execution_id
    assert records[0]["status"] == "unknown"
    assert records[0]["finished_at"]
    assert "restart" in records[0]["error"].lower()
    # Recovery only classifies the old attempt. It must not manufacture a new
    # claimed record (which would imply an automatic retry).
    assert [r["status"] for r in records] == ["unknown"]


def test_generic_submit_failure_finishes_attempt_and_releases_guard(monkeypatch):
    from cron import scheduler

    class BrokenPool:
        def submit(self, _callable):
            raise ValueError("executor rejected")

    finished = []
    monkeypatch.setattr(
        scheduler, "create_execution",
        lambda *_args, **_kwargs: {"id": "exec-submit-fail"},
    )
    monkeypatch.setattr(
        scheduler, "finish_execution",
        lambda execution_id, **kwargs: finished.append((execution_id, kwargs)),
    )
    monkeypatch.setattr(scheduler, "get_due_jobs", lambda: [{"id": "submit-fail"}])
    monkeypatch.setattr(scheduler, "claim_job_for_fire", lambda _job_id: True)
    monkeypatch.setattr(scheduler, "_get_parallel_pool", lambda _workers: BrokenPool())

    assert scheduler.tick(verbose=False, sync=False) == 0
    assert finished == [
        ("exec-submit-fail", {
            "success": False,
            "error": "Executor dispatch failed: executor rejected",
        })
    ]
    assert "submit-fail" not in scheduler.get_running_job_ids()


def test_run_one_job_records_running_then_terminal(monkeypatch):
    from cron import scheduler

    events = []
    run_execution_ids = []
    monkeypatch.setattr(
        scheduler,
        "mark_execution_running",
        lambda execution_id: events.append(("running", execution_id)) or {},
        raising=False,
    )
    monkeypatch.setattr(
        scheduler,
        "finish_execution",
        lambda execution_id, **kwargs: events.append(("finish", execution_id, kwargs)),
        raising=False,
    )
    monkeypatch.setattr(scheduler, "claim_dispatch", lambda _job_id: True)

    def fake_run_job(job, *, defer_agent_teardown=None, execution_id=None, **_kw):
        run_execution_ids.append(execution_id)
        return True, "output", "response", None

    monkeypatch.setattr(scheduler, "run_job", fake_run_job)
    monkeypatch.setattr(scheduler, "save_job_output", lambda *_args: None)
    monkeypatch.setattr(scheduler, "_deliver_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(scheduler, "mark_job_run", lambda *_args, **_kwargs: None)

    assert scheduler.run_one_job({"id": "job-3", "execution_id": "exec-3"}) is True
    assert run_execution_ids == ["exec-3"]
    assert events[0] == ("running", "exec-3")
    assert events[-1][0:2] == ("finish", "exec-3")
    assert events[-1][2]["success"] is True


def test_provider_start_recovers_interrupted_records_before_tick(monkeypatch):
    import cron.scheduler_provider as provider

    events = []
    stop = __import__("threading").Event()
    stop.set()
    monkeypatch.setattr(
        "cron.executions.recover_interrupted_executions",
        lambda: events.append("recover") or 0,
        raising=False,
    )
    monkeypatch.setattr("cron.jobs.record_ticker_heartbeat", lambda **_kwargs: events.append("heartbeat"))

    provider.InProcessCronScheduler().start(stop, interval=1)

    assert events[:2] == ["recover", "heartbeat"]


def test_external_provider_start_recovers_interrupted_records(monkeypatch):
    from plugins.cron_providers.chronos import ChronosCronScheduler

    provider = ChronosCronScheduler()
    provider._client = type("Client", (), {"arm": lambda self, **kwargs: None})()
    events = []
    monkeypatch.setattr(
        "cron.executions.recover_interrupted_executions",
        lambda: events.append("recover") or 0,
    )
    monkeypatch.setattr(provider, "reconcile", lambda: events.append("reconcile"))

    provider.start(__import__("threading").Event())

    assert events == ["recover", "reconcile"]


class _TrackingConnection:
    """Delegates to a real sqlite3.Connection while recording close() calls.

    sqlite3.Connection is a static C type: it has no per-instance __dict__
    and its class methods can't be monkeypatched, so open/close tracking is
    done via a delegating wrapper returned in place of the real connection.
    """

    def __init__(self, real, closed_ids):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_closed_ids", closed_ids)

    def close(self):
        self._closed_ids.append(id(self._real))
        self._real.close()

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._real.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __setattr__(self, name, value):
        setattr(self._real, name, value)


def _count_open_connections(executions, monkeypatch):
    """Wrap sqlite3.connect to track open/close balance for the ledger module."""
    opened_ids = []
    closed_ids = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened_ids.append(id(conn))
        return _TrackingConnection(conn, closed_ids)

    monkeypatch.setattr(executions.sqlite3, "connect", tracking_connect)
    return opened_ids, closed_ids


def test_ledger_calls_do_not_grow_connections(monkeypatch, tmp_path):
    """Regression for #69567 (one leaked connection + WAL/SHM fds per call) and t_e92870f8 (a
    connection opened and closed per call made each claim ~100 ms): any number of ledger calls,
    including an early return mid-transaction, use ONE connection per ledger file, leave no
    transaction open, and every connection is closed on demand."""
    executions = _point_ledger(monkeypatch, tmp_path)
    executions.close_shared_connections()
    opened, closed = _count_open_connections(executions, monkeypatch)

    for _ in range(3):
        record = executions.create_execution("leak-check", source="builtin")
        executions.mark_execution_running(record["id"])
        executions.finish_execution(record["id"], success=True)
    assert executions.mark_execution_running("does-not-exist") is None  # early return
    executions.list_executions(job_id="leak-check")
    executions.latest_executions(["leak-check"])
    executions.recover_interrupted_executions()

    assert len(opened) == 1
    with executions._lock:
        assert not executions._shared_connection(executions.EXECUTIONS_FILE).in_transaction
    executions.close_shared_connections()
    assert sorted(opened) == sorted(closed)


def test_replaced_ledger_file_gets_a_fresh_connection(monkeypatch, tmp_path):
    """A restore swaps executions.db by rename: the next call must read the restored file, not the
    unlinked inode a cached connection still holds."""
    executions = _point_ledger(monkeypatch, tmp_path)
    path = executions.EXECUTIONS_FILE
    executions.create_execution("kept", source="builtin")
    with executions._lock:
        executions._shared_connection(path).execute("PRAGMA wal_checkpoint(TRUNCATE)")
    restored = tmp_path / "restored.db"
    with sqlite3.connect(restored) as snap:  # an older snapshot: same schema, no rows
        executions._initialize_schema(snap)
    dropped = executions.create_execution("not-in-snapshot", source="builtin")
    with executions._lock:
        executions._shared_connection(path).execute("PRAGMA wal_checkpoint(TRUNCATE)")
    os.replace(restored, path)

    assert executions.get_execution(dropped["id"]) is None
    executions.close_shared_connections()






def test_job_listing_exposes_latest_execution(monkeypatch, tmp_path):
    from cron import jobs

    monkeypatch.setattr(jobs, "CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr(jobs, "JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", tmp_path / "cron" / "output")
    executions = _point_ledger(monkeypatch, tmp_path)

    job = jobs.create_job(prompt="audit me", schedule="every 1h", name="audit")
    record = executions.create_execution(job["id"], source="builtin")
    executions.mark_execution_running(record["id"])

    listed = jobs.list_jobs(include_disabled=True)
    assert listed[0]["latest_execution"]["id"] == record["id"]
    assert listed[0]["latest_execution"]["status"] == "running"


def test_history_orders_by_instant_across_dst_fall_back(monkeypatch, tmp_path):
    """01:10-05:00 is 20 minutes after 01:50-04:00 but sorts first as text."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    executions = _point_ledger(monkeypatch, tmp_path)
    new_york = ZoneInfo("America/New_York")
    first_pass = datetime(2026, 11, 1, 1, 50, tzinfo=new_york, fold=0)
    second_pass = datetime(2026, 11, 1, 1, 10, tzinfo=new_york, fold=1)
    monkeypatch.setattr(executions, "_hermes_now", lambda: first_pass)
    earlier = executions.create_execution("dst-job", source="builtin")
    monkeypatch.setattr(executions, "_hermes_now", lambda: second_pass)
    later = executions.create_execution("dst-job", source="builtin")
    assert later["claimed_at"] < earlier["claimed_at"]

    assert executions.latest_execution("dst-job")["id"] == later["id"]
    assert executions.latest_executions(["dst-job"])["dst-job"]["id"] == later["id"]
    assert [r["id"] for r in executions.list_executions(job_id="dst-job")] == [
        later["id"], earlier["id"],
    ]
    page = executions.list_executions(job_id="dst-job", before_claimed_at=later["claimed_at"])
    assert [r["id"] for r in page] == [earlier["id"]]
