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
* A restart that is rolled back before ``stop()`` resumes polling, but never once a newer shutdown has
  stopped polling (primary or secondary-profile adapter). One lock owns every drain stop and rollback
  resume, the resume's awaited Telegram bootstrap included: a resume blocked inside that bootstrap when a
  newer stop begins starts no poller, and neither waits on the other forever.
* A drain that raises still stops polling (primary and secondary) before adapter teardown.
* An idle ``stop()`` closes turn admission before stopping polling: an update fetched before the stop
  but dispatched during it starts no turn and is kept for the next boot exactly once. Turn admission is
  one synchronous step with the turn claim: an update that passed the earlier drain gate and is still in
  the handler's awaits (the topic-lobby lookup) when the stop begins goes to the REAL restart spool, gets
  one "queued" reply, survives adapter teardown, and the next boot replays it once.
* Normal polling with no drain is unchanged.
"""

from __future__ import annotations

import asyncio
import threading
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


class _SecondaryPoller:
    """A secondary-profile inbound adapter with the drain stop/resume contract of the Telegram adapter:
    resume reopens only what a drain stop closed, after an await (its network bootstrap)."""

    name = "secondary-telegram"

    def __init__(self) -> None:
        self.running = True
        self.drain_stopped = False

    async def stop_polling_for_drain(self) -> bool:
        was, self.running, self.drain_stopped = self.running, False, True
        return was

    async def resume_polling_after_drain(self) -> bool:
        if not self.drain_stopped:
            return False
        self.drain_stopped = False
        await asyncio.sleep(0.05)
        self.running = True
        return True


@pytest.mark.asyncio
async def test_drain_that_raises_still_stops_polling_before_teardown(standin, monkeypatch):
    """stop() with a turn running: the drain wait raises. Polling (primary and secondary) is still
    stopped before adapter teardown, so a voice note sent then reaches the next boot."""
    import gateway.run_shutdown as rs

    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    _bare_stop_phases(runner)
    secondary = _SecondaryPoller()
    runner._profile_adapters = {"second": {"telegram": secondary}}
    monkeypatch.setattr(rs, "effective_stop_drain_timeout", lambda r: r._restart_drain_timeout)

    async def _drain_raises(self, timeout, ctx):
        raise RuntimeError("drain wait blew up")

    monkeypatch.setattr(GatewayRunner, "_stop_drain_active_work", _drain_raises)
    try:
        with pytest.raises(RuntimeError, match="drain wait blew up"):
            await GatewayRunner._stop_impl(runner)
        assert runner._shutdown_event.is_set()
        # The process tail runs now (cron/MCP cleanup); adapters are not torn down yet.
        assert not adapter._app.updater.running, "a drain that raised left Telegram polling on"
        assert not secondary.running, "a drain that raised left the secondary profile polling"
        standin.voice_at(USER, 0)
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        assert _voices(events) == [], "the exiting process fetched a voice note after the drain raised"
    finally:
        turn.finish()
        await adapter.disconnect()
    assert standin.pending() == 1

    nxt = await _next_boot_delivers_once(standin, monkeypatch, lambda ev: _voices(ev), "voice on the next boot")
    assert len(_voices(nxt)) == 1, _texts(nxt)


@pytest.mark.asyncio
async def test_stale_rollback_resume_reopens_no_poller_after_newer_shutdown(standin, monkeypatch):
    """Restart A drains (polling stopped) and is cancelled before stop(); its rollback resume is
    scheduled. Shutdown B begins before that resume runs. After B's polling stop no poller runs."""
    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    turn.finish()
    _bare_stop_phases(runner)
    secondary = _SecondaryPoller()
    runner._profile_adapters = {"second": {"telegram": secondary}}

    async def _cancelled_launch():
        raise asyncio.CancelledError

    runner._launch_detached_restart_command = _cancelled_launch
    ctx = GatewayRunner._StopContext(deferred_count=lambda: 0)
    try:
        assert runner.request_restart(detached=True, via_service=False) is True
        with pytest.raises(asyncio.CancelledError):
            await runner._restart_task
        assert not adapter._app.updater.running and not secondary.running
        await asyncio.sleep(0)  # A's rollback ran: the resume task is scheduled, not yet started
        assert runner._draining is False
        resumes = [t for t in runner._background_tasks if t.get_name() == "restart-rollback-resume-polling"]
        assert resumes and not any(t.done() for t in resumes)
        await GatewayRunner._stop_begin_teardown(runner, ctx)  # shutdown B (idle)
        await asyncio.gather(*resumes, return_exceptions=True)
        await asyncio.sleep(0.3)
        assert not adapter._app.updater.running, "A's stale rollback reopened the primary poller after B"
        assert not secondary.running, "A's stale rollback reopened the secondary poller after B"
        standin.dm_at(USER, 0, "after shutdown B began")
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        assert "after shutdown B began" not in _texts(events)
    finally:
        await adapter.disconnect()
    assert standin.pending() == 1


