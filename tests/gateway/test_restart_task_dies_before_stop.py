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


def _assert_reset(runner) -> None:
    assert runner._draining is False
    assert runner._restart_requested is False
    assert runner._restart_task_started is False


@pytest.mark.asyncio
async def test_pre_stop_step_raises_clears_drain_and_accepts_turns_and_restarts(caplog):
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock()
    runner._await_active_work_before_restart = AsyncMock(side_effect=RuntimeError("boom"))

    assert runner.request_restart(detached=False, via_service=True) is True
    assert await _turn_refused(runner)  # draining while the task runs, as on main

    with caplog.at_level(logging.WARNING, logger="gateway.run"), pytest.raises(RuntimeError, match="boom"):
        await runner._restart_task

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
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock()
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
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock()

    assert runner.request_restart(detached=False, via_service=True) is True
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await runner._restart_task

    runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=True)
    assert runner._draining is True
    assert runner._restart_requested is True
    assert runner._restart_task_started is True
    assert not [r for r in caplog.records if _WARN in r.getMessage()]


@pytest.mark.asyncio
async def test_stop_that_raises_after_entry_is_untouched(caplog):
    """A restart that entered stop() keeps main's flag handling even when stop() raises."""
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock(side_effect=RuntimeError("stop failed"))

    assert runner.request_restart(detached=False, via_service=True) is True
    with caplog.at_level(logging.WARNING, logger="gateway.run"), pytest.raises(RuntimeError, match="stop failed"):
        await runner._restart_task

    assert runner._draining is True
    assert runner._restart_requested is True
    assert runner._restart_task_started is True
    assert not [r for r in caplog.records if _WARN in r.getMessage()]
