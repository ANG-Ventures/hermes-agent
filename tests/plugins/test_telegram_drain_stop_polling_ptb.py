"""Telegram polling stops at the END of a restart/shutdown drain, right before adapter teardown (t_99d63672).

Drives the real adapter through python-telegram-bot's own HTTP stack against the local Bot API
stand-in, which serves getUpdates and honours ``offset`` (an update below the confirmed offset is
gone). A bare ``GatewayRunner`` supplies the real drain entry points: ``request_restart`` (in-band
restart, SIGUSR1, pause-for-update), ``_stop_begin_teardown`` (first phase of every ``stop()``) and
``_stop_finalize_agents_and_adapters`` (the phase after the drain wait, ending in adapter teardown).
All data is synthetic.

Contract (operator ruling on #989):

* While a turn is still running during the drain, the process keeps polling: the owner's approval
  press (callback_query) and ``/stop`` still reach the running process.
* Once no turn is running (the restart's after-turn wait drained, ``stop()`` began idle, or ``stop()``'s
  drain ended), the process fetches nothing more: a voice note or text sent then is still queued on
  Telegram when the process exits, and the next boot delivers it exactly once.
* A restart that is rolled back before ``stop()`` resumes polling.
* Normal polling with no drain is unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.plugins.test_telegram_offline_backlog_ptb import (  # noqa: F401 (fixtures)
    USER,
    _connect,
    _drained,
    _fresh_process_cutoffs,
    _past_cutoff_second,
    _QueueStandin,
    _texts,
    _wait,
    standin,
)
from gateway.platforms.base import MessageType  # noqa: E402
from gateway.run import GatewayRunner  # noqa: E402
from tests.gateway.restart_test_helpers import make_restart_runner  # noqa: E402

# A live poller fetches a pushed update within milliseconds (the stand-in answers the open long poll).
_LIVE_FETCH_WINDOW_S = 1.5
_SESSION = "agent:main:telegram:dm:111"
_APPROVAL_ID = 4242


def _voices(events) -> List[Any]:
    return [e for e in events if e.message_type == MessageType.VOICE]


def _new_process(monkeypatch) -> None:
    """The next boot is a new process: no cold-boot cutoff carried over from the old one."""
    import plugins.platforms.telegram.adapter as mod

    monkeypatch.setattr(mod, "_PROCESS_COLD_BOOT_CUTOFFS", {}, raising=False)


class _Turn:
    """One running turn: registered in ``_running_agents`` until ``finish()``; holds the after-turn wait."""

    def __init__(self, runner) -> None:
        self.runner = runner
        self.done = asyncio.Event()
        runner._running_agents[_SESSION] = MagicMock(name="running-agent")

    def finish(self) -> None:
        self.runner._running_agents.pop(_SESSION, None)
        self.done.set()

    async def after_turn_wait(self) -> bool:  # stands in for _await_active_work_before_restart
        await self.done.wait()
        return True


async def _old_process(standin: _QueueStandin, monkeypatch):
    """A running gateway: connected adapter, live traffic flowing, one turn running."""
    adapter, events = await _connect(standin, monkeypatch)
    runner, _ = make_restart_runner(adapter)

    async def _accept(event):
        adapter._accept_update()
        events.append(event)

    adapter.handle_message = _accept  # make_restart_runner re-wires the handler; keep the capture
    runner.stop = AsyncMock()
    runner._startup_parked_platforms = set()
    turn = _Turn(runner)
    runner._await_active_work_before_restart = turn.after_turn_wait
    standin.dm_at(USER, 0, "live before the drain")
    await _wait(lambda: "live before the drain" in _texts(events), "live message before the drain")
    await _drained(standin, 1)
    return adapter, events, runner, turn


def _bare_stop_phases(runner) -> None:
    """Collaborators of the stop() phases that this file does not exercise."""
    runner._clear_plugin_message_injector = MagicMock()
    runner._mark_api_runs_shutdown_requested = MagicMock()
    runner._preserve_pending_session_claims = AsyncMock()
    runner._cancel_secondary_profile_reconnect_tasks = AsyncMock()
    runner._stop_hosted_room_worker = AsyncMock(return_value=True)
    runner._stop_systemd_watchdog = AsyncMock()
    runner._notify_active_sessions_of_shutdown = AsyncMock()
    runner._spool_held_queues_for_restart = AsyncMock(return_value=0)
    runner._spool_queued_for_restart = AsyncMock(return_value=0)
    runner._cancel_pending_boot_resumes_for_shutdown = AsyncMock()
    runner._finalize_shutdown_agents = AsyncMock()
    runner._cancel_process_completion_batch_tasks = AsyncMock()


def _approval_resolutions(adapter, monkeypatch) -> list:
    """The running turn is blocked on an exec approval; record what the owner's button press resolves."""
    resolved: list = []

    def _resolve(session_key, choice, *a, **k):
        resolved.append((session_key, choice))
        return 1

    monkeypatch.setattr("tools.approval.resolve_gateway_approval", _resolve)
    # The press comes from the owner; button authorization is not what this file tests.
    monkeypatch.setattr(adapter, "_is_callback_user_authorized", lambda user_id, **_k: str(user_id) == str(USER))
    adapter._approval_state[_APPROVAL_ID] = _SESSION
    return resolved


