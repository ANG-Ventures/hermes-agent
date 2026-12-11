"""A restart task that ends before stop() must not leave the gateway draining for good (t_889c49cd).

request_restart sets _draining/_restart_requested/_restart_task_started and starts _run_restart, which
awaits pre-stop steps before stop(). If one of those raises or the task is cancelled, the gateway used to
refuse every new turn (and every further in-band restart) for the life of the process.
"""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from agent.i18n import t
from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE
from gateway.run_shutdown import _resolve_gateway_exit_verdict
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

_WARN = "Restart task ended before stop()"


def _turn_event() -> MessageEvent:
    return MessageEvent(text="hello", message_type=MessageType.TEXT, source=make_restart_source(), message_id="m2")


async def _turn_refused(runner) -> bool:
    """True when the drain gate refuses a new turn (the 'draining for a maintenance action' reply)."""
    event = _turn_event()
    handled, result, _cmd = await runner._hm_dispatch_quick_and_plugin_commands(event, event.source, None)
    return handled and result == t("gateway.busy.drain_rejected_new_work", action=runner._status_action_gerund())


def _runner():
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock()
    runner._startup_parked_platforms = set()  # _serving_state(); set by __init__ on a real runner
    return runner


def _assert_reset(runner) -> None:
    assert runner._draining is False
    assert runner._restart_requested is False
    assert runner._restart_task_started is False
    assert runner._restart_via_service is False
    assert runner._restart_detached is False
    # gateway_state put back to the serving value through the same writer the after-turn wait used.
    runner._update_runtime_status.assert_called_with("running")


def _assert_untouched(runner) -> None:
    assert runner._draining is True
    assert runner._restart_requested is True
    assert runner._restart_task_started is True


@pytest.mark.asyncio
async def test_pre_stop_step_raises_clears_drain_and_accepts_turns_and_restarts(caplog):
    runner = _runner()
    runner._await_active_work_before_restart = AsyncMock(side_effect=RuntimeError("boom"))

    assert runner.request_restart(detached=False, via_service=True) is True
    assert await _turn_refused(runner)  # draining while the task runs, as on main

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        with pytest.raises(RuntimeError, match="boom"):
            await runner._restart_task
        await asyncio.sleep(0)  # the reset runs one loop step after the done-callback

    runner.stop.assert_not_awaited()
    _assert_reset(runner)
    assert not await _turn_refused(runner)
    warnings = [r for r in caplog.records if _WARN in r.getMessage()]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0].getMessage()

    # A second in-band restart is accepted, not "already in progress".
    runner._await_active_work_before_restart = AsyncMock(return_value=True)
    assert runner.request_restart(detached=False, via_service=True) is True
    await runner._restart_task
    runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=True)


@pytest.mark.asyncio
async def test_cancel_before_stop_clears_drain_and_cancellation_propagates(caplog):
    runner = _runner()
    gate = asyncio.Event()

    async def _wait_forever():
        await gate.wait()

    runner._await_active_work_before_restart = _wait_forever

    assert runner.request_restart(detached=False, via_service=True) is True
    await asyncio.sleep(0)  # let the task reach the pre-stop await
    assert await _turn_refused(runner)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        runner._restart_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner._restart_task
        await asyncio.sleep(0)  # the reset runs one loop step after the done-callback

    assert runner._restart_task.cancelled()
    runner.stop.assert_not_awaited()
    _assert_reset(runner)
    assert not await _turn_refused(runner)
    warnings = [r for r in caplog.records if _WARN in r.getMessage()]
    assert len(warnings) == 1 and "cancelled" in warnings[0].getMessage()

    runner._await_active_work_before_restart = AsyncMock(return_value=True)
    assert runner.request_restart(detached=False, via_service=True) is True
    await runner._restart_task
    runner.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_normal_restart_enters_stop_and_flags_as_on_main(caplog):
    runner = _runner()

    assert runner.request_restart(detached=False, via_service=True) is True
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await runner._restart_task

    runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=True)
    _assert_untouched(runner)
    assert not [r for r in caplog.records if _WARN in r.getMessage()]


@pytest.mark.asyncio
async def test_stop_that_raises_after_entry_is_untouched(caplog):
    """A restart that entered stop() keeps main's flag handling even when stop() raises."""
    runner = _runner()
    runner.stop = AsyncMock(side_effect=RuntimeError("stop failed"))

    assert runner.request_restart(detached=False, via_service=True) is True
    with caplog.at_level(logging.WARNING, logger="gateway.run"), pytest.raises(RuntimeError, match="stop failed"):
        await runner._restart_task

    _assert_untouched(runner)
    assert not [r for r in caplog.records if _WARN in r.getMessage()]


