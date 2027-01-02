"""A changed cron expr re-anchors next_run_at on the first scan that loads it (t_fa36ee76).

Before: the stored next_run_at of the OLD expr was kept until that slot came due (the stale guard
only looks at due instants). Job 4a4c5802580b went from "10 7 */3 * *" to "40 */2 * * *" at
2026-12-03 19:15 and kept 12-04 07:10: 13 h and six missed runs. Real store, temp HERMES_HOME.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

LA = ZoneInfo("America/Los_Angeles")
# The incident: the registry change landed at 19:15 on 12-03.
_RELOAD_AT = datetime(2026, 12, 3, 19, 16, tzinfo=LA)


@pytest.fixture
def home(tmp_path, monkeypatch):
    import hermes_time

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_TIMEZONE", "America/Los_Angeles")
    hermes_time.reset_cache()
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: _RELOAD_AT)
    yield tmp_path
    hermes_time.reset_cache()


def _set_expr(job_id: str, expr: str) -> None:
    """Registry reload: the definition's expr changes, runtime fields are untouched."""
    from cron.jobs import load_jobs, save_jobs

    jobs = load_jobs()
    for j in jobs:
        if j["id"] == job_id:
            j["schedule"] = {"kind": "cron", "expr": expr}
    save_jobs(jobs)


def _stamp(job_id: str) -> str:
    """The expr the job's slot was computed from: its occurrence row says it, not a field."""
    from cron import jobs, occurrence_store, runtime_state

    with runtime_state.connect(jobs._current_cron_store().cron_dir) as conn:
        row, = occurrence_store.open_for(conn, job_id)
    return row.schedule_key


def _job_on_three_day_expr() -> str:
    from cron.jobs import create_job, get_due_jobs, get_job

    job = create_job(prompt="x", schedule="10 7 */3 * *", name="keepalive")
    assert get_due_jobs() == []  # first scan stamps the expr the slot was computed for
    stored = get_job(job["id"])
    assert _stamp(stored["id"]) == "10 7 */3 * *"
    assert datetime.fromisoformat(stored["next_run_at"]) == datetime(2026, 12, 4, 7, 10, tzinfo=LA)
    return job["id"]


def test_three_day_to_two_hour_reanchors_at_reload_without_firing(home):
    from cron.jobs import get_due_jobs, get_job

    jid = _job_on_three_day_expr()
    _set_expr(jid, "40 */2 * * *")

    due = get_due_jobs()

    assert due == []  # nothing fires at reload
    stored = get_job(jid)
    assert datetime.fromisoformat(stored["next_run_at"]) == datetime(2026, 12, 3, 20, 40, tzinfo=LA)
    assert _stamp(stored["id"]) == "40 */2 * * *"


def test_new_slot_fires_after_reanchor(home, monkeypatch):
    from cron.jobs import get_due_jobs

    jid = _job_on_three_day_expr()
    _set_expr(jid, "40 */2 * * *")
    assert get_due_jobs() == []
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 20, 40, 5, tzinfo=LA))

    assert [j["id"] for j in get_due_jobs()] == [jid]


def test_old_slot_on_new_lattice_is_still_reanchored(home):
    """Monthly -> daily: the monthly slot IS a daily occurrence, so a lattice check alone keeps
    it (up to a month); the stored expr catches it."""
    from cron.jobs import create_job, get_due_jobs, get_job

    job = create_job(prompt="x", schedule="0 9 1 * *", name="monthly")
    get_due_jobs()
    _set_expr(job["id"], "0 9 * * *")

    assert get_due_jobs() == []
    assert datetime.fromisoformat(get_job(job["id"])["next_run_at"]) == datetime(
        2026, 12, 4, 9, 0, tzinfo=LA)


def test_unchanged_expr_keeps_slot(home):
    from cron.jobs import get_due_jobs, get_job

    jid = _job_on_three_day_expr()
    before = get_job(jid)["next_run_at"]
    get_due_jobs()
    assert get_job(jid)["next_run_at"] == before