async def _approval_and_stop_reach_the_running_turn(standin, adapter, events, resolved) -> None:
    await _past_cutoff_second(adapter)  # a /stop dated in the boot cutoff's own second counts as backlog
    standin.callback(USER, USER, 7, f"ea:once:{_APPROVAL_ID}")
    standin.dm_at(USER, 0, "/stop")
    await _wait(lambda: any(t.startswith("/stop") for t in _texts(events)),
                "/stop reaching the running process", timeout=_LIVE_FETCH_WINDOW_S * 4)
    await _wait(lambda: resolved, f"approval press reaching the running turn (pending={standin.pending()}, "
                f"answers={[c.params for c in standin.calls_of('answerCallbackQuery')]})",
                timeout=_LIVE_FETCH_WINDOW_S * 4)
    assert resolved == [(_SESSION, "once")]
    await _drained(standin, 1)


async def _next_boot_delivers_once(standin, monkeypatch, pred, what: str):
    _new_process(monkeypatch)
    adapter, events = await _connect(standin, monkeypatch)
    try:
        await _wait(lambda: pred(events), what)
        await _drained(standin, 1)
        await asyncio.sleep(0.3)
        return events
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_restart_drain_with_a_running_turn_still_delivers_approval_press_and_stop(standin, monkeypatch):
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    resolved = _approval_resolutions(adapter, monkeypatch)
    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        await asyncio.sleep(0.2)  # the restart task is in its after-turn wait
        await _approval_and_stop_reach_the_running_turn(standin, adapter, events, resolved)
        assert adapter._app.updater.running, "polling stopped while a turn was still running"
        turn.finish()
        await runner._restart_task
        runner.stop.assert_awaited_once()
    finally:
        await adapter.disconnect()


async def _restart_with_input_during_stop(standin, monkeypatch, push):
    """Restart: the running turn finishes, the after-turn wait ends, input arrives while stop() runs."""
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    seen_during_stop: list = []

    async def _stop(**_kw):  # stop() up to (not including) adapter teardown
        push()
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        seen_during_stop.extend(events)

    runner.stop = AsyncMock(side_effect=_stop)
    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        await asyncio.sleep(0.2)
        turn.finish()
        await runner._restart_task
        runner.stop.assert_awaited_once()
        assert standin.pending() == 1, "the input sent after the turn finished must still be queued on Telegram"
    finally:
        await adapter.disconnect()  # adapter teardown
    assert standin.pending() == 1, "shutdown confirmed (and so lost) the input"
    return events, seen_during_stop


@pytest.mark.asyncio
async def test_voice_sent_after_restart_turn_finished_reaches_next_boot_once(standin, monkeypatch):
    events, seen = await _restart_with_input_during_stop(standin, monkeypatch, lambda: standin.voice_at(USER, 0))
    assert _voices(seen) == [], "the stopping process fetched a voice note sent after the drain's turn finished"
    nxt = await _next_boot_delivers_once(standin, monkeypatch, lambda ev: _voices(ev), "voice on the next boot")
    assert len(_voices(nxt)) == 1, _texts(nxt)
    assert _voices(events) == []


@pytest.mark.asyncio
async def test_text_sent_after_restart_turn_finished_reaches_next_boot_once(standin, monkeypatch):
    events, seen = await _restart_with_input_during_stop(
        standin, monkeypatch, lambda: standin.dm_at(USER, 0, "sent after the turn"))
    assert "sent after the turn" not in _texts(seen)
    nxt = await _next_boot_delivers_once(
        standin, monkeypatch, lambda ev: "sent after the turn" in _texts(ev), "text on the next boot")
    assert _texts(nxt).count("sent after the turn") == 1, _texts(nxt)
    assert "live before the drain" not in _texts(nxt)  # confirmed by the old process, not redelivered