@pytest.mark.asyncio
async def test_update_dispatched_during_idle_stop_starts_no_turn_and_is_kept_once(standin, monkeypatch):
    """Idle stop(): an update PTB fetched before polling stopped is dispatched while the stop is in
    flight. Admission is already closed, so it starts no turn; it is kept for the next boot (spooled
    once) and Telegram does not redeliver it: exactly once, never lost, never twice."""
    from agent.i18n import t

    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    turn.finish()
    _bare_stop_phases(runner)
    spooled: list = []

    async def _spool(session_key, event, pending, *a, **k):
        spooled.append((session_key, event.text))
        return True

    runner._preserve_followup_across_restart = _spool
    stop_in_flight = asyncio.Event()
    outcomes: list = []

    async def _dispatch(event):  # the real drain gate, reached once the polling stop is in flight
        adapter._accept_update()
        events.append(event)
        await stop_in_flight.wait()
        try:
            outcomes.append(await GatewayRunner._hm_dispatch_quick_and_plugin_commands(
                runner, event, event.source, event.get_command()))
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            outcomes.append(exc)

    adapter.handle_message = _dispatch
    real_stop = adapter.stop_polling_for_drain

    async def _stop_with_dispatch_in_between():
        stop_in_flight.set()
        await asyncio.sleep(0.1)  # the dispatch reaches the gate while polling is stopping
        return await real_stop()

    adapter.stop_polling_for_drain = _stop_with_dispatch_in_between
    standin.dm_at(USER, 0, "fetched just before the stop")
    await _wait(lambda: "fetched just before the stop" in _texts(events), "the update fetched before the stop")
    ctx = GatewayRunner._StopContext(deferred_count=lambda: 0)
    try:
        await GatewayRunner._stop_begin_teardown(runner, ctx)
        await _wait(lambda: outcomes, "the gate outcome")
        assert outcomes == [(True, t("gateway.busy.drain_queued", action=runner._status_action_gerund()), None)], (
            f"the gate admitted a new turn while polling stopped: {outcomes!r}")
        assert spooled == [(_SESSION, "fetched just before the stop")], spooled
        assert not runner._running_agents
    finally:
        await adapter.disconnect()
    assert standin.pending() == 0  # Telegram counts it delivered: only the spool carries it

    _new_process(monkeypatch)
    nxt_adapter, nxt = await _connect(standin, monkeypatch)
    try:
        standin.dm_at(USER, 0, "next boot live")
        await _wait(lambda: "next boot live" in _texts(nxt), "next boot polling")
        assert "fetched just before the stop" not in _texts(nxt), "redelivered on top of the spool: twice"
    finally:
        await nxt_adapter.disconnect()


@pytest.mark.asyncio
async def test_rollback_resume_blocked_in_bootstrap_starts_no_poller_once_a_newer_stop_began(standin, monkeypatch):
    """Restart A's rollback resume holds the polling lock and is blocked inside the Telegram bootstrap
    (deleteWebhook) when shutdown B begins. B raises the fence before waiting for the lock; A re-checks it
    right before starting the poller and starts nothing. Both finish within a bound; no poller runs after."""
    from telegram.ext import Updater

    adapter, events, runner, turn = await _old_process(standin, monkeypatch)
    turn.finish()
    secondary = _SecondaryPoller()
    runner._profile_adapters = {"second": {"telegram": secondary}}
    await runner._stop_inbound_polling_for_drain()  # restart A's after-turn wait drained: polling stopped
    assert not adapter._app.updater.running and not secondary.running
    stop_gen_seen_by_rollback = runner._inbound_polling_stop_gen

    in_bootstrap, release = asyncio.Event(), asyncio.Event()
    real_delete_webhook = adapter._delete_webhook_best_effort

    async def _blocked_bootstrap(*a, **k):
        in_bootstrap.set()
        await release.wait()
        return await real_delete_webhook(*a, **k)

    monkeypatch.setattr(adapter, "_delete_webhook_best_effort", _blocked_bootstrap)
    starts: list = []
    real_start_polling = Updater.start_polling

    async def _recording_start_polling(self, *a, **k):
        starts.append(runner._inbound_polling_stop_gen)
        return await real_start_polling(self, *a, **k)

    monkeypatch.setattr(Updater, "start_polling", _recording_start_polling)
    try:
        resume = asyncio.create_task(runner._resume_inbound_polling_after_drain(stop_gen_seen_by_rollback))
        await asyncio.wait_for(in_bootstrap.wait(), 5)
        stop_b = asyncio.create_task(runner._stop_inbound_polling_for_drain())  # shutdown B begins
        await asyncio.sleep(0.1)
        assert not stop_b.done(), "B's polling stop did not wait for the resume holding the lock"
        release.set()
        await asyncio.wait_for(asyncio.gather(resume, stop_b), 10)  # no deadlock: both complete
        assert [g for g in starts if g > stop_gen_seen_by_rollback] == [], (
            f"the stale resume started a poller after shutdown B began (generations at start: {starts})")
        assert not adapter._app.updater.running, "a poller is running after shutdown B's stop"
        assert not secondary.running, "the secondary poller is running after shutdown B's stop"
        standin.dm_at(USER, 0, "after shutdown B began")
        await asyncio.sleep(_LIVE_FETCH_WINDOW_S)
        assert "after shutdown B began" not in _texts(events)
    finally:
        release.set()
        await adapter.disconnect()
    assert standin.pending() == 1


