"""Telegram input sent after a restart drain starts waits on Telegram for the next boot (t_99d63672).

Drives the real adapter through python-telegram-bot's own HTTP stack against the local Bot API
stand-in, which serves getUpdates and honours ``offset`` (an update below the confirmed offset is
gone). A bare ``GatewayRunner`` supplies the real drain entry points: ``request_restart`` (in-band
restart, SIGUSR1, pause-for-update) and ``_stop_begin_teardown`` (every ``stop()``). All data is synthetic.

Contract:

* From the moment a drain starts, the draining process fetches nothing more: a voice note or text sent
  then is still queued on Telegram when the process exits, and the next boot delivers it exactly once.
* A restart that is rolled back before ``stop()`` resumes polling.
* Normal polling with no drain is unchanged.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.plugins.test_telegram_offline_backlog_ptb import (  # noqa: F401 (fixtures)
    USER,
    _connect,
    _drained,
    _fresh_process_cutoffs,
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


def _voices(events) -> List[Any]:
    return [e for e in events if e.message_type == MessageType.VOICE]


def _new_process(monkeypatch) -> None:
    """The next boot is a new process: no cold-boot cutoff carried over from the old one."""
    import plugins.platforms.telegram.adapter as mod

    monkeypatch.setattr(mod, "_PROCESS_COLD_BOOT_CUTOFFS", {}, raising=False)


async def _old_process(standin: _QueueStandin, monkeypatch):
    """A running gateway: connected adapter, live traffic flowing, a turn holding the restart drain open."""
    adapter, events = await _connect(standin, monkeypatch)
    runner, _ = make_restart_runner(adapter)

    async def _accept(event):
        adapter._accept_update()
        events.append(event)

    adapter.handle_message = _accept  # make_restart_runner re-wires the handler; keep the capture
    runner.stop = AsyncMock()
    runner._startup_parked_platforms = set()
    turn_done = asyncio.Event()

    async def _busy_turn() -> bool:
        await turn_done.wait()
        return True

    runner._await_active_work_before_restart = _busy_turn
    standin.dm_at(USER, 0, "live before the drain")
    await _wait(lambda: "live before the drain" in _texts(events), "live message before the drain")
    await _drained(standin, 1)
    return adapter, events, runner, turn_done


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
async def test_voice_sent_after_restart_drain_starts_reaches_next_boot_once(standin, monkeypatch):
    adapter, events, runner, turn_done = await _old_process(standin, monkeypatch)
    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        standin.voice_at(USER, 0)
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        assert _voices(events) == [], "the draining process fetched a voice note sent after drain start"
        assert standin.pending() == 1, "the voice note must still be queued on Telegram"
        turn_done.set()
        await runner._restart_task
        runner.stop.assert_awaited_once()
    finally:
        await adapter.disconnect()
    assert standin.pending() == 1, "shutdown confirmed (and so lost) the voice note"

    nxt = await _next_boot_delivers_once(standin, monkeypatch, lambda ev: _voices(ev), "voice on the next boot")
    assert len(_voices(nxt)) == 1, _texts(nxt)
    assert _voices(events) == []


@pytest.mark.asyncio
async def test_text_sent_after_restart_drain_starts_reaches_next_boot_once(standin, monkeypatch):
    adapter, events, runner, turn_done = await _old_process(standin, monkeypatch)
    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        standin.dm_at(USER, 0, "sent during the drain")
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        assert "sent during the drain" not in _texts(events)
        assert standin.pending() == 1
        turn_done.set()
        await runner._restart_task
    finally:
        await adapter.disconnect()
    assert standin.pending() == 1

    nxt = await _next_boot_delivers_once(
        standin, monkeypatch, lambda ev: "sent during the drain" in _texts(ev), "text on the next boot")
    assert _texts(nxt).count("sent during the drain") == 1, _texts(nxt)
    assert "live before the drain" not in _texts(nxt)  # confirmed by the old process, not redelivered


@pytest.mark.asyncio
async def test_voice_sent_once_stop_begins_reaches_next_boot_once(standin, monkeypatch):
    """A plain ``stop()`` (SIGTERM, service stop) drains too: polling stops before the shutdown notices."""
    adapter, events, runner, _turn_done = await _old_process(standin, monkeypatch)
    pushed = {}

    async def _notify_while_draining():  # the first await of teardown after the flags are set
        pushed["voice"] = standin.voice_at(USER, 0)
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)

    runner._notify_active_sessions_of_shutdown = _notify_while_draining
    runner._clear_plugin_message_injector = MagicMock()
    runner._mark_api_runs_shutdown_requested = MagicMock()
    runner._preserve_pending_session_claims = AsyncMock()
    runner._cancel_secondary_profile_reconnect_tasks = AsyncMock()
    runner._stop_hosted_room_worker = AsyncMock(return_value=True)
    runner._stop_systemd_watchdog = AsyncMock()
    runner._spool_held_queues_for_restart = AsyncMock(return_value=0)
    runner._spool_queued_for_restart = AsyncMock(return_value=0)
    runner._cancel_pending_boot_resumes_for_shutdown = AsyncMock()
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
async def test_restart_rolled_back_before_stop_resumes_polling(standin, monkeypatch):
    adapter, events, runner, _turn_done = await _old_process(standin, monkeypatch)

    async def _fails() -> bool:
        raise RuntimeError("after-turn wait broke")

    runner._await_active_work_before_restart = _fails
    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        with pytest.raises(RuntimeError):
            await runner._restart_task
        await asyncio.sleep(0)  # the rollback runs one loop step after the done-callback
        assert runner._draining is False
        standin.dm_at(USER, 0, "after the rollback")
        await _wait(lambda: "after the rollback" in _texts(events), "polling resumed after the rollback")
        await _drained(standin, 1)
        runner.stop.assert_not_awaited()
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
