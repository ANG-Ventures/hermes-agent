"""How much one script run costs under the global ``_jobs_lock`` (t_43654652).

While the script runner drains for a deploy the gateway runs the script lane itself. Live 2026-12-30 11:13-11:15: 23 to 32
of its threads waited on ``_jobs_lock`` for two minutes. No single holder: every run took three sections, each opened
``runtime_state.db`` three to five times (journal check, config read, schema pass), and in a busy process each of those
steps waits for the GIL again. So the bound is on opens and sections per run, which N cut runs multiply.
"""

import threading

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("HERMES_CRON_RUNTIME_STATE", "HERMES_CRON_MIRROR_INTERVAL_S"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "cron").mkdir()
    (tmp_path / "config.yaml").write_text("records:\n  cron_occurrences: shadow\n", encoding="utf-8")
    return tmp_path


def _count_opens(monkeypatch):
    """(sections, opens made while this thread held ``_jobs_lock``) from here on."""
    from cron import jobs as cj
    from cron import lanes
    from hermes_cli import sqlite_util

    seen = {"sections": 0, "opens": 0}
    real_open, real_wait = sqlite_util.open_db, lanes.record_lock_wait

    def open_db(*args, **kwargs):
        seen["opens"] += bool(getattr(cj._jobs_lock_state, "depth", 0))
        return real_open(*args, **kwargs)

    def record(label, seconds):
        seen["sections"] += 1
        return real_wait(label, seconds)

    monkeypatch.setattr(sqlite_util, "open_db", open_db)
    monkeypatch.setattr(lanes, "record_lock_wait", record)
    return seen


def test_a_script_run_takes_two_sections_with_one_open_each(store, monkeypatch):
    """The runs a drain cuts are requeued and all start at once after it: the bound is per run."""
    from cron import jobs as cj

    cut = [cj.create_job(prompt="x", schedule="every 5m", name=f"cut{i}")["id"] for i in range(8)]
    for job_id in cut:
        assert cj.request_restart_requeue(job_id, "script killed by gateway shutdown drain")
    seen = _count_opens(monkeypatch)
    for job_id in cut:
        claimed = cj.claim_job_for_fire(job_id, return_job=True)
        assert cj.claim_dispatch(job_id) is True
        assert cj.mark_job_run(job_id, True, None, expected_fire_owner=claimed["fire_claim"]["by"])
    assert seen["sections"] <= 2 * len(cut)
    assert seen["opens"] <= seen["sections"]


def test_dispatch_of_a_recurring_job_does_not_wait_for_the_lock(store):
    from cron import jobs as cj

    job_id = cj.create_job(prompt="x", schedule="every 5m", name="r")["id"]
    held, release, done = threading.Event(), threading.Event(), threading.Event()

    def hold():
        with cj._jobs_lock():
            held.set()
            release.wait(30)

    def dispatch():
        if cj.claim_dispatch(job_id):
            done.set()

    threads = [threading.Thread(target=t, daemon=True) for t in (hold, dispatch)]
    threads[0].start()
    assert held.wait(10)
    threads[1].start()
    try:
        assert done.wait(10)
    finally:
        release.set()
        for t in threads:
            t.join(30)


def test_a_section_never_reads_a_database_that_was_replaced(store):
    """The kept connection is dropped when the file at the path is another one, and at section exit."""
    from cron import jobs as cj
    from cron import runtime_state as rs

    job_id = cj.create_job(prompt="x", schedule="every 5m", name="r")["id"]
    cron_dir = store / "cron"
    with cj._jobs_lock():
        with rs.connect(cron_dir) as first:
            assert rs.read_row(first, job_id) is not None
        with rs.connect(cron_dir) as again:
            assert again is first
            with rs.connect(cron_dir) as nested:
                assert nested is not first
        rs.drop_database(cron_dir)
        with rs.connect(cron_dir) as fresh:
            assert rs.read_row(fresh, job_id) is None
    with rs.connect(cron_dir) as after:
        assert after is not fresh


def test_a_user_that_raised_leaves_no_transaction_to_the_next(store):
    from cron import jobs as cj
    from cron import runtime_state as rs

    cron_dir = store / "cron"
    with cj._jobs_lock():
        with pytest.raises(RuntimeError), rs.connect(cron_dir) as conn:
            conn.execute("BEGIN IMMEDIATE")
            raise RuntimeError
        with rs.transaction(cron_dir) as clean:
            assert clean is not conn