@pytest.fixture
def spool_home(tmp_path, monkeypatch):
    """The real restart spool (gateway.fork_ext.restart_followups) under a throwaway HERMES_HOME."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


@pytest.mark.asyncio
async def test_update_at_idle_stop_is_handled_once_across_stop_and_next_boot_via_the_real_spool(
        standin, monkeypatch, spool_home):
    """A text passes the drain gate with admission open and is in the handler's topic-lobby lookup when an
    idle stop() begins. Through the REAL handler, reply path and restart spool: it starts no turn, is
    written to the spool once, gets one "queued" reply, is not cancelled by adapter teardown, and the next
    boot replays it once (Telegram does not redeliver it)."""
    from agent.i18n import t
    from gateway.fork_ext import restart_followups as rf
    from tests.plugins.test_telegram_offline_backlog_ptb import _adapter_for

    adapter, _unused = _adapter_for(standin, monkeypatch)
    del adapter.handle_message  # the real base-adapter dispatch into the gateway's _handle_message
    assert await adapter.connect() is True
    runner, _ = make_restart_runner(adapter)
    adapter.set_message_handler(runner._handle_message)
    runner._startup_parked_platforms = set()
    _bare_stop_phases(runner)
    in_lookup, release_lookup = threading.Event(), threading.Event()

    def _slow_lobby_lookup(_source):  # runs off-loop (asyncio.to_thread), after the drain gate
        in_lookup.set()
        release_lookup.wait(10)
        return False

    runner._is_telegram_topic_root_lobby = _slow_lobby_lookup
    runner._hm_skill_slash_rewrite = lambda *a, **k: None
    text = "sent exactly at the idle stop"
    queued_reply = t("gateway.busy.drain_queued", action=runner._status_action_gerund())

    async def _stop_idle():
        ctx = GatewayRunner._StopContext(deferred_count=lambda: 0)
        await GatewayRunner._stop_begin_teardown(runner, ctx)
        await GatewayRunner._stop_finalize_agents_and_adapters(runner, ctx)

    try:
        standin.dm_at(USER, 0, text)
        await _wait(in_lookup.is_set, "the update in the lobby lookup, past the drain gate")
        assert runner._draining is False and not runner._running_agents
        stop = asyncio.create_task(_stop_idle())
        await asyncio.sleep(0.3)  # the stop closed admission and stopped polling; the handler is mid-lookup
        assert runner._draining is True
        release_lookup.set()
        await asyncio.wait_for(stop, 20)
    finally:
        release_lookup.set()
        await adapter.disconnect()
    sent = [str((c.params or {}).get("text", "")).replace("\\", "") for c in standin.calls_of("sendMessage")]
    assert sent == [queued_reply], sent  # exactly one reply, the "queued" one (MarkdownV2 escapes removed)
    assert not runner._running_agents, "the update started a turn after admission closed"
    records, _stale = rf.take_followups()
    assert [r["text"] for r in records] == [text], records
    assert standin.pending() == 0  # Telegram counts it delivered: only the spool carries it

    _new_process(monkeypatch)
    nxt_adapter, nxt = await _connect(standin, monkeypatch)
    try:
        nxt_runner, _ = make_restart_runner(nxt_adapter)
        # nxt_adapter.handle_message is _connect's capture: the replay dispatch lands in ``nxt`` too.
        assert await nxt_runner._load_restart_followups() == 1
        assert await nxt_runner._drain_startup_restore_queue() == 1
        assert rf.take_followups()[0] == [], "the replayed follow-up was not acknowledged"
        assert await nxt_runner._load_restart_followups() == 0  # a second boot replays nothing
        standin.dm_at(USER, 0, "next boot live")
        await _wait(lambda: "next boot live" in _texts(nxt), "next boot polling")
        await asyncio.sleep(0.3)
        assert _texts(nxt).count(text) == 1, _texts(nxt)
    finally:
        await nxt_adapter.disconnect()