@pytest.mark.asyncio
async def test_cancel_immediately_after_request_with_no_yield_clears_drain(caplog):
    """Cancelled before the coroutine's first step: the body never runs, the done-callback still resets."""
    runner = _runner()
    runner._await_active_work_before_restart = AsyncMock(return_value=True)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert runner.request_restart(detached=False, via_service=True) is True
        runner._restart_task.cancel()  # no yield in between
        with pytest.raises(asyncio.CancelledError):
            await runner._restart_task
        await asyncio.sleep(0)

    runner._await_active_work_before_restart.assert_not_awaited()
    runner.stop.assert_not_awaited()
    _assert_reset(runner)
    assert not await _turn_refused(runner)
    warnings = [r for r in caplog.records if _WARN in r.getMessage()]
    assert len(warnings) == 1 and "cancelled" in warnings[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["stop_task", "not_running"])
async def test_early_end_while_another_stop_owns_shutdown_touches_no_flag(caplog, owner):
    """A stop already in teardown (or _running false) owns the flags: leave every one as it is."""
    runner = _runner()
    gate = asyncio.Event()

    async def _wait_forever():
        await gate.wait()

    runner._await_active_work_before_restart = _wait_forever
    assert runner.request_restart(detached=False, via_service=True) is True
    await asyncio.sleep(0)
    other_stop = None
    if owner == "stop_task":
        other_stop = asyncio.get_running_loop().create_future()
        runner._stop_task = other_stop
    else:
        runner._running = False
    runner._update_runtime_status.reset_mock()

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        runner._restart_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner._restart_task
        await asyncio.sleep(0)

    _assert_untouched(runner)
    runner._update_runtime_status.assert_not_called()
    assert not [r for r in caplog.records if _WARN in r.getMessage()]
    if other_stop is not None:
        other_stop.cancel()


@pytest.mark.asyncio
async def test_signal_stop_queued_in_same_step_as_task_end_keeps_restart_flags(caplog, monkeypatch):
    """F170 high: the task dies and a signal handler's create_task(runner.stop()) is queued in the same loop
    step, after the done-callback. The reset is deferred one step, so it sees _stop_task and touches nothing:
    exit code and persisted state as on main."""
    from gateway.run import GatewayRunner

    runner = _runner()
    del runner.stop  # the real stop(): it assigns _stop_task on its first step
    runner._stop_loop_liveness_guards = lambda: None
    release = asyncio.Event()

    async def _stop_impl(_self):
        await release.wait()

    monkeypatch.setattr(GatewayRunner, "_stop_impl", _stop_impl)
    loop = asyncio.get_running_loop()
    pre_stop = loop.create_future()
    runner._await_active_work_before_restart = lambda: pre_stop

    assert runner.request_restart(detached=False, via_service=True) is True
    await asyncio.sleep(0)  # the task now awaits pre_stop
    runner._update_runtime_status.reset_mock()

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        # Ready queue: [task wakeup (raises -> queues the done-callback), signal handler (queues stop's step)].
        pre_stop.set_exception(RuntimeError("boom"))
        loop.call_soon(lambda: asyncio.create_task(runner.stop()))
        with pytest.raises(RuntimeError, match="boom"):
            await runner._restart_task
        for _ in range(3):
            await asyncio.sleep(0)

    assert runner._stop_task is not None
    _assert_untouched(runner)
    assert runner._restart_via_service is True
    runner._update_runtime_status.assert_not_called()
    assert not [r for r in caplog.records if _WARN in r.getMessage()]
    runner._exit_with_failure = False  # set by __init__ on a real runner
    # Signal-initiated exit with the restart still requested: the service-restart code, as on main.
    with pytest.raises(SystemExit) as exit_info:
        _resolve_gateway_exit_verdict(runner, signal_initiated_shutdown=True)
    assert exit_info.value.code == GATEWAY_SERVICE_RESTART_EXIT_CODE
    release.set()
    await runner._stop_task


@pytest.mark.asyncio
async def test_planned_stop_after_recovered_via_service_restart_is_not_a_service_restart():
    """F170 medium: after a recovered via-service restart, a later planned stop exits as a planned stop."""
    runner = _runner()
    runner._await_active_work_before_restart = AsyncMock(side_effect=RuntimeError("boom"))

    assert runner.request_restart(detached=True, via_service=True) is True
    with pytest.raises(RuntimeError, match="boom"):
        await runner._restart_task
    await asyncio.sleep(0)

    _assert_reset(runner)
    runner._exit_with_failure = False  # set by __init__ on a real runner
    assert _resolve_gateway_exit_verdict(runner, signal_initiated_shutdown=False) is True