def test_unstamped_record_with_old_lattice_slot_reanchors(home):
    """A record from before the stamp existed, changed before the deploy: its future old-expr
    slot is off the new lattice, so the first scan re-anchors it without firing."""
    from cron.jobs import create_job, get_due_jobs, get_job, load_jobs, save_jobs

    job = create_job(prompt="x", schedule="10 7 */3 * *", name="legacy")
    jobs = load_jobs()
    for j in jobs:
        if j["id"] == job["id"]:
            j.pop("next_run_expr", None)
            j["schedule"] = {"kind": "cron", "expr": "40 */2 * * *"}
    save_jobs(jobs)

    assert get_due_jobs() == []
    stored = get_job(job["id"])
    assert datetime.fromisoformat(stored["next_run_at"]) == datetime(2026, 12, 3, 20, 40, tzinfo=LA)
    assert _stamp(stored["id"]) == "40 */2 * * *"


def test_unstamped_record_on_lattice_adopts_stamp(home):
    from cron.jobs import create_job, get_due_jobs, get_job

    job = create_job(prompt="x", schedule="40 */2 * * *", name="fresh")
    before = get_job(job["id"])["next_run_at"]
    assert get_due_jobs() == []
    stored = get_job(job["id"])
    assert stored["next_run_at"] == before
    assert _stamp(stored["id"]) == "40 */2 * * *"


def test_update_job_schedule_edit_keeps_its_first_new_slot(home, monkeypatch):
    """`update_job` computes next_run_at from the NEW expr, so it stamps that expr too: an edit
    whose first new slot comes due before the next scan must fire it, not re-anchor past it
    (Prism b423c60e6753)."""
    from cron.jobs import get_due_jobs, get_job, update_job

    jid = _job_on_three_day_expr()
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 20, 39, 50, tzinfo=LA))
    update_job(jid, {"schedule": "40 */2 * * *"})
    stored = get_job(jid)
    assert datetime.fromisoformat(stored["next_run_at"]) == datetime(2026, 12, 3, 20, 40, tzinfo=LA)
    assert _stamp(stored["id"]) == "40 */2 * * *"
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 20, 40, 5, tzinfo=LA))

    assert [j["id"] for j in get_due_jobs()] == [jid]


def test_resume_after_paused_expr_change_stamps_the_recomputed_slot(home):
    from cron.jobs import get_job, pause_job, resume_job

    jid = _job_on_three_day_expr()
    pause_job(jid, "test")
    _set_expr(jid, "40 */2 * * *")
    resume_job(jid)

    stored = get_job(jid)
    assert datetime.fromisoformat(stored["next_run_at"]) == datetime(2026, 12, 3, 20, 40, tzinfo=LA)
    assert _stamp(stored["id"]) == "40 */2 * * *"


def test_resume_stamps_even_when_new_expr_gives_the_same_slot(home, monkeypatch):
    """Prism f2c55d45349b: Friday-only -> weekdays, paused over Friday 09:00. The recomputed slot
    equals the stored one, so a timestamp-inequality test left the old stamp and the first scan
    at 09:00:05 re-anchored past the run to Monday."""
    from cron.jobs import create_job, get_due_jobs, get_job, pause_job, resume_job

    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 12, 0, tzinfo=LA))
    job = create_job(prompt="x", schedule="0 9 * * 5", name="weekly")
    assert get_due_jobs() == []
    assert datetime.fromisoformat(get_job(job["id"])["next_run_at"]) == datetime(
        2026, 12, 4, 9, 0, tzinfo=LA)
    pause_job(job["id"], "test")
    _set_expr(job["id"], "0 9 * * 1-5")
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 4, 8, 59, 50, tzinfo=LA))
    resume_job(job["id"])
    assert _stamp(job["id"]) == "0 9 * * 1-5"
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 4, 9, 0, 5, tzinfo=LA))

    assert [j["id"] for j in get_due_jobs()] == [job["id"]]


