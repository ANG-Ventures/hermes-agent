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
def due_job(monkeypatch, tmp_path):
    """``arm()`` stores a script job that is due now; ``ran`` is the file it writes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_start_gateway_housekeeping", lambda *_a, **_k: None)
    ran = tmp_path / "job-ran"

    def arm():
        from cron import jobs
        from hermes_time import now

        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "scripts" / "canary.py").write_text(
            f"open({str(ran)!r}, 'w', encoding='utf-8').close()\n", encoding="utf-8")
        job = jobs.create_job(prompt="", schedule="every 5m", script="canary.py", no_agent=True, deliver="local")
        jobs.update_job(job["id"], {"next_run_at": (now() - timedelta(seconds=5)).isoformat()})
        assert [j["id"] for j in jobs.get_due_jobs()] == [job["id"]], "the job is not due; the canary proves nothing"

    return arm, ran


def _one_ticker_cycle(runner, until, timeout=10.0):
    """Start cron the way the gateway does, wait for ``until()``, stop it."""
    async def start():
        return gateway_run._start_gateway_start_cron_and_housekeeping(runner)

    stop, _provider, ticker, housekeeping = asyncio.run(start())
    try:
        deadline = time.monotonic() + timeout
        while not until() and time.monotonic() < deadline:
            time.sleep(0.02)
        return until()
    finally:
        stop.set()
        ticker.join(10)
        housekeeping.join(10)
        assert not ticker.is_alive(), "the cron ticker did not stop"


@pytest.mark.parametrize("why", ["checkout-hold", "drain"])
def test_the_gateways_ticker_starts_no_job_while_dispatch_is_closed(held_gateway, due_job, monkeypatch, why):  # noqa: F811
    from cron import jobs

    boot, operator = held_gateway
    arm, ran = due_job
    arm()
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
    time.sleep(0.3)  # a wrongly dispatched job runs on a pool thread
    assert not ran.exists(), f"a scheduled job ran during a {why}: the ticker got no dispatch gate"

    if why == "drain":
        boot.runner._external_drain_active = False
    else:
        operator("release", "--owner", "canary")
    assert _one_ticker_cycle(boot.runner, ran.exists), "the job never ran after dispatch reopened"
