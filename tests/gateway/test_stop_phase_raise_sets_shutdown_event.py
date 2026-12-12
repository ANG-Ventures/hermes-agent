"""A stop phase that raises before _shutdown_event is set must still let the process exit (t_d16a9091).

When a phase raised before _stop_release_runtime_state set _shutdown_event, the process sat in
wait_for_shutdown for good: not running, draining, watchdog disarmed by _stop_impl's finally. The fix
logs one error line, sets the event, leaves the hard-exit watchdog ARMED as the exit backstop, and
re-raises. It writes nothing to the restart spool. A raise after the event, and a
stop that does not raise, behave as before (watchdog disarmed).
"""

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


def _raise_early(monkeypatch):
    async def _boom(self, ctx):
        raise RuntimeError("early boom")

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _boom)


def _watchdog_disarmed(runner) -> bool:
    # _stop_impl registers this event as the armed watchdog's done-event; set == disarmed.
    return runner._shutdown_watchdog_done.is_set()


@pytest.mark.asyncio
async def test_early_phase_raise_sets_event_logs_once_and_propagates(runner, monkeypatch, caplog):
    _raise_early(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="gateway.run"), pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    errs = _errors(caplog)
    assert len(errs) == 1
    assert "early boom" in errs[0].getMessage() and errs[0].levelno == logging.ERROR


@pytest.mark.asyncio
async def test_early_phase_raise_leaves_watchdog_armed(runner, monkeypatch):
    _raise_early(monkeypatch)

    with pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    # The tail that follows has unbounded waits; the watchdog stays armed as the exit backstop.
    assert not _watchdog_disarmed(runner)


@pytest.mark.asyncio
async def test_late_raise_before_event_in_release_phase_sets_event(runner, caplog):
    # _drain_active_session_releases runs in _stop_release_runtime_state BEFORE _shutdown_event.set().
    runner._drain_active_session_releases = AsyncMock(side_effect=RuntimeError("late boom"))

    with caplog.at_level(logging.ERROR, logger="gateway.run"), pytest.raises(RuntimeError, match="late boom"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    assert len(_errors(caplog)) == 1
    assert not _watchdog_disarmed(runner)


@pytest.mark.asyncio
async def test_in_band_restart_whose_stop_phase_raises_sets_event(runner, monkeypatch, caplog):
    _raise_early(monkeypatch)
    runner._await_active_work_before_restart = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "gateway.fork_ext.unclean_restart_notice.record_in_band_restart", lambda *a, **k: None
    )

    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        assert runner.request_restart(detached=False, via_service=True) is True
        with pytest.raises(RuntimeError, match="early boom"):
            await runner._restart_task

    assert runner._shutdown_event.is_set()  # on main: never set, the process waits for good
    assert len(_errors(caplog)) == 1


@pytest.mark.asyncio
async def test_early_raise_handler_writes_nothing_to_the_restart_spool(runner, monkeypatch):
    # The handler must not spool: a sweep here can write an item a running turn's drain also spools,
    # and the next boot replays both (F174 / Prism 1a4cbe4bf9c7). An early raise exits without spooling.
    _raise_early(monkeypatch)
    runner._held_queues = {"sess-1": [object()]}
    preserve = AsyncMock(return_value=True)
    runner._preserve_followup_across_restart = preserve
    monkeypatch.setattr("gateway.queue_mgmt.log_items", lambda *a, **k: None)

    with pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    assert preserve.await_count == 0


@pytest.mark.asyncio
async def test_raise_after_event_is_unchanged(runner, monkeypatch, caplog):
    async def _kill_boom(*_a, **_k):
        raise RuntimeError("after boom")

    # The final-cleanup tool kill runs right AFTER _shutdown_event.set().
    monkeypatch.setattr(GatewayRunner, "_stop_kill_tool_subprocesses_off_loop", staticmethod(_kill_boom))
    sweep = AsyncMock(return_value=0)
    runner._spool_adapter_pending_for_restart = sweep

    with caplog.at_level(logging.ERROR, logger="gateway.run"), pytest.raises(RuntimeError, match="after boom"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    assert _errors(caplog) == []
    assert sweep.await_count == 1  # the release phase's own late sweep only, no extra call
    assert _watchdog_disarmed(runner)


@pytest.mark.asyncio
async def test_stop_that_does_not_raise_is_unchanged(runner, caplog):
    with caplog.at_level(logging.ERROR, logger="gateway.run"):
        await runner.stop()

    assert runner._shutdown_event.is_set()
    assert _errors(caplog) == []
    assert _watchdog_disarmed(runner)
