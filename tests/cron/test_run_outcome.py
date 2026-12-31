"""A cron script run returns and stores a typed outcome (cron/run_outcome.py, ontology A1 fault 8).

The runner knew the exit code and why a process died, returned ``(bool, str)``, and later code read the code
back out of the text. The text must stay byte for byte (pages and incident signatures are built from it), so
the expected strings below are written out, not built from ``sentence``.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from cron import run_outcome
from cron.run_outcome import RunOutcome, from_exit, from_row, sentence, to_row
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")

SKEW_REFIRE = ("It will re-run once as soon as the cron runner is back on the new code and the killed run's "
               "processes are gone (normally within minutes), not at its next scheduled time.")


@pytest.fixture
def env(hermes_env):
    import cron.scheduler as sched

    def reset():
        sched.clear_shutdown()
        with sched._script_procs_lock:
            for flags in (sched._restart_killed_job_ids, sched._refire_withheld_job_ids,
                          sched._refire_spent_withheld_job_ids, sched._skew_interrupted_job_ids):
                flags.clear()

    reset()
    yield hermes_env
    reset()


def _script(home: Path, body: str) -> Path:
    path = home / "scripts" / "probe.sh"
    path.write_text(body, encoding="utf-8")
    return path


def _job(home: Path, body: str, **fields) -> dict:
    from cron.jobs import create_job, get_job, update_job

    _script(home, body)
    job = create_job(prompt=None, schedule="every 30m", name="probe", script="probe.sh", no_agent=True,
                     deliver="local")
    if fields:
        update_job(job["id"], fields)
    return get_job(job["id"])


def _run(home: Path, body: str, **kwargs) -> tuple[bool, str, RunOutcome]:
    from cron import scheduler_script

    _script(home, body)
    seen: list[RunOutcome] = []
    ok, text = scheduler_script._run_job_script("probe.sh", on_outcome=seen.append, **kwargs)
    return ok, text, *seen


def _stored(job_id: str) -> tuple[dict, dict]:
    from cron.executions import latest_execution
    from cron.jobs import get_job

    return get_job(job_id), latest_execution(job_id)


def _columns(row: dict) -> tuple:
    return row["outcome_kind"], row["exit_code"], row["cut_by"]


# --- stored -------------------------------------------------------------------------------------


@pytest.mark.parametrize("fire", ["run_one_job", "run_job_now"])
def test_a_script_that_prints_the_deferred_sentence_and_exits_1_is_stored_as_failed(env, fire):
    import cron.scheduler as sched

    job = _job(env, "echo 'Script exited with code 76'\nexit 1\n")
    if fire == "run_one_job":
        sched.run_one_job(job)
    else:
        sched.run_job_now(job["id"])
    got, row = _stored(job["id"])
    assert row["status"] == "failed"
    assert _columns(row) == ("failed", 1, None)
    assert got["last_status"] == "error"
    assert got["last_error"] == "Script exited with code 1\nstdout:\nScript exited with code 76"
    assert got["last_outcome"] == {"v": 1, "kind": "failed", "rc": 1, "cut_by": None, "refire": False,
                                   "at": got["last_run_at"]}


def test_a_good_hand_run_of_a_script_replaces_its_kept_failure(env, monkeypatch):
    """A failed row is kept for a day; the fixed script's ``cron run --wait`` must be the newer attempt."""
    import cron.scheduler as sched
    from cron import executions

    monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 1)
    job = _job(env, "exit 1")
    sched.run_one_job(job)
    failed = _stored(job["id"])[1]
    assert failed["status"] == "failed"

    _script(env, "echo fixed")
    assert sched.run_job_now(job["id"])["success"]
    other = executions.create_execution("unrelated", source="builtin")
    executions.finish_execution(other["id"], success=True)

    got, row = _stored(job["id"])
    assert (got["last_status"], row["status"]) == ("ok", "completed")
    assert executions.get_execution(failed["id"]) is not None


