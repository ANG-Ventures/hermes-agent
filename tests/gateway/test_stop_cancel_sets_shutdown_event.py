"""A stop cancelled before _shutdown_event is set must still let the process exit (t_e3510105).

The adapter fatal-error path awaits stop() under a detach-on-deadline wrapper
(_await_adapter_cleanup_with_timeout). On the deadline it cancels its task; that cancels the
stop task and CancelledError lands in _stop_impl mid-phase. 918's handler caught Exception only,
so the event stayed unset and the finally disarmed the watchdog: the process sat in
wait_for_shutdown for good (not running, draining). Now a cancellation before the event is set
gets 918's treatment (one error line, event set, watchdog left armed) and is re-raised. A
cancellation after the event is set is unchanged.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

import gateway.run as gateway_run
from gateway.run import GatewayRunner
from tests.gateway.restart_test_helpers import make_restart_runner

_ERR = "raised before the shutdown event was set"


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    r, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"), \
            patch("gateway.status.write_runtime_status"):
        yield r


def _errors(caplog):
    return [r for r in caplog.records if _ERR in r.getMessage()]


def _watchdog_disarmed(runner) -> bool:
    # _stop_impl registers this event as the armed watchdog's done-event; set == disarmed.
    return runner._shutdown_watchdog_done.is_set()


def _hang_early(monkeypatch) -> asyncio.Event:
    """The first phase parks forever (before the event is set); returns an event set on entry."""
    entered = asyncio.Event()

    async def _park(self, ctx):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _park)
    return entered


@pytest.mark.asyncio
async def test_awaiter_cancelled_mid_phase_before_event_sets_it_and_propagates(runner, monkeypatch, caplog):
    entered = _hang_early(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        awaiter = asyncio.create_task(runner.stop())
        await asyncio.wait_for(entered.wait(), 5)
        assert not runner._shutdown_event.is_set()
        awaiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await awaiter

    assert runner._stop_task.cancelled()  # re-raised as a cancellation, never swallowed
    assert runner._shutdown_event.is_set()  # on main: never set, the process waits for good
    assert not _watchdog_disarmed(runner)  # on main: disarmed by the finally
    errs = _errors(caplog)
    assert len(errs) == 1 and "CancelledError" in errs[0].getMessage()


@pytest.mark.asyncio
async def test_fatal_handler_detach_deadline_cancelling_stop_sets_event(runner, monkeypatch, caplog):
    # The production shape: run_adapters' fatal path awaits stop() inside the detach-on-deadline wrapper.
    _hang_early(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        done = await runner._await_adapter_cleanup_with_timeout(runner.stop(), 0.2)
        assert done is False
        with pytest.raises(asyncio.CancelledError):
            await runner._stop_task

    assert runner._shutdown_event.is_set()
    assert not _watchdog_disarmed(runner)
    assert len(_errors(caplog)) == 1


@pytest.mark.asyncio
async def test_cancel_after_event_is_unchanged(runner, monkeypatch, caplog):
    entered = asyncio.Event()

    async def _park(*_a, **_k):
        entered.set()
        await asyncio.Event().wait()

    # The final-cleanup tool kill runs right AFTER _shutdown_event.set().
    monkeypatch.setattr(GatewayRunner, "_stop_kill_tool_subprocesses_off_loop", staticmethod(_park))
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        awaiter = asyncio.create_task(runner.stop())
        await asyncio.wait_for(entered.wait(), 5)
        assert runner._shutdown_event.is_set()
        awaiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await awaiter

    assert _errors(caplog) == []
    assert _watchdog_disarmed(runner)


@pytest.mark.asyncio
async def test_normal_stop_is_unchanged(runner, caplog):
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    assert _errors(caplog) == []
    assert _watchdog_disarmed(runner)
