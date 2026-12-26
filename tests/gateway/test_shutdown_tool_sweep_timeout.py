"""The stop path waits a bounded time for the tool-kill sweep (t_b3762cd4).

The sweep runs in a worker thread and the stop awaited it with no limit, so one hung step (a sandbox exec, a slow
temp dir) held the stop until the 50 s watchdog ended the process, and nothing said which step it was.
"""

import asyncio
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from gateway.run import GatewayRunner
from gateway.run_shutdown import GatewayShutdownMixin
from tests.gateway.restart_test_helpers import make_restart_runner


# Release the sweep before pytest-asyncio closes the loop and joins its executor.
@pytest_asyncio.fixture
async def hung_environments(monkeypatch):
    """Every sweep step a no-op, but environment cleanup blocks until the test ends."""
    release = threading.Event()

    def hung_environment_cleanup():
        release.wait(timeout=60.0)

    monkeypatch.setattr("terminal_backends.process_registry.process_registry.kill_all", lambda **_k: 0)
    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", lambda *_a, **_k: ["job-1"])
    monkeypatch.setattr("agent.subagents.background.interrupt_all", lambda **_k: 0)
    monkeypatch.setattr("terminal_backends.lifecycle.cleanup_all_environments", hung_environment_cleanup)
    monkeypatch.setattr("browser.session_lifecycle.cleanup_all_browsers", lambda: None)
    monkeypatch.setattr("tools.browser_tool_lifecycle.cleanup_all_browsers", lambda: None)
    yield
    release.set()


@pytest.mark.asyncio
async def test_a_hung_sweep_is_left_behind_and_named(hung_environments, caplog):
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        marked = await asyncio.wait_for(
            GatewayRunner._stop_kill_tool_subprocesses_off_loop("post-interrupt", timeout=1.0), timeout=20)
    assert marked == ["job-1"], "the cron jobs marked before the hang still get their notice"
    [line] = [r.getMessage() for r in caplog.records if "tool kill still running" in r.getMessage()]
    assert "in cleanup_all_environments at " in line
    assert "not started: cleanup_all_browsers, cleanup_all_browsers (fork tools)" in line


@pytest.mark.asyncio
async def test_a_hung_kill_still_sends_the_cron_interrupt_notices(hung_environments, monkeypatch, caplog):
    """t_b54c69c5: the jobs were marked after the kill, so a kill left behind meant no notice for that stop, and
    the next boot sends none either."""
    release = threading.Event()
    monkeypatch.setattr("terminal_backends.process_registry.process_registry.kill_all",
                        lambda **_k: release.wait(timeout=60.0) and 0)
    runner, _adapter = make_restart_runner()
    runner._notify_interrupted_cron_jobs = AsyncMock(return_value=1)
    runner._armed_shutdown_deadline_s = 50.0
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0, started_at=time.monotonic() - 46.0)
    try:
        with caplog.at_level(logging.WARNING, logger="gateway.run"):
            await asyncio.wait_for(runner._stop_interrupt_remaining_work(ctx), timeout=20)
    finally:
        release.set()
    assert "in process_registry.kill_all at " in caplog.text
    runner._notify_interrupted_cron_jobs.assert_awaited_once_with(["job-1"])


@pytest.mark.asyncio
async def test_the_interrupt_phase_ends_before_the_watchdog(hung_environments, caplog):
    """The phase itself, 1 s before a watchdog armed at 50 s, with the sweep hung."""
    runner, _adapter = make_restart_runner()
    runner._armed_shutdown_deadline_s = 50.0
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0, started_at=time.monotonic() - 49.0)
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await asyncio.wait_for(runner._stop_interrupt_remaining_work(ctx), timeout=20)
    assert "Shutdown (post-interrupt): tool kill still running" in caplog.text


@pytest.mark.asyncio
async def test_a_whole_stop_finishes_with_the_final_sweep_hung(hung_environments, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._armed_shutdown_deadline_s = 4.0
    with caplog.at_level(logging.WARNING, logger="gateway.run"), patch("gateway.status.remove_pid_file"), \
            patch("gateway.status.publish_runtime_status"), patch("gateway.status.write_runtime_status"):
        await asyncio.wait_for(runner.stop(), timeout=20)
    assert "Shutdown (final-cleanup): tool kill still running" in caplog.text
    assert runner._shutdown_watchdog_done.is_set()


def test_the_wait_is_half_of_what_the_watchdog_has_left():
    runner = SimpleNamespace(_armed_shutdown_deadline_s=50.0)
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    assert GatewayShutdownMixin._tool_sweep_timeout(runner, ctx) is None
    ctx.started_at = time.monotonic() - 30.0
    assert GatewayShutdownMixin._tool_sweep_timeout(runner, ctx) == pytest.approx(10.0, abs=1.0)
    ctx.started_at = time.monotonic() - 60.0
    assert GatewayShutdownMixin._tool_sweep_timeout(runner, ctx) == 0.1
