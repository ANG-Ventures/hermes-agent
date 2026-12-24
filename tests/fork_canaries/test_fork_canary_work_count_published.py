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
            await runner._republish_dropped_work_count()
    for _ in range(3):
        await runner._republish_dropped_work_count()
    status.drain_runtime_status_lane()
    assert writes == [1, 0]


@pytest.mark.asyncio
async def test_a_failed_write_is_retried_on_the_next_tick(monkeypatch):
    """A count that never reached the file is not a published one: the zero must be written again."""
    runner, _adapter = make_restart_runner()
    real, attempts = status.write_runtime_status, []

    def write(**kw):
        attempts.append(kw["active_agents"])
        if attempts == [1, 0]:
            raise OSError("disk full")
        return real(**kw)

    monkeypatch.setattr(status, "write_runtime_status", write)
    with _cron_job():
        runner._persist_active_agents()
        assert _published() == 1
    await runner._republish_dropped_work_count()
    assert _published() == 1, "the first zero write fails"
    await runner._republish_dropped_work_count()
    assert _published() == 0
    await runner._republish_dropped_work_count()
    status.drain_runtime_status_lane()
    assert attempts == [1, 0, 0]


@pytest.mark.asyncio
async def test_the_tick_does_not_hold_the_loop_behind_a_dispatch_writing_the_registry():
    """A dispatch holds the delegation registry's lock across its durable file write; the loop must keep running."""
    from agent.subagents import background
    runner, _adapter = make_restart_runner()
    runner._published_work_count = 1  # the drop is published too, not only compared
    held, release = threading.Event(), threading.Event()

    def slow_dispatch():
        with background._records_lock:
            held.set()
            release.wait(10)

    writer = threading.Thread(target=slow_dispatch, daemon=True)
    writer.start()
    assert held.wait(10)
    try:
        tick = asyncio.create_task(runner._republish_dropped_work_count())
        await asyncio.sleep(0)  # the tick runs up to its first real suspension
        assert not tick.done(), "the tick read the count on the loop, behind the registry lock"
    finally:
        release.set()
    await tick
    writer.join(10)
    assert _published() == 0


@pytest.mark.asyncio
async def test_a_count_published_during_the_read_is_not_overwritten_by_the_older_read(monkeypatch):
    """A delegation that starts and is published while the tick reads must not be published away as idle."""
    runner, _adapter = make_restart_runner()
    runner._published_work_count = 1  # an earlier unit, now ended
    loop, live, published = asyncio.get_running_loop(), [0], threading.Event()

    def turn_boundary():
        live[0] = 1
        runner._persist_active_agents()
        published.set()

    def delegations():
        seen = live[0]
        if threading.current_thread() is not threading.main_thread():
            loop.call_soon_threadsafe(turn_boundary)
            # The tick must resume with ``seen`` after it: a read that ends before the tick awaits it lets no turn in.
            assert published.wait(30)
        return seen

    monkeypatch.setattr("gateway.run_shutdown._active_async_delegation_count", delegations)
    await runner._republish_dropped_work_count()
    assert live == [1] and _published() == 1
