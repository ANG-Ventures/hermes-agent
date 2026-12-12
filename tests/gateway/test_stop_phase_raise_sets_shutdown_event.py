"""A stop phase that raises before _shutdown_event is set must still let the process exit (t_d16a9091).

When a phase raised before _stop_release_runtime_state set _shutdown_event, the process sat in
wait_for_shutdown for good: not running, draining, watchdog disarmed by _stop_impl's finally. The fix
logs one error line, runs the existing restart spool sweep once (bounded, best effort), sets the event,
leaves the hard-exit watchdog ARMED as the exit backstop, and re-raises. A raise after the event, and a
stop that does not raise, behave as before (watchdog disarmed).
"""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

import gateway.run as gateway_run
import gateway.run_shutdown as run_shutdown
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
async def test_early_raise_spools_held_item_once(runner, monkeypatch):
    _raise_early(monkeypatch)
    held = object()
    runner._held_queues = {"sess-1": [held]}
    preserve = AsyncMock(return_value=True)
    runner._preserve_followup_across_restart = preserve
    monkeypatch.setattr("gateway.queue_mgmt.log_items", lambda *a, **k: None)

    with pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    held_calls = [c for c in preserve.await_args_list if c.kwargs.get("reason") == "queue_held"]
    assert len(held_calls) == 1 and held_calls[0].args[:2] == ("sess-1", held)
    assert runner._shutdown_event.is_set()


@pytest.mark.asyncio
async def test_spool_sweep_raising_still_sets_event(runner, monkeypatch, caplog):
    _raise_early(monkeypatch)
    sweep = AsyncMock(side_effect=OSError("spool disk gone"))
    runner._spool_adapter_pending_for_restart = sweep

    with caplog.at_level(logging.WARNING, logger="gateway.run"), pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    assert sweep.await_count == 1
    assert runner._shutdown_event.is_set()
    assert any("spool sweep after the failed shutdown phase" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_spool_sweep_timing_out_still_sets_event(runner, monkeypatch, caplog):
    _raise_early(monkeypatch)
    calls = []

    async def _hang():
        calls.append(1)
        await asyncio.sleep(3600)

    runner._spool_adapter_pending_for_restart = _hang
    _orig_wait_for = asyncio.wait_for

    async def _short_wait_for(aw, timeout):
        return await _orig_wait_for(aw, 0.05 if timeout == 5.0 else timeout)

    monkeypatch.setattr(run_shutdown.asyncio, "wait_for", _short_wait_for)

    with caplog.at_level(logging.WARNING, logger="gateway.run"), pytest.raises(RuntimeError, match="early boom"):
        await runner.stop()

    assert calls == [1]
    assert runner._shutdown_event.is_set()
    assert any("spool sweep after the failed shutdown phase" in r.getMessage() for r in caplog.records)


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