@pytest.mark.parametrize("body, fields, columns, row_status, last_status", [
    ("echo fine", {}, ("ok", 0, None), "completed", "ok"),
    ("exit 76", {}, ("deferred", 76, None), "failed", "deferred"),
    ("echo 1 finding; exit 4", {"findings_rc": 4}, ("findings", 4, None), "completed", "error"),
    ("echo 1 finding; exit 4", {}, ("failed", 4, None), "failed", "error"),
])
def test_both_stores_carry_the_outcome_beside_todays_status(env, body, fields, columns, row_status, last_status):
    import cron.scheduler as sched

    job = _job(env, body, **fields)
    sched.run_one_job(job)
    got, row = _stored(job["id"])
    assert (row["status"], got["last_status"]) == (row_status, last_status)
    assert _columns(row) == columns
    assert (got["last_outcome"]["kind"], got["last_outcome"]["rc"]) == columns[:2]
    assert "finding\n" not in json.dumps(got["last_outcome"]) and "fine" not in json.dumps(got["last_outcome"])


def test_a_run_without_a_script_outcome_clears_the_previous_one(env):
    import cron.scheduler as sched
    from cron.executions import create_execution, finish_execution
    from cron.jobs import mark_job_run

    job = _job(env, "exit 3")
    sched.run_one_job(job)
    assert _stored(job["id"])[0]["last_outcome"]["rc"] == 3
    other = create_execution(job["id"], source="direct")
    mark_job_run(job["id"], False, "provider said no")
    finish_execution(other["id"], success=False, error="provider said no")
    got, row = _stored(job["id"])
    assert "last_outcome" not in got
    assert row["id"] == other["id"] and _columns(row) == (None, None, None)


def test_an_outcome_is_stored_only_by_its_own_run():
    with run_outcome.scope("job-a", "exec-a"):
        run_outcome.note(RunOutcome("failed", 3))
        other = {"id": "job-b", "last_outcome": {"v": 1}}
        run_outcome.stamp_job(other)
        assert "last_outcome" not in other
        assert run_outcome.execution_columns("exec-b") == (None, None, None)
        assert run_outcome.execution_columns("exec-a") == ("failed", 3, None)
    assert run_outcome.execution_columns("exec-a") == (None, None, None)


def test_an_older_ledger_gets_the_columns_and_keeps_its_rows(env):
    from cron import executions

    done = executions.create_execution("j1", source="direct")
    executions.finish_execution(done["id"], success=False, error="Script exited with code 3")
    executions.close_shared_connections()
    path = executions.ledger_path()
    with sqlite3.connect(path) as conn:
        for column in ("outcome_kind", "exit_code", "cut_by"):
            conn.execute(f"ALTER TABLE executions DROP COLUMN {column}")
    conn.close()
    row = executions.get_execution(done["id"])
    assert row["status"] == "failed" and row["error"] == "Script exited with code 3"
    assert _columns(row) == (None, None, None)


def _outlived(home: Path, *, counted: bool = True) -> tuple[dict, Path]:
    """A script that exited 4 after its gateway died; ``counted``: restart recovery marked the job."""
    from cron import script_outcome_records as records
    from cron.executions import create_execution, give_up_execution
    from cron.jobs import mark_job_run

    job = _job(home, "exit 0", findings_rc=[4, 5])
    row = create_execution(job["id"], source="scheduled")
    base = records.begin(job["id"], row["id"])
    meta = json.loads(Path(f"{base}.json").read_text(encoding="utf-8"))
    meta.update(owner_pid=2 ** 22 - 7, owner_started_at=1)  # a pid that is not running
    Path(f"{base}.json").write_text(json.dumps(meta), encoding="utf-8")
    Path(f"{base}.out").write_text("Script exited with code 76\n", encoding="utf-8")
    Path(f"{base}.rc").write_text("4\n", encoding="utf-8")
    give_up_execution(row["id"], reason="owner gone")
    if counted:
        mark_job_run(job["id"], False, "Interrupted: the scheduler process exited", status="unknown")
    return job, base


