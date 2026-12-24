"""Fork canary: a silent cron run is cut even while the scheduler thread itself is stuck (A43).

Surface: ``cron/scheduler.py::_run_agent_with_watchdog`` (the ``cron-inactivity-*`` daemon thread running
``_inactivity_watchdog_loop``).

``_run_agent_with_watchdog`` checks idleness twice: on the daemon thread and inline in its own poll loop. With the
daemon gone every cron test stayed green, because the inline check covers the easy case. The daemon exists for the
other one (#94285: 4118 s idle on a 600 s limit): the poll loop is blocked, here in the run-claim heartbeat, for
the whole time the agent is over the limit, so the inline check never sees it. The easy case (both checks gone)
is already red in ``tests/cron/test_scheduler.py::TestRunJobSessionPersistence``.
"""

from __future__ import annotations

import threading

import pytest

import cron.scheduler as scheduler
from tests.cron import test_scheduler as _cron_tests

LIMIT_S = 600


class _FastEvent(threading.Event):
    """The scheduler's 5 s poll interval, in milliseconds."""

    def wait(self, timeout=None):
        return super().wait(None if timeout is None else min(timeout, 0.01))


class _FastThreading:
    Event = _FastEvent

    def __getattr__(self, name):
        return getattr(threading, name)


@pytest.fixture
def fast_polls(monkeypatch):
    real_wait = scheduler.concurrent.futures.wait
    monkeypatch.setattr(scheduler, "threading", _FastThreading())
    monkeypatch.setattr(scheduler.concurrent.futures, "wait",
                        lambda fs, timeout=None, **kw: real_wait(fs, timeout=0.01, **kw))
    monkeypatch.setattr(scheduler, "_RUN_CLAIM_HEARTBEAT_SECONDS", 0.0)
    monkeypatch.setenv("HERMES_CRON_TIMEOUT", str(LIMIT_S))


def test_silent_run_is_cut_while_the_scheduler_thread_is_blocked(fast_polls, tmp_path, monkeypatch):
    """RED-PROVABLE: in ``_run_agent_with_watchdog`` replace ``_watch_thread.start()`` with ``pass``: the job is
    reported as a success and the silent agent is never interrupted. The waits below end at once while the daemon
    runs; their timeouts only bound the red case."""
    blocked = threading.Event()  # the scheduler is stuck; before that the agent does not read as silent
    over_limit_seen = threading.Event()  # the daemon read the idle clock while the scheduler was blocked
    unblocked = threading.Event()
    interrupted = threading.Event()
    poll_threads = set()  # where the scheduler polls: the owner bridge runs the job on a worker thread

    def heartbeat(*_a, **_kw):  # the jobs-store lock is contended: blocks the poll loop once
        poll_threads.add(threading.get_ident())
        if not unblocked.is_set():
            blocked.set()
            over_limit_seen.wait(2.0)
            unblocked.set()

    def activity():
        silent = blocked.is_set() and not unblocked.is_set()
        if silent and threading.get_ident() not in poll_threads:
            over_limit_seen.set()
        return {"seconds_since_activity": LIMIT_S + 1.0 if silent else 0.0, "last_activity_desc": "api_call"}

    def conversation(*_a, **_kw):
        unblocked.wait(5.0)
        interrupted.wait(2.0)
        return {"final_response": "late", "messages": []}

    monkeypatch.setattr(scheduler, "heartbeat_run_claim", heartbeat)
    job = {"id": "silent-job", "name": "Silent", "prompt": "hello", "model": "test-model",
           "schedule": {"kind": "once"}, "run_claim": {"by": "canary"}}
    with _cron_tests.TestRunJobSessionPersistence()._run_job_patches(tmp_path) as (db, agent_cls):
        agent = agent_cls.return_value
        agent.get_activity_summary.side_effect = activity
        agent.run_conversation.side_effect = conversation
        agent.interrupt.side_effect = lambda *a, **k: interrupted.set()
        success, _output, _final, error = _cron_tests._run_owned_job(job, tmp_path, db)

    assert blocked.is_set(), "the scheduler was never blocked; the canary proves nothing"
    assert success is False, "a run that was silent past the limit was reported as a success"
    assert "TimeoutError" in error and f"limit {LIMIT_S}s" in error, error
    assert interrupted.is_set(), "the silent agent kept running"
