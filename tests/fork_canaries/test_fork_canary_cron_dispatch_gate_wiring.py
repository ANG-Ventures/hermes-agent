"""Fork canary: the gateway hands its dispatch gate to the cron ticker (canary round 2, item A2).

``gateway/run.py::_start_gateway_start_cron_and_housekeeping`` sets
``cron_start_kwargs["can_dispatch"] = _CronDispatchGate(runner)``. The gate and the ticker each have tests, and
every one of them passes a gate in by hand, so they stay green when the gateway stops passing it: scheduled jobs
then start while the shared checkout is held or the gateway drains.

Real gateway runner, real hold (config.yaml plus the operator command), real ticker thread and a real due script
job in a temp home.

RED: replace the ``cron_start_kwargs["can_dispatch"] = ...`` line with ``pass``: the job runs.
"""

import asyncio
import threading
import time
from datetime import timedelta

import pytest

from gateway import run as gateway_run
from tests.fork_canaries.test_fork_canary_checkout_admission_hold import held_gateway  # noqa: F401  (fixture)


@pytest.fixture
def due_job(held_gateway, monkeypatch, tmp_path):  # noqa: F811
    """A stored script job that is due now, and the file it writes when it runs."""
    from cron import jobs, scheduler
    from hermes_time import now

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_start_gateway_housekeeping", lambda *_a, **_k: None)
    # A real tick also prunes stale worktrees of the checkout it runs from: never the one running the tests.
    monkeypatch.setattr(scheduler, "_maybe_run_worktree_maintenance", lambda: None)
    ran = tmp_path / "job-ran"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "canary.py").write_text(
        f"open({str(ran)!r}, 'w', encoding='utf-8').close()\n", encoding="utf-8")
    job = jobs.create_job(prompt="", schedule="every 5m", script="canary.py", no_agent=True, deliver="local")
    jobs.update_job(job["id"], {"next_run_at": (now() - timedelta(seconds=5)).isoformat()})
    (due,) = jobs.get_due_jobs()
    assert due["id"] == job["id"], "the job is not due; the canary proves nothing"
    return due, ran


def _one_ticker_cycle(runner, until):
    """Start cron the way the gateway does, wait for ``until()``, stop it."""
    async def start():
        return gateway_run._start_gateway_start_cron_and_housekeeping(runner)

    stop, _provider, ticker, housekeeping = asyncio.run(start())
    try:
        deadline = time.monotonic() + 10
        while not until() and time.monotonic() < deadline:
            time.sleep(0.02)
        return until()
    finally:
        runner._cron_ticker_stop.set()  # the ticker's own stop (shutdown sets both); ``stop`` ends housekeeping
        stop.set()
        ticker.join(10)
        housekeeping.join(10)
        assert not ticker.is_alive(), "the cron ticker did not stop"


@pytest.mark.parametrize("why", ["checkout-hold", "drain"])
def test_the_gateways_ticker_starts_no_job_while_dispatch_is_closed(held_gateway, due_job, monkeypatch, why):  # noqa: F811
    from cron import jobs

    boot, operator = held_gateway
    due, ran = due_job
    cycles = threading.Event()
    real_heartbeat = jobs.record_ticker_heartbeat

    def heartbeat(*args, **kwargs):
        if "success" in kwargs:  # the end of a cycle; the start-up beat passes nothing
            cycles.set()
        return real_heartbeat(*args, **kwargs)

    monkeypatch.setattr(jobs, "record_ticker_heartbeat", heartbeat)
    if why == "drain":
        boot.runner._external_drain_active = True
    else:
        operator("hold", "--owner", "canary", "--expect", "gateway:canary")

    assert _one_ticker_cycle(boot.runner, cycles.is_set), "the ticker never finished a cycle"
    # A tick moves next_run_at before it hands the job to a pool thread, so this does not depend on the job's speed.
    (stored,) = jobs.load_jobs()
    assert stored["next_run_at"] == due["next_run_at"] and not ran.exists(), \
        f"a scheduled job was started during a {why}: the ticker got no dispatch gate"

    if why == "drain":
        boot.runner._external_drain_active = False
    else:
        operator("release", "--owner", "canary")
    assert _one_ticker_cycle(boot.runner, ran.exists), "the job never ran after dispatch reopened"
