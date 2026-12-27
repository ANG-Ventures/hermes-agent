"""The reconnect backfill must reach back to the moment Discord was LOST, not only to the shutdown.

Incident 2026-12-27: the adapter went fatal at 09:09:16 while the gateway process stayed up, the
reconnects failed, and the restart stamped ``shutdown_ts`` eight minutes later. The scan anchor
(``shutdown_ts`` - 300 s) was then newer than the messages sent just after the loss, so the sweep
found nothing. These tests drive the real fatal / disconnect / sweep methods on an injected clock and
read the ``after=`` anchor the sweep hands to ``channel.history``.
"""
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.platforms.discord import adapter as discord_adapter, restart_backfill_window
from tests.discord.test_restart_backfill import _build_adapter_with_store, _FakeAuthor, _FakeChannel

LOST = 1_800_000_000.0
MARGIN = 300.0
LOOKBACK = 900.0
CHANNEL_ID = 987654


class _Clock:
    """``time`` for the adapter modules, with a wall clock the test sets."""

    def __init__(self):
        self.now = LOST - 3600

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture()
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    clock = _Clock()
    monkeypatch.setattr(discord_adapter, "time", clock)
    monkeypatch.setattr(restart_backfill_window, "time", clock)
    return clock


def _new_adapter(tmp_path):
    """What a gateway restart and every in-process reconnect attempt do: build a new adapter from disk."""
    adapter, _store, _db = _build_adapter_with_store(tmp_path)
    return adapter


async def _lose(adapter, clock, at):
    """The health probe's fatal at ``at``, then the runner's teardown of the lost adapter."""
    clock.now = at
    adapter._set_fatal_error("discord_websocket_health_stale", "latency_exceeded", retryable=True)
    clock.now = at + 1
    await adapter.disconnect()


async def _failed_attempt(tmp_path, clock, at):
    adapter = _new_adapter(tmp_path)
    clock.now = at
    adapter._set_fatal_error("discord_connect_timeout", "not ready", retryable=True)
    await adapter.disconnect()


async def _sweep(adapter, clock, at):
    """Run the on_ready sweep at ``at``; return the scan anchor as an epoch."""
    clock.now = at
    channel = _FakeChannel(CHANNEL_ID, [])
    adapter._client = SimpleNamespace(
        user=_FakeAuthor(99999, "bot", bot=True),
        get_channel=lambda _id: channel,
        fetch_channel=AsyncMock(return_value=channel),
    )
    adapter._disconnecting = False
    await adapter._backfill_missed_messages()
    [call] = channel.history_calls
    anchor = ((call["after"].id >> 22) + 1420070400000) / 1000.0
    print(f"anchor = LOST{anchor - LOST:+.0f}s")
    return anchor


