"""Fork canary: ``gateway_state.json`` ``active_agents`` follows work that ends outside a turn.

Measured 2026-12-24 01:17 on the live Aegis gateway: the file said ``active_agents=1`` with no session keys for 25+
minutes while the live count was 0. The count was written at turn boundaries only, and the last unit to end was a
background delegation, so no turn came after it. The idle restart window and other waiters read that file.

Each case starts and ends one real unit in its own registry, with no session turn, and reads the file the real
writer wrote. The watcher is the one the gateway's own startup spawns.

RED: in ``gateway/run_shutdown.py::_drain_control_watcher`` drop the ``_republish_dropped_work_count()`` call.
"""

import asyncio
import threading
from contextlib import contextmanager

import pytest

from gateway import status
from gateway.run import GatewayRunner
from tests.gateway.restart_test_helpers import make_restart_runner
from tests.waiting import async_wait_until


@contextmanager
def _delegation():
    from agent.subagents import background
    release = threading.Event()
    reply = background.dispatch_async_delegation(
        goal="canary", context=None, toolsets=None, role="leaf", model=None, session_key="",
        runner=lambda: (release.wait(30), {"status": "completed", "summary": "done"})[1])
    assert reply["status"] == "dispatched", reply
    try:
        yield
    finally:
        release.set()


@contextmanager
def _cron_job():
    from cron import scheduler
    assert scheduler.try_register_running_job("canary-job")
    try:
        yield
    finally:
        scheduler.release_running_job("canary-job")


@contextmanager
def _deferred_worker(runner):
    future = asyncio.get_running_loop().create_future()
    runner._track_deferred_agent_worker(future, None)
    try:
        yield
    finally:
        future.set_result(None)


def _spawned_drain_watcher(runner, monkeypatch):
    """The drain watcher as ``_start_spawn_background_watchers`` hands it to the supervisor."""
    spawned = {}
    runner._failed_platforms = {}
    runner._spawn_supervised = lambda factory, name, **_kw: spawned.setdefault(name, factory)
    runner._spawn_reconnect_watcher = lambda: None
    runner._start_owner_watchers = lambda: None
    runner._checkout_admission_gate = lambda: None
    monkeypatch.setattr("gateway.dependency_generation_exit.arm_dependency_generation_watcher", lambda _runner: None)
    GatewayRunner._start_spawn_background_watchers(runner)
    return spawned["drain_control_watcher"]


def _published():
    status.drain_runtime_status_lane()
    return (status.read_runtime_status() or {}).get("active_agents")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["delegation", "cron", "deferred_worker"])
async def test_the_published_count_returns_to_zero_when_the_last_unit_ends_without_a_turn(kind, monkeypatch):
    runner, _adapter = make_restart_runner()
    watcher = asyncio.create_task(_spawned_drain_watcher(runner, monkeypatch)())
    unit = {"delegation": _delegation, "cron": _cron_job, "deferred_worker": lambda: _deferred_worker(runner)}[kind]
    try:
        with unit():
            assert runner._active_work_count() == 1
            runner._persist_active_agents()  # some other turn's boundary, while the unit still runs
            assert _published() == 1
        await async_wait_until(lambda: runner._active_work_count() == 0, what="the unit to end")
        await async_wait_until(lambda: _published() == 0, what="gateway_state.json active_agents to return to 0")
    finally:
        runner._running = False
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_only_a_fallen_count_is_written(monkeypatch):
    """An idle gateway must not rewrite the file every second; a count any writer published is compared."""
    runner, _adapter = make_restart_runner()
    writes = []
    monkeypatch.setattr(status, "write_runtime_status", lambda **kw: writes.append(kw["active_agents"]))
    with _cron_job():
        GatewayRunner._update_runtime_status(runner, "running")  # not only _persist_active_agents writes the count
        for _ in range(3):
            runner._republish_dropped_work_count()
    for _ in range(3):
        runner._republish_dropped_work_count()
    status.drain_runtime_status_lane()
    assert writes == [1, 0]
