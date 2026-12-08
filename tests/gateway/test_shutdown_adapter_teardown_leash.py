"""Adapter teardown on the shutdown path is capped to what is left of the watchdog leash (t_c14301d5).

3 of 9 shutdown-watchdog fires (11-24..12-07, Studio default gateway) died with Telegram's
``Updater.stop()`` in flight. A 30 s drain timeout leaves about 16 s of the 50 s leash, and the adapter
loop gave every adapter its own configured bound per step (cancel + disconnect, 5 s each by default)
regardless of what was left. Now ``disconnect()`` gets ``min(configured, leash left - reserve)``;
``cancel_background_tasks()`` keeps the configured bound because it spools parked follow-ups (Prism
017b9dc9c459 on #754).
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.run_shutdown import _POST_ADAPTER_TEARDOWN_RESERVE_S, GatewayShutdownMixin
from plugins.platforms.telegram.adapter import TelegramAdapter

LEASH_S = 50.0


async def _hang_forever():
    await asyncio.Event().wait()


def _telegram_with_hanging_updater_stop(monkeypatch, entered: list) -> TelegramAdapter:
    """A real TelegramAdapter whose ``Updater.stop()`` never returns (the CLOSE-WAIT socket case)."""

    async def _stop():
        entered.append(time.monotonic())
        await _hang_forever()

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    monkeypatch.setattr(adapter, "_release_platform_lock", MagicMock())
    monkeypatch.setattr(adapter, "_set_status_indicator", AsyncMock())
    monkeypatch.setattr(adapter, "_cancel_pending_delivery_tasks", AsyncMock())
    app = MagicMock()
    app.updater = MagicMock()
    app.updater.running = True
    app.updater.stop = _stop
    app.running = True
    app.stop = AsyncMock()
    app.shutdown = AsyncMock()
    adapter._app = app
    adapter._bot = MagicMock()
    return adapter


def _runner_in_teardown(adapters: dict) -> GatewayRunner:
    runner = object.__new__(GatewayRunner)
    runner._restart_requested = False
    runner._restart_detached = False
    runner._finalize_shutdown_agents = AsyncMock()
    runner._armed_shutdown_deadline_s = LEASH_S
    runner.adapters = adapters
    runner._profile_adapters = {}
    return runner


@pytest.mark.asyncio
async def test_hanging_telegram_updater_stop_ends_inside_the_leash(monkeypatch):
    """Stop is 46.5 s in (30 s drain + the post-interrupt sweep): Telegram gets 0.5 s, not 2 x 5 s."""
    monkeypatch.delenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", raising=False)
    entered: list = []
    adapter = _telegram_with_hanging_updater_stop(monkeypatch, entered)
    runner = _runner_in_teardown({Platform.TELEGRAM: adapter})
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at = time.monotonic() - (LEASH_S - _POST_ADAPTER_TEARDOWN_RESERVE_S - 0.5)

    await asyncio.wait_for(GatewayRunner._stop_finalize_agents_and_adapters(runner, ctx), timeout=4.0)

    # Ended before the reserve the later phases need (+ one minimum step and scheduling slack).
    assert ctx.elapsed() < LEASH_S - _POST_ADAPTER_TEARDOWN_RESERVE_S + 0.5
    assert entered, "teardown never reached Updater.stop(): the test did not exercise the wedge"


@pytest.mark.asyncio
async def test_every_adapter_disconnect_is_capped_by_the_deadline():
    """Three wedged disconnects with 5 s configured bounds share the 0.3 s that is left."""
    runner = object.__new__(GatewayRunner)
    adapters = []
    for _ in range(3):
        a = MagicMock()
        a.cancel_background_tasks = AsyncMock(return_value=None)
        a.disconnect = AsyncMock(side_effect=_hang_forever)
        adapters.append(a)
    deadline = time.monotonic() + 0.3
    started = time.monotonic()
    for a in adapters:
        await runner._bounded_adapter_teardown(a, Platform.TELEGRAM, deadline=deadline)
    elapsed = time.monotonic() - started
    # 0.3 s of budget, then each later step gets the 0.1 s minimum: well under one configured 5 s step.
    assert elapsed < 1.5, elapsed
    for a in adapters:
        a.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_deadline_keeps_the_configured_bound(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", "0.2")
    runner = object.__new__(GatewayRunner)
    a = MagicMock()
    a.cancel_background_tasks = AsyncMock(return_value=None)
    a.disconnect = AsyncMock(side_effect=_hang_forever)
    started = time.monotonic()
    await runner._bounded_adapter_teardown(a, Platform.TELEGRAM)
    assert 0.15 < time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_spent_leash_still_spools_parked_followups(monkeypatch):
    """Prism 017b9dc9c459: leash already spent, a background handler that takes 300 ms to unwind on cancel.
    cancel_background_tasks() must still reach the pending sink, or the parked follow-up is lost."""
    monkeypatch.delenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", raising=False)
    adapter = _telegram_with_hanging_updater_stop(monkeypatch, [])

    async def _slow_unwind():
        try:
            await _hang_forever()
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            raise

    adapter._background_tasks.add(asyncio.ensure_future(_slow_unwind()))
    await asyncio.sleep(0)
    followup = MagicMock(name="followup")
    adapter._pending_messages["session-1"] = followup
    spooled: list = []

    async def _sink(a, seen=None):
        spooled.append(a._pending_messages.pop("session-1", None))
        return len(spooled)

    runner = object.__new__(GatewayRunner)
    runner._spool_one_adapter_pending = _sink
    await runner._bounded_adapter_teardown(adapter, Platform.TELEGRAM, deadline=time.monotonic() - 1.0)

    assert spooled == [followup]