@pytest.mark.asyncio
async def test_message_after_the_loss_is_scanned_when_the_process_stops_minutes_later(clock, tmp_path):
    """(a) lost at T, shutdown at T+8 min, message at T+40 s."""
    adapter = _new_adapter(tmp_path)
    clock.now = LOST - 60
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=clock.now)
    await _lose(adapter, clock, LOST)
    await _failed_attempt(tmp_path, clock, LOST + 480)

    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 505)

    assert anchor < LOST + 40
    assert anchor == pytest.approx(LOST - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_message_after_the_loss_is_scanned_on_an_in_process_reconnect(clock, tmp_path):
    """(b) 5 min outage, the adapter keeps running and nothing re-stamps ``shutdown_ts``."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.flush(shutdown_ts=LOST - 30)  # the restart just before this outage
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)
    clock.now = LOST
    adapter._set_fatal_error("discord_websocket_health_stale", "latency_exceeded", retryable=True)

    anchor = await _sweep(adapter, clock, LOST + 300)

    assert anchor < LOST + 40
    assert anchor == pytest.approx(LOST - 30 - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_message_after_the_loss_is_scanned_when_in_process_reconnects_keep_failing(clock, tmp_path):
    """(b) with the runner's retries: every failed attempt's teardown re-stamps ``shutdown_ts``."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)
    await _lose(adapter, clock, LOST)
    for failed_at in (60, 180, 390):
        await _failed_attempt(tmp_path, clock, LOST + failed_at)

    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 400)

    assert anchor < LOST + 40
    assert anchor == pytest.approx(LOST - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_normal_short_restart_still_anchors_at_the_shutdown(clock, tmp_path):
    """(c) connected until the shutdown: the tight window is unchanged."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)
    clock.now = LOST
    await adapter.disconnect()

    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 25)

    assert anchor == pytest.approx(LOST - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_failed_connects_after_a_clean_shutdown_do_not_move_the_window(clock, tmp_path):
    """Each failed attempt's teardown re-stamps ``shutdown_ts``; the outage still began at the shutdown."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)
    clock.now = LOST
    await adapter.disconnect()
    await _failed_attempt(tmp_path, clock, LOST + 400)

    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 420)

    assert anchor == pytest.approx(LOST - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_a_completed_sweep_ends_the_outage(clock, tmp_path):
    """A later restart must not reach back to an outage that was already swept."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)
    await _lose(adapter, clock, LOST)
    adapter = _new_adapter(tmp_path)
    await _sweep(adapter, clock, LOST + 60)

    clock.now = LOST + 600
    await adapter.disconnect()
    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 620)

    assert anchor == pytest.approx(LOST + 600 - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_a_loss_during_the_sweep_keeps_the_outage_open(clock, tmp_path):
    """The connection drops again mid-sweep: that sweep must not erase the new loss."""
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST - 5)

    async def _drop_while_scanning(_id):
        await _lose(adapter, clock, LOST)
        return _FakeChannel(CHANNEL_ID, [])

    clock.now = LOST - 1
    adapter._client = SimpleNamespace(
        user=_FakeAuthor(99999, "bot", bot=True), get_channel=lambda _id: None,
        fetch_channel=_drop_while_scanning, close=AsyncMock())
    await adapter._backfill_missed_messages()
    assert adapter._restart_recovery._writer.wait_idle()
    await _failed_attempt(tmp_path, clock, LOST + 480)

    anchor = await _sweep(_new_adapter(tmp_path), clock, LOST + 505)

    assert anchor == pytest.approx(LOST - MARGIN, abs=1)


@pytest.mark.asyncio
async def test_outage_longer_than_the_lookback_warns_once_with_the_uncovered_span(clock, tmp_path, caplog):
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery.mark_channel_active(CHANNEL_ID, now=LOST + 1000)
    await _lose(adapter, clock, LOST)
    adapter = _new_adapter(tmp_path)

    with caplog.at_level(logging.WARNING, logger=restart_backfill_window.logger.name):
        anchor = await _sweep(adapter, clock, LOST + 1200)
        await _sweep(adapter, clock, LOST + 1260)

    assert anchor == pytest.approx(LOST + 1200 - LOOKBACK, abs=1), "the lookback floor still bounds the scan"
    [line] = [r.getMessage() for r in caplog.records if "PHASE=restart_backfill_uncovered" in r.getMessage()]
    assert "uncovered_s=300" in line
    assert str(CHANNEL_ID) not in line


def test_a_malformed_loss_time_on_disk_is_ignored(clock, tmp_path):
    state = tmp_path / "gateway" / "discord_restart_recovery.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"active_channels": {"1": 5.0}, "shutdown_ts": 6.0, "connection_lost_ts": "soon"}))

    recovery = discord_adapter._DiscordRestartRecoveryState()

    assert recovery.shutdown_ts == 6.0
    assert recovery.recent_channels(10, now=6.0) == ["1"]


@pytest.mark.asyncio
async def test_a_broken_recovery_state_does_not_stop_fatal_handling_or_teardown(clock, tmp_path):
    adapter = _new_adapter(tmp_path)
    adapter._restart_recovery = None
    client = SimpleNamespace(close=AsyncMock())
    adapter._client = client

    await _lose(adapter, clock, LOST)

    assert adapter.fatal_error_code == "discord_websocket_health_stale"
    client.close.assert_awaited_once()