def test_resume_kept_elapsed_slot_keeps_old_stamp(home, monkeypatch):
    """An elapsed slot kept by resume belongs to whatever expr computed it: the stamp is left
    alone, so an expr edited while paused still re-anchors it without firing."""
    from cron.jobs import get_due_jobs, get_job, pause_job, resume_job

    jid = _job_on_three_day_expr()
    pause_job(jid, "test")
    _set_expr(jid, "40 */2 * * *")
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 4, 7, 15, tzinfo=LA))
    resume_job(jid)
    assert _stamp(jid) == "10 7 */3 * *"

    assert get_due_jobs() == []
    assert datetime.fromisoformat(get_job(jid)["next_run_at"]) == datetime(
        2026, 12, 4, 8, 40, tzinfo=LA)


@pytest.mark.parametrize("parked", ["quota_hold", "unreachable_retry"])
def test_parked_instant_under_current_expr_is_not_reanchored(home, parked):
    """A quota-hold / unreachable-retry instant parked under the CURRENT expr (e.g. after a
    manual run, which skips the guard) is not a schedule slot: the stale stamp must not re-anchor
    past it. The parked instant is kept and the stamp adopts the current expr."""
    from cron.jobs import get_due_jobs, get_job, load_jobs, save_jobs

    jid = _job_on_three_day_expr()
    parked_at = datetime(2026, 12, 3, 21, 7, tzinfo=LA).isoformat()
    jobs = load_jobs()
    for j in jobs:
        if j["id"] == jid:
            j["schedule"] = {"kind": "cron", "expr": "40 */2 * * *"}
            j["next_run_at"] = parked_at
            if parked == "quota_hold":
                j["quota_hold_until"] = parked_at
                j["quota_hold_cron_expr"] = "40 */2 * * *"
            else:
                j["unreachable_retry"] = {"at": parked_at, "expr": "40 */2 * * *"}
    save_jobs(jobs)

    assert get_due_jobs() == []
    stored = get_job(jid)
    assert stored["next_run_at"] == parked_at
    assert _stamp(stored["id"]) == "40 */2 * * *"


def test_quota_hold_planned_after_unscanned_edit_is_kept(home, monkeypatch):
    """Prism 07d1cea44d0f: mark_job_run computes the successor from the edited expr; a quota hold
    that coalesces onto a legal occurrence (no quota_hold_cron_expr) must not be re-anchored
    back into the closed window by a stale stamp."""
    from cron.jobs import create_job, get_due_jobs, get_job, mark_job_run

    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 6, 0, tzinfo=LA))
    job = create_job(prompt="x", schedule="0 7 * * *", name="daily")
    assert get_due_jobs() == []
    assert _stamp(job["id"]) == "0 7 * * *"
    _set_expr(job["id"], "0 9 * * *")
    at_0855 = lambda: datetime(2026, 12, 3, 8, 55, tzinfo=LA)  # noqa: E731
    monkeypatch.setattr("cron.jobs._hermes_now", at_0855)
    monkeypatch.setattr("cron.quota_hold._hermes_now", at_0855)  # the hold window's clock
    assert mark_job_run(job["id"], False, "quota 429", quota_hold_seconds=7200)
    held = get_job(job["id"])["next_run_at"]
    assert datetime.fromisoformat(held) == datetime(2026, 12, 4, 9, 0, tzinfo=LA)

    assert get_due_jobs() == []
    stored = get_job(job["id"])
    assert stored["next_run_at"] == held
    assert _stamp(stored["id"]) == "0 9 * * *"


