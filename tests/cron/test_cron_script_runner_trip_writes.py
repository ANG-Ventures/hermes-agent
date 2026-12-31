"""The writes a watchdog trip of the cron script runner makes: a stalled one costs no recovery step, and a late one
is neither lost nor left out of the count (card t_76bd7ac8)."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from tests.cron.test_cron_script_runner import (  # noqa: F401 -- pytest fixtures among them
    _calls,
    _clear_scheduler_shutdown,
    _group_gone,
    _job,
    _now_iso,
    _pending,
    _stub_senders,
    _wait_for,
    procs,
    root,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="flock / process groups")


@pytest.mark.parametrize("stalled", ["history", "every write", "log", "log, procs lock held", "log, requeue lock taken",
                                     "every write, log"])
def test_g_watchdog_recovers_past_a_stalled_state_write(root, monkeypatch, procs, stalled):  # health: allow F811 -- pytest fixtures
    """Prism fd3f4dc0caf3, 60da984600b9, a7665f031441: a disk that stalls a trip's own writes, or the log's, must not cost the
    tree kill, nor a stalled history or log line the re-queue."""
    import cron.scheduler as sched
    import utils
    from cron import lanes, script_runner, script_runner_rearm as rr

    monkeypatch.setattr(lanes, "RUNNER_WATCHDOG_KILL_GRACE_S", 1)  # deadline = 3 s
    j = _job(root, "K", "k.sh")
    # It ignores SIGTERM, so it is gone only if the SIGKILL came in time too.
    child = subprocess.Popen(["bash", "-c", "trap '' TERM; echo up; while :; do sleep 1; done"], start_new_session=True,
                             stdout=subprocess.PIPE)
    procs.append(child)
    assert child.stdout.readline() == b"up\n"
    pgid = os.getpgid(child.pid)
    # The live-system guard lists every process of the host at a test's first signal (1 s on a busy one): not in the trip.
    os.killpg(pgid, signal.SIGCONT)
    monkeypatch.setitem(sched._active_script_procs, id(child), child)
    key = (str(root), j["id"])
    with sched._running_lock:
        sched._running_job_ids.add(key)
    release, done = threading.Event(), threading.Event()
    if "log" in stalled:
        handler = logging.Handler()
        handler.emit = lambda _record: release.wait(10)
        for log in (script_runner.logger, sched.logger, rr.logger):
            monkeypatch.setattr(log, "handlers", [handler])
            monkeypatch.setattr(log, "level", logging.INFO)
            log.manager._clear_cache()
    if not stalled.startswith("log"):
        monkeypatch.setattr(rr, "record_trip", lambda _entry: release.wait(10))
    if "every write" in stalled:
        monkeypatch.setattr(utils, "atomic_write_text", lambda *_a, **_k: release.wait(10))
    at_exit = []

    def fake_exit(code):
        if not done.is_set():
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(0.2)  # reaped, so a killed group is gone
            at_exit.append((code, _group_gone(pgid), _pending(root)))
            done.set()

    r = script_runner.ScriptRunner(profile_homes=lambda: [("default", root)], exit_fn=fake_exit)
    r.enumerate_homes()
    fire = threading.Thread(target=r._watchdog_fire, args=(root, _now_iso()), daemon=True)
    if "held" in stalled:
        sched._script_procs_lock.acquire()
    if "taken" in stalled:  # by another process, for longer than the trip waits
        import fcntl

        other = open(root / "cron" / (rr.REQUEUE_NAME + ".lock"), "a+", encoding="utf-8")
        fcntl.flock(other, fcntl.LOCK_EX)
    try:
        fire.start()
        assert done.wait(8)
    finally:
        if "held" in stalled:
            sched._script_procs_lock.release()
        if "taken" in stalled:
            other.close()
        release.set()
        fire.join(10)
        r.cancel_deadline()
        with sched._running_lock:
            sched._running_job_ids.discard(key)
    code, killed, rows = at_exit[0]
    assert (code, killed) == (70, True)
    assert [row[1] for row in rows] == ([] if "every write" in stalled else [j["id"]])


def test_a_corrupt_pending_file_costs_no_killed_job_its_row(root):  # health: allow F811 -- pytest fixtures
    """Merging into the pending file at the trip raised on a corrupt one, and the row was lost. The start that sets the
    file aside also replays the row (Prism c311b77d744f)."""
    from cron import script_runner_rearm as rr

    j = _job(root, "K", "k.sh")
    path = root / "cron" / rr.REQUEUE_NAME
    path.write_text("{not json", encoding="utf-8")
    rr.record_pending_requeues([(str(root), j["id"])])
    assert rr.apply_pending_requeues() == 1
    assert path.with_name(path.name + ".bad").read_text(encoding="utf-8") == "{not json"
    assert _pending(root) == []


def test_a_job_released_by_the_kill_is_requeued_when_the_write_starts_late(root, monkeypatch, procs):  # health: allow F811 -- pytest fixtures
    """Prism a7665f031441: the write's thread also read the running set, so one that started after the kill missed the
    job the kill had just released."""
    import cron.scheduler as sched
    from cron import lanes, script_runner

    monkeypatch.setattr(lanes, "RUNNER_WATCHDOG_KILL_GRACE_S", 6)
    j = _job(root, "K", "k.sh")
    key, started = (str(root), j["id"]), time.time() - 60
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    procs.append(child)
    monkeypatch.setitem(sched._active_script_procs, id(child), child)
    monkeypatch.setitem(sched._running_since, key, started)
    with sched._running_lock:
        sched._running_job_ids.add(key)
    released, real_beside = threading.Event(), script_runner.ScriptRunner._beside

    def worker():
        child.wait()
        with sched._running_lock:
            sched._running_job_ids.discard(key)
            sched._running_since.pop(key, None)
        released.set()

    def late(write, *args):
        return real_beside(lambda: (released.wait(10), write(*args)))

    monkeypatch.setattr(script_runner.ScriptRunner, "_beside", staticmethod(late))
    threading.Thread(target=worker, daemon=True).start()
    r = script_runner.ScriptRunner(profile_homes=lambda: [("default", root)], exit_fn=lambda _c: None)
    r.enumerate_homes()
    r._watchdog_fire(root, _now_iso())
    r.cancel_deadline()
    assert released.is_set()
    assert _pending(root) == [[str(root), j["id"], started]]


def test_pending_requeue_keeps_the_newest_trip_stamp(root):  # health: allow F811 -- pytest fixtures
    """Prism d37c5059edb2: an older snapshot recorded after a newer one must not lower the
    stamp, or a clean run between the two trips would be read as the killed run's completion."""
    from cron import script_runner_rearm as rr
    from cron.jobs import mark_job_run
    from cron.scheduler_provider import _profile_cron_scope

    j = _job(root, "J", "j.sh")
    newer = time.time() + 30  # the newer trip lands after the clean run below
    rr.record_pending_requeues([(str(root), j["id"])], trip_epoch=newer)
    rr.record_pending_requeues([(str(root), j["id"])], trip_epoch=newer - 3600)
    path = root / "cron" / rr.REQUEUE_NAME
    rr._fold_spill(path)
    assert [row[2] for row in json.loads(path.read_text())] == [newer]
    with _profile_cron_scope(root):
        mark_job_run(j["id"], True)  # before the newer trip: not the killed run's completion
    assert rr.apply_pending_requeues() == 1


