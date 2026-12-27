"""A slow ``/skill`` catalog scan must not use up the Discord connect budget (t_f3f0981e).

connect() scanned every skill directory (``asyncio.to_thread(self._register_slash_commands)``) before
it started the client. In a busy gateway that scan took 60 s or more, so each reconnect hit the 30 s
connect timeout before login began, and Discord stayed down until the process was restarted.
"""
import threading
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run import GatewayRunner
from tests.gateway.test_discord_connect import FakeBot, discord_platform
from tests.waiting import async_wait_until
from plugins.platforms.discord.adapter import DiscordAdapter

SCAN = "hermes_cli.commands_platforms.discord_skill_commands_by_category"


@pytest.fixture(autouse=True)
def fake_discord(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT", "5")
    monkeypatch.setattr("gateway.status.acquire_scoped_lock", lambda scope, identity, metadata=None: (True, None))
    monkeypatch.setattr("gateway.status_scoped_locks.release_scoped_lock", lambda scope, identity: None)
    monkeypatch.setattr(discord_platform.Intents, "default", lambda: SimpleNamespace(
        message_content=False, dm_messages=False, guild_messages=False, members=False, voice_states=False))
    monkeypatch.setattr(discord_platform.commands, "Bot", lambda **kw: FakeBot(intents=kw["intents"]))


async def _connected_adapter() -> DiscordAdapter:
    """A new adapter, connected as the reconnect does it. Raises TimeoutError while connect() waits for the scan."""
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="test-token"))
    runner = object.__new__(GatewayRunner)
    assert await runner._connect_adapter_with_timeout(adapter, Platform.DISCORD, is_reconnect=True) is True
    return adapter


async def _wait_for_catalog(adapter: DiscordAdapter) -> None:
    await async_wait_until(lambda: "plan-trip" in getattr(adapter, "_skill_lookup", {}), what="the /skill catalog")


@pytest.mark.asyncio
async def test_connect_does_not_wait_for_the_skill_catalog_scan(monkeypatch):
    scan_may_finish = threading.Event()

    def slow_scan(reserved_names):
        scan_may_finish.wait(30)
        return {}, [("plan-trip", "Plan a trip", "/plan-trip")], 0

    monkeypatch.setattr(SCAN, slow_scan)
    try:
        adapter = await _connected_adapter()
        # /skill still gets its catalog once the scan ends.
        scan_may_finish.set()
        await _wait_for_catalog(adapter)
        await adapter.disconnect()
    finally:
        scan_may_finish.set()


@pytest.mark.asyncio
async def test_reconnects_never_run_two_catalog_scans_at_once(monkeypatch):
    """A running scan outlives its adapter (a thread cannot be cancelled). Later adapters wait for it,
    and one that is disconnected while it waits never scans."""
    first_started, scan_may_finish, lock = threading.Event(), threading.Event(), threading.Lock()
    running = peak = scans = 0

    def slow_scan(reserved_names):
        nonlocal running, peak, scans
        with lock:
            running, scans = running + 1, scans + 1
            peak = max(peak, running)
        first_started.set()
        scan_may_finish.wait(30)
        with lock:
            running -= 1
        return {}, [("plan-trip", "Plan a trip", "/plan-trip")], 0

    monkeypatch.setattr(SCAN, slow_scan)
    try:
        scanning = await _connected_adapter()
        await async_wait_until(first_started.is_set, what="the first scan")
        await scanning.disconnect()
        waiting = await _connected_adapter()
        await waiting.disconnect()
        last = await _connected_adapter()
        scan_may_finish.set()
        await _wait_for_catalog(last)
        await last.disconnect()
    finally:
        scan_may_finish.set()
    assert (peak, scans) == (1, 2)