def test_resume_late_kept_elapsed_slot_on_new_lattice_fires(home, monkeypatch):
    """Operator send-back (a): Friday-only -> weekdays edited while paused, resumed at Friday
    09:00:30. resume keeps the elapsed Friday 09:00 slot with the OLD stamp; that slot is also a
    slot of the new expr, so it is owed and fires once instead of moving to Monday."""
    from cron.jobs import create_job, get_due_jobs, get_job, pause_job, resume_job

    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 12, 0, tzinfo=LA))
    job = create_job(prompt="x", schedule="0 9 * * 5", name="weekly")
    assert get_due_jobs() == []
    pause_job(job["id"], "test")
    _set_expr(job["id"], "0 9 * * 1-5")
    late = lambda: datetime(2026, 12, 4, 9, 0, 30, tzinfo=LA)  # noqa: E731
    monkeypatch.setattr("cron.jobs._hermes_now", late)
    resume_job(job["id"])
    assert _stamp(job["id"]) == "0 9 * * 5"

    assert [j["id"] for j in get_due_jobs()] == [job["id"]]
    assert _stamp(job["id"]) == "0 9 * * 1-5"


def test_expr_change_across_restart_fires_owed_slot_once(home, monkeypatch):
    """Operator send-back (b): '0 9 * * 1-5' -> '0 9,13 * * 1-5' while the gateway is down over
    09:00. The stored 09:00 slot is a slot of both exprs: the boot scan fires it, once."""
    from cron.jobs import create_job, get_due_jobs, get_job

    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 3, 12, 0, tzinfo=LA))
    job = create_job(prompt="x", schedule="0 9 * * 1-5", name="weekday")
    assert get_due_jobs() == []
    assert _stamp(job["id"]) == "0 9 * * 1-5"
    _set_expr(job["id"], "0 9,13 * * 1-5")
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 4, 9, 5, tzinfo=LA))

    assert [j["id"] for j in get_due_jobs()] == [job["id"]]
    assert _stamp(job["id"]) == "0 9,13 * * 1-5"


def test_due_old_slot_off_new_lattice_still_reanchors_without_firing(home, monkeypatch):
    """The card's case with the old slot already due at the scan: 07:10 is not a slot of
    '40 */2 * * *', so it is re-anchored to 08:40 without firing."""
    from cron.jobs import get_due_jobs, get_job

    jid = _job_on_three_day_expr()
    _set_expr(jid, "40 */2 * * *")
    monkeypatch.setattr(
        "cron.jobs._hermes_now", lambda: datetime(2026, 12, 4, 7, 15, tzinfo=LA))

    assert get_due_jobs() == []
    assert datetime.fromisoformat(get_job(jid)["next_run_at"]) == datetime(
        2026, 12, 4, 8, 40, tzinfo=LA)


def test_expr_check_runs_after_watermark_resume(tmp_path, monkeypatch):
    """A rewound store (older snapshot) whose stale slot is off the new lattice: the watermark
    resume restores the missed new-expr slot after the newest completed one; the changed-expr
    check must not run first and re-anchor from now past that make-up run."""
    import hermes_time
    from cron import executions, jobs

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_TIMEZONE", "America/Los_Angeles")
    hermes_time.reset_cache()
    with jobs.use_cron_store(tmp_path / "cron"):
        job = jobs.create_job(prompt="x", schedule="30 * * * *", name="hourly")
        now = jobs._hermes_now()
        ran = (now - timedelta(hours=3)).replace(minute=30, second=0, microsecond=0)
        row = executions.create_execution(
            job["id"], source="builtin", scheduled_instant=ran.isoformat())
        executions.mark_execution_running(row["id"])
        executions.finish_execution(row["id"], success=True)
        stale = (ran - timedelta(hours=2)).replace(minute=0)  # off the :30 lattice
        stored = jobs.load_jobs()
        for j in stored:
            if j["id"] == job["id"]:
                j["next_run_at"] = stale.isoformat()
                j["next_run_expr"] = "0 */2 * * *"
        jobs.save_jobs(stored)

        assert [j["id"] for j in jobs.get_due_jobs()] == [job["id"]]
    hermes_time.reset_cache()


def test_stamp_is_a_runtime_field():
    from cron import runtime_state

    assert "next_run_expr" in runtime_state.RUNTIME_FIELDS