@pytest.mark.asyncio
async def test_stop_with_a_running_turn_keeps_polling_until_drain_end_then_voice_reaches_next_boot(
        standin, monkeypatch):
    """SIGTERM / service stop with a turn running: approval press and /stop reach the turn during the
    drain; polling stops at the drain end, before adapter teardown."""
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    resolved = _approval_resolutions(adapter, monkeypatch)
    _bare_stop_phases(runner)
    order: list = []

    async def _teardown(a, platform, **_kw):
        order.append(("teardown", a._app.updater.running))
        await a.disconnect()

    async def _finalize_agents(_agents):  # after the drain, before teardown
        standin.voice_at(USER, 0)
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)

    runner._bounded_adapter_teardown = _teardown
    runner._finalize_shutdown_agents = AsyncMock(side_effect=_finalize_agents)
    ctx = GatewayRunner._StopContext(deferred_count=lambda: 0)
    try:
        await GatewayRunner._stop_begin_teardown(runner, ctx)
        assert adapter._app.updater.running, "stop() stopped polling while a turn was still running"
        await _approval_and_stop_reach_the_running_turn(standin, adapter, events, resolved)
        turn.finish()  # the drain wait ends: the turn finished
        await GatewayRunner._stop_finalize_agents_and_adapters(runner, ctx)
        assert order == [("teardown", False)], order
        assert _voices(events) == [], "the stopping process fetched a voice note sent after the drain ended"
    finally:
        await adapter.disconnect()
    assert standin.pending() == 1

    nxt = await _next_boot_delivers_once(standin, monkeypatch, lambda ev: _voices(ev), "voice on the next boot")
    assert len(_voices(nxt)) == 1, _texts(nxt)


@pytest.mark.asyncio
async def test_voice_sent_once_idle_stop_begins_reaches_next_boot_once(standin, monkeypatch):
    """A plain ``stop()`` with no turn running: polling stops first, before the shutdown notices."""
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    turn.finish()
    _bare_stop_phases(runner)
    pushed = {}

    async def _notify_while_draining():  # the first await of teardown after the flags are set
        pushed["voice"] = standin.voice_at(USER, 0)
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)

    runner._notify_active_sessions_of_shutdown = _notify_while_draining
    ctx = GatewayRunner._StopContext(deferred_count=lambda: 0)
    try:
        await GatewayRunner._stop_begin_teardown(runner, ctx)
        assert pushed, "teardown never reached the notify phase"
        assert _voices(events) == [], "the stopping process fetched a voice note sent during teardown"
    finally:
        await adapter.disconnect()
    assert standin.pending() == 1

    nxt = await _next_boot_delivers_once(standin, monkeypatch, lambda ev: _voices(ev), "voice on the next boot")
    assert len(_voices(nxt)) == 1, _texts(nxt)


@pytest.mark.asyncio
async def test_restart_cancelled_before_stop_resumes_polling(standin, monkeypatch):
    """The after-turn wait drained (polling stopped), then the restart task is cancelled before stop()."""
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    turn.finish()
    polling_at_launch: list = []

    async def _cancelled_launch():
        polling_at_launch.append(adapter._app.updater.running)
        raise asyncio.CancelledError

    runner._launch_detached_restart_command = _cancelled_launch
    try:
        assert runner.request_restart(detached=True, via_service=False) is True
        with pytest.raises(asyncio.CancelledError):
            await runner._restart_task
        await asyncio.sleep(0)  # the rollback runs one loop step after the done-callback
        assert runner._draining is False
        standin.dm_at(USER, 0, "after the rollback")
        await _wait(lambda: "after the rollback" in _texts(events), "polling resumed after the rollback")
        await _drained(standin, 1)
        runner.stop.assert_not_awaited()
        if hasattr(adapter, "resume_polling_after_drain"):  # main never stops polling here: plain control
            assert polling_at_launch == [False], "the drained after-turn wait should have stopped polling"
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_normal_polling_without_a_drain_is_unchanged(standin, monkeypatch):
    adapter, events = await _connect(standin, monkeypatch)
    try:
        standin.dm_at(USER, 0, "plain live text")
        standin.voice_at(USER, 0)
        await _wait(lambda: "plain live text" in _texts(events) and _voices(events), "live text + voice")
        await _drained(standin, 2)
        await asyncio.sleep(0.3)
        assert _texts(events).count("plain live text") == 1 and len(_voices(events)) == 1
        assert adapter._app.updater.running and not adapter._teardown_started
    finally:
        await adapter.disconnect()