def _reports(job_id: str) -> list[str]:
    from cron.jobs import _job_output_dir

    return [doc.read_text(encoding="utf-8") for doc in sorted(_job_output_dir(job_id).glob("*.md"))]


@contextlib.contextmanager
def _ledger_refuses_outcomes():
    from cron.executions import ledger_path

    with contextlib.closing(sqlite3.connect(ledger_path())) as conn:
        conn.execute("CREATE TRIGGER refuse BEFORE UPDATE OF exit_code ON executions "
                     "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        yield
        conn.execute("DROP TRIGGER refuse")


@pytest.mark.parametrize("counted", [True, False], ids=["recovery-counted-it", "not-counted"])
def test_a_script_that_outlived_the_gateway_gets_the_same_outcome(env, counted):
    from cron import script_outcome_records as records

    job, base = _outlived(env, counted=counted)
    # A ledger that cannot be written keeps the exit record and grades nothing yet. The output is saved at
    # once, because a newer run drops the record.
    before = _stored(job["id"])[0].get("last_error")
    with _ledger_refuses_outcomes():
        assert records.settle() == 0
    first = _reports(job["id"])
    assert len(first) == 1 and "Script exited with code 76" in first[0]
    assert Path(f"{base}.rc").exists() and _stored(job["id"])[0].get("last_error") == before

    assert records.settle() == 1
    assert _reports(job["id"]) == first and not list(base.parent.glob(f"{base.name}*"))
    got, stored = _stored(job["id"])
    assert got["last_status"] == "error"
    assert got["last_error"] == ("Script exited with code 4 (read from the script's own exit status after the "
                                 "scheduler restarted mid-run)")
    assert got["last_outcome"] == {"v": 1, "kind": "findings", "rc": 4, "cut_by": None, "refire": False,
                                   "at": got["last_run_at"]}
    assert stored["status"] == "unknown"  # terminal rows keep the status recovery wrote
    assert _columns(stored) == ("findings", 4, None)


def test_retried_passes_do_not_push_out_older_reports(env, monkeypatch):
    from datetime import timedelta

    from cron import jobs
    from cron import script_outcome_records as records

    job, base = _outlived(env)
    monkeypatch.setattr(jobs, "_cron_output_keep", lambda: 2)
    real_now = jobs._hermes_now
    monkeypatch.setattr(jobs, "_hermes_now", lambda: real_now() - timedelta(hours=1))
    jobs.save_job_output(job["id"], "an older report")
    base.parent.chmod(0o500)  # nothing can be written beside the exit record
    try:
        with _ledger_refuses_outcomes():
            for second in (1, 2):
                monkeypatch.setattr(jobs, "_hermes_now", lambda s=second: real_now() + timedelta(seconds=s))
                assert records.settle() == 0
    finally:
        base.parent.chmod(0o700)
    older, recovered = _reports(job["id"])
    assert older == "an older report" and "Script exited with code 76" in recovered


def test_the_ledger_gets_the_outcome_although_the_output_cannot_be_saved(env):
    from cron import script_outcome_records as records
    from cron.executions import create_execution, get_execution
    from cron.jobs import _job_output_dir

    job, base = _outlived(env)
    blocker = _job_output_dir(job["id"])
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory", encoding="utf-8")
    assert records.settle() == 0
    got, row = _stored(job["id"])
    assert _columns(row) == ("findings", 4, None)
    assert Path(f"{base}.rc").exists() and got["last_status"] == "unknown"  # kept, not graded

    create_execution(job["id"], source="direct")  # a newer attempt drops the record
    assert records.settle() == 0 and not Path(f"{base}.rc").exists()
    assert _columns(get_execution(row["id"])) == ("findings", 4, None)


@pytest.mark.parametrize("counted", [True, False], ids=["recovery-counted-it", "not-counted"])
def test_a_ledger_that_stays_unwritable_does_not_hide_the_result(env, counted, caplog):
    from cron import script_outcome_records as records

    job, base = _outlived(env, counted=counted)
    from cron.jobs import update_job

    update_job(job["id"], {"repeat": {"times": 9, "completed": 1 if counted else 0}})
    with _ledger_refuses_outcomes():
        assert [records.settle() for _ in range(4)] == [0, 0, 1, 0]
    got, row = _stored(job["id"])
    assert got["last_status"] == "error" and got["last_outcome"]["rc"] == 4
    assert got["repeat"]["completed"] == 1  # counted once
    assert _columns(row) == (None, None, None)
    assert len(_reports(job["id"])) == 1 and not list(base.parent.glob(f"{base.name}*"))
    assert "gave up writing the outcome of run" in caplog.text and "after 3 passes" in caplog.text


def test_a_settled_crash_on_a_findings_code_counts_as_a_failure(env):
    from cron import script_outcome_records as records

    job, base = _outlived(env, counted=False)
    Path(f"{base}.err").write_text("Traceback (most recent call last):\n  boom\n", encoding="utf-8")
    assert records.settle() == 1
    got = _stored(job["id"])[0]
    assert (got["last_outcome"]["kind"], got["failure_streak"]) == ("failed", 1)


def _recorded_by_older_code(job_id: str, success: bool, error: str | None, *, tied: bool) -> dict:
    """Code from before ``last_outcome`` records a run: every other field moves on, the row stays."""
    from cron.jobs import get_job, mark_job_run, update_job

    row = dict(get_job(job_id)["last_outcome"])
    if not tied:
        row.pop("at", None)  # written before rows carried it
    mark_job_run(job_id, success, error)
    update_job(job_id, {"last_outcome": row})
    return get_job(job_id)


@pytest.mark.parametrize("tied", [True, False], ids=["tied-row", "row-without-at"])
def test_a_row_left_by_an_earlier_run_does_not_describe_the_last_one(env, tied):
    import cron.scheduler as sched

    job = _job(env, "echo fine")
    sched.run_one_job(job)
    finding = "Script exited with code 3\nstdout:\nchecked 10\nprobe: FINDINGS: a"
    stale = _recorded_by_older_code(job["id"], False, finding, tied=tied)
    assert stale["last_outcome"]["kind"] == "ok" and stale["last_status"] == "error"
    # The same finding under another status line is the same error, if the last run is read as the exit 3 it was.
    _script(env, "echo checked 11; echo 'probe: FINDINGS: a'; exit 3")
    sched.run_one_job(stale)
    assert _stored(job["id"])[0]["error_repeat_streak"] == 2


def test_a_job_is_read_from_its_text_when_the_row_is_stale():
    ok = to_row(RunOutcome("ok", 0))
    error = "Script exited with code 3"
    for row in (ok, {**ok, "at": "2026-01-01T00:00:00+00:00"}):
        got = run_outcome.of_job({"last_run_at": "2026-01-02T00:00:00+00:00", "last_status": "error",
                                  "last_error": error, "last_outcome": row})
        assert (got.kind, got.exit_code) == ("failed", 3)
    row = to_row(RunOutcome("findings", 3))
    for kept in (row, {**row, "at": "t"}):  # its own run: the row still knows more than the text
        assert run_outcome.of_job({"last_run_at": "t", "last_status": "error", "last_error": error,
                                   "last_outcome": kept}).kind == "findings"


@pytest.mark.parametrize("tied", [True, False], ids=["tied-row", "row-without-at"])
def test_a_deploy_cut_is_settled_by_a_run_older_code_recorded(env, tied):
    from cron.jobs import mark_job_run
    from cron.skew_cuts import open_cut

    job_id = _job(env, "exit 0")["id"]
    cut = RunOutcome("cut_off", -15, "code_skew", True, detail=SKEW_REFIRE, cut_s=300)
    with run_outcome.scope(job_id):
        run_outcome.note(cut)
        mark_job_run(job_id, False, sentence(cut))
    assert open_cut(_stored(job_id)[0])["cut_s"] == 300
    assert open_cut({**_stored(job_id)[0], "last_outcome": to_row(cut)})  # a debt from before ``at`` is kept
    assert open_cut(_recorded_by_older_code(job_id, True, None, tied=tied)) is None


def test_a_run_stopped_by_this_process_going_away_is_not_a_lost_claim(env):
    """The dashboard's drain cancels without a reason, which the runner reads as a lost claim."""
    import cron.scheduler as sched
    from cron.jobs import claim_job_for_fire, get_job

    started = env / "started"
    job = _job(env, f"touch '{started}'\nsleep 60\n")
    assert claim_job_for_fire(job["id"])
    drain = threading.Event()
    run = threading.Thread(target=sched.run_one_job, args=(get_job(job["id"]),), kwargs={"cancel_event": drain})
    run.start()
    wait_until(started.exists, timeout=30)
    drain.set()
    run.join(60)
    got, row = _stored(job["id"])
    assert row["error"] == "Interrupted by shutdown before terminal completion."
    assert _columns(row) == ("cut_off", None, "shutdown")
    assert got["last_outcome"]["cut_by"] == "shutdown"


# --- the text, and what the runner says it was --------------------------------------------------


@pytest.mark.parametrize("body, kwargs, kind, code, text", [
    ("echo hi; echo noise >&2", {}, "ok", 0, "hi"),
    ("echo out; echo err >&2; exit 3", {}, "failed", 3, "Script exited with code 3\nstderr:\nerr\nstdout:\nout"),
    ("exit 3", {}, "failed", 3, "Script exited with code 3"),
    ("echo later; exit 76", {}, "deferred", 76, "Script exited with code 76\nstdout:\nlater"),
    ("echo 2 new; exit 4", {"findings_rc": [4]}, "findings", 4, "Script exited with code 4\nstdout:\n2 new"),
    ("kill -9 $$", {}, "failed", -9, "Script exited with code -9"),
])
def test_exit_text_and_kind(env, body, kwargs, kind, code, text):
    ok, got, outcome = _run(env, body, **kwargs)
    assert (ok, got) == (kind == "ok", text)
    assert (outcome.kind, outcome.exit_code, outcome.cut_by, outcome.refire) == (kind, code, None, False)


def test_timeout_text(env):
    ok, text, outcome = _run(env, "sleep 60", timeout_seconds=1)
    assert (ok, text) == (False, f"Script timed out after 1s: {env / 'scripts' / 'probe.sh'}")
    assert (outcome.kind, outcome.exit_code) == ("timed_out", None)


def test_not_started_texts(env, monkeypatch):
    import cron.scheduler as sched
    from cron import scheduler_script

    seen: list[RunOutcome] = []
    ok, text = scheduler_script._run_job_script("a\x00b", on_outcome=seen.append)
    assert (ok, text) == (False, "Blocked: script path contains a NUL byte: 'a\\x00b'")

    def no_fork(*_a, **_kw):
        raise OSError("no more processes")

    with monkeypatch.context() as m:
        m.setattr(scheduler_script.subprocess, "Popen", no_fork)
        ok, text, outcome = _run(env, "exit 0")
    assert (ok, text) == (False, "Script execution failed: no more processes")
    seen.append(outcome)
    sched.signal_shutdown("test")
    ok, text, outcome = _run(env, "exit 0")
    assert (ok, text) == (False, "Skipped: cron scheduler is shutting down (not starting probe.sh)")
    assert {(o.kind, o.exit_code) for o in [*seen, outcome]} == {("not_started", None)}


def test_cancel_text_tells_an_operator_from_a_lost_claim(env):
    from cron.cancellation import CancelRequest, request_cancel

    lost = threading.Event()
    lost.set()
    _ok, text, outcome = _run(env, "sleep 60", cancel_event=lost)
    assert text == "Script cancelled: cron fire ownership was lost"
    assert (outcome.kind, outcome.cut_by) == ("cut_off", "owner_lost")
    request_cancel("e1", reason="wrong job")
    _ok, text, outcome = _run(env, "sleep 60", cancel_event=CancelRequest("e1"))
    assert text == "Script cancelled: wrong job"
    assert (outcome.kind, outcome.cut_by) == ("cancelled", None)
    # Removing a job drops its claim too, and that event can be the one the runner sees.
    _ok, text, outcome = _run(env, "sleep 60", cancel_event=lost, job_id="j1", execution_id="e1")
    assert text == "Script cancelled: cron fire ownership was lost"
    assert (outcome.kind, outcome.cut_by) == ("cancelled", None)


@pytest.mark.parametrize("withheld, manual, fields, refire", [
    (False, False, {}, True),
    (True, False, {}, False),
    (False, False, {"restart_requeue_count": 1}, False),
    (False, False, {"repeat": {"times": 2, "completed": 1}}, False),
    (False, True, {"repeat": {"times": 2, "completed": 1}}, True),  # a manual run spends no repetition
], ids=["accepted", "withheld", "re-fire-spent", "final-repetition", "manual-before-final-repetition"])
def test_shutdown_cut_text(env, withheld, manual, fields, refire):
    import cron.scheduler as sched
    from cron.jobs import claim_job_for_fire, mark_job_run, request_restart_requeue

    job_id = _job(env, "exit 0", **fields)["id"]
    if manual:
        assert claim_job_for_fire(job_id, manual=True)
    started, release = env / "started", env / "release"

    def stop():
        wait_until(started.exists, timeout=30)
        sched.signal_shutdown("test")
        release.touch()

    if withheld:
        sched._refire_withheld_job_ids.add(sched._inflight_key(job_id))
    stopper = threading.Thread(target=stop)
    stopper.start()
    _ok, text, outcome = _run(
        env, f"echo half; touch '{started}'\nwhile [ ! -f '{release}' ]; do sleep 0.05; done\nkill -TERM $$",
        job_id=job_id)
    stopper.join(60)
    assert text == ("Script exited with code -15\nKilled by gateway shutdown mid-run; eligible for one re-fire "
                    "after restart.\nstdout:\nhalf")
    assert (outcome.kind, outcome.exit_code, outcome.cut_by) == ("cut_off", -15, "shutdown")
    assert outcome.refire is refire
    if not withheld:  # what is stored is what cron then does
        mark_job_run(job_id, False, text)
        assert request_restart_requeue(job_id, "test") is refire


@pytest.mark.parametrize("cut_by", ["shutdown", "code_skew"])
def test_a_kill_keeps_its_exit_text_when_the_refire_rule_cannot_be_read(env, monkeypatch, cut_by):
    import cron.scheduler as sched
    from cron import jobs

    def broken(*_a, **_kw):
        raise ValueError("invalid literal for int()")

    monkeypatch.setattr(jobs, "restart_refire_refusal", broken)
    job_id = _job(env, "exit 0")["id"]
    started, release = env / "started", env / "release"

    def stop():
        wait_until(started.exists, timeout=30)
        if cut_by == "shutdown":
            sched.signal_shutdown("test")
        else:
            sched._skew_interrupted_job_ids.add(sched._inflight_key(job_id))
        release.touch()

    stopper = threading.Thread(target=stop)
    stopper.start()
    _ok, text, outcome = _run(
        env, f"touch '{started}'\nwhile [ ! -f '{release}' ]; do sleep 0.05; done\nkill -TERM $$", job_id=job_id)
    stopper.join(60)
    assert text.startswith({
        "shutdown": "Script exited with code -15\nKilled by gateway shutdown mid-run;",
        "code_skew": "Script interrupted by the cron script runner's code-skew drain (exit -15). It will NOT"}[cut_by])
    assert (outcome.kind, outcome.exit_code, outcome.cut_by, outcome.refire) == ("cut_off", -15, cut_by, False)


@pytest.mark.parametrize("spent, fields, followup, refire", [
    (False, {}, SKEW_REFIRE, True),
    (False, {"restart_requeue_count": 1}, SKEW_REFIRE, True),  # a deploy's cut does not use that count
    (True, {}, "It will NOT be re-fired (deploys cut it for its whole time limit, or its job cannot be "
               "re-queued); next scheduled "
               "run: {next_run_at}.", False),
], ids=["accepted", "restart-refire-spent", "withheld"])
def test_code_skew_cut_text(env, spent, fields, followup, refire):
    import cron.scheduler as sched

    job = _job(env, "exit 0", **fields)
    job_id = job["id"]
    key = sched._inflight_key(job_id)
    sched._skew_interrupted_job_ids.add(key)
    if spent:
        sched._refire_withheld_job_ids.add(key)
        sched._refire_spent_withheld_job_ids.add(key)
    ok, text, outcome = _run(env, "echo out; echo err >&2; exit 0", job_id=job_id)
    assert (ok, text) == (False, "Script interrupted by the cron script runner's code-skew drain (exit 0). "
                                 f"{followup.format(**job)}\nstderr:\nerr")
    assert (outcome.kind, outcome.exit_code, outcome.cut_by, outcome.refire) == (
        "cut_off", 0, "code_skew", refire)


# --- rules and stored form ----------------------------------------------------------------------


@pytest.mark.parametrize("code, declared, stderr", [
    (4, 4, ""), (4, [4, 5], ""), (4, None, ""), (4, "4", ""), (4, [True], ""), (3, 4, ""), (-4, [-4], ""),
    (1, [1], ""), (2, [2], ""), (76, [76], ""), (4, 4, "Traceback (most recent call last):\n  boom"),
])
def test_findings_follows_the_rule_the_streak_uses(code, declared, stderr):
    from cron.jobs import is_declared_findings_exit

    outcome = from_exit(code, "", stderr, findings_rc=declared)
    assert (outcome.kind == "findings") is is_declared_findings_exit(
        {"no_agent": True, "findings_rc": declared}, sentence(outcome))


OUTCOMES = [
    RunOutcome("failed", 3, stdout="out\nmore", stderr="err"),
    RunOutcome("deferred", 76, stdout="Script exited with code 3"),
    RunOutcome("failed", 3, stdout="a\nstderr:\nb\nstdout:\nc", stderr="err"),
    RunOutcome("failed", 4, detail="(read from elsewhere)"),
    RunOutcome("cut_off", -15, "shutdown", True, stdout="half"),
    RunOutcome("cut_off", 0, "code_skew", True, stderr="err", detail=SKEW_REFIRE),
    RunOutcome("cut_off", cut_by="owner_lost", detail="Script cancelled: cron fire ownership was lost"),
    RunOutcome("cancelled", detail="Script cancelled: wrong job"),
    RunOutcome("timed_out", detail="Script timed out after 5s: /x/probe.sh"),
]


@pytest.mark.parametrize("outcome", OUTCOMES, ids=lambda o: f"{o.kind}-{o.exit_code}-{o.cut_by}")
def test_a_run_is_read_back_from_its_row_and_from_text_alone(outcome):
    text = sentence(outcome)
    row = json.loads(json.dumps(to_row(outcome)))
    assert set(row) == {"v", "kind", "rc", "cut_by", "refire"} | (
        {"cut_s"} if outcome.cut_by == "code_skew" else set())
    assert from_row(row, text) == outcome
    assert from_row(None, text) == outcome  # recorded before the row existed


def test_the_row_wins_over_the_text():
    text = "Script exited with code 4\nstdout:\n1 finding"
    row = to_row(from_exit(4, "1 finding", "", findings_rc=4))
    assert from_row(row, text).kind == "findings"
    assert from_row(None, text).kind == "failed"  # the text alone cannot know what the job declared
    assert from_row(None, f"findings: {text}").kind == "findings"  # the ledger says it


@pytest.mark.parametrize("row", [None, {}, {"v": 2, "kind": "ok"}, {"v": 1, "kind": "new"}, "ok",
                                 {"v": 1, "kind": "ok", "cut_by": "shutdown"}])
def test_an_unreadable_row_falls_back_and_other_text_is_no_script_outcome(row):
    assert from_row(row, None) is None
    assert from_row(row, "RuntimeError: provider said: Script exited with code 76") is None
    assert from_row(row, "Script exited with code 76").kind == "deferred"