def test_a_slow_second_trip_is_counted_and_kept_in_a_long_history(root, tmp_path, monkeypatch):  # health: allow F811 -- pytest fixtures
    """Prism 07294afdaf5e: the notice trimmed and counted the history while the trip's own append was
    still on its way: no page, and the trim could drop the line."""
    from cron import script_runner, script_runner_rearm as rr

    calls = tmp_path / "calls.jsonl"
    _stub_senders(root, calls)
    for i in range(201):
        rr.record_trip({"epoch": time.time() - 60 if i == 200 else 0, "i": i})
    trimmed, real_record, real_trim = threading.Event(), rr.record_trip, rr.trim_trips
    # The append lands only after a trim, or after longer than the watchdog waits for it.
    monkeypatch.setattr(rr, "record_trip", lambda entry: (trimmed.wait(1), real_record(entry)))
    monkeypatch.setattr(rr, "trim_trips", lambda *a, **k: (real_trim(*a, **k), trimmed.set()))
    r = script_runner.ScriptRunner(profile_homes=lambda: [("default", root)], exit_fn=lambda _c: None)
    r.enumerate_homes()
    r._watchdog_fire(root, _now_iso())
    r.cancel_deadline()
    pages = _wait_for(lambda: _calls(calls), 10, what="#alerts page")
    assert "2 trips in 24 h" in pages[0][pages[0].index("--text") + 1], pages
    assert len(rr.recent_trips()) == 2
    assert len(rr.trips_path().read_text(encoding="utf-8").splitlines()) == 202


def test_the_runner_trims_the_trip_history_at_its_start(root, monkeypatch):  # health: allow F811 -- pytest fixtures
    from cron import script_runner, script_runner_rearm as rr

    for i in range(203):
        rr.record_trip({"epoch": 0, "i": i})
    monkeypatch.setattr(script_runner, "_bootstrap_env", lambda: None)
    for key in script_runner._REFUSED_ENV:
        monkeypatch.delenv(key, raising=False)

    class Started(Exception):
        pass

    def start_kwargs(_self, _stop):
        raise Started

    monkeypatch.setattr(script_runner.ScriptRunner, "start_kwargs", start_kwargs)
    with pytest.raises(Started):
        script_runner._run({})
    kept = [json.loads(line)["i"] for line in rr.trips_path().read_text(encoding="utf-8").splitlines()]
    assert kept == list(range(3, 203))
