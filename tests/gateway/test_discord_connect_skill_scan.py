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


@pytest.mark.asyncio
async def test_connect_does_not_wait_for_the_skill_catalog_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT", "5")
    monkeypatch.setattr("gateway.status.acquire_scoped_lock", lambda scope, identity, metadata=None: (True, None))
    monkeypatch.setattr("gateway.status_scoped_locks.release_scoped_lock", lambda scope, identity: None)
    monkeypatch.setattr(discord_platform.Intents, "default", lambda: SimpleNamespace(
        message_content=False, dm_messages=False, guild_messages=False, members=False, voice_states=False))
    monkeypatch.setattr(discord_platform.commands, "Bot", lambda **kw: FakeBot(intents=kw["intents"]))

    scan_may_finish = threading.Event()

    def slow_scan(reserved_names):
        scan_may_finish.wait(30)
        return {}, [("plan-trip", "Plan a trip", "/plan-trip")], 0

    monkeypatch.setattr("hermes_cli.commands_platforms.discord_skill_commands_by_category", slow_scan)

    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="test-token"))
    runner = object.__new__(GatewayRunner)
    try:
        # Raises TimeoutError while connect() still waits for the scan.
        assert await runner._connect_adapter_with_timeout(adapter, Platform.DISCORD, is_reconnect=True) is True
        # /skill still gets its catalog once the scan ends.
        scan_may_finish.set()
        await async_wait_until(lambda: "plan-trip" in getattr(adapter, "_skill_lookup", {}), what="the /skill catalog")
    finally:
        scan_may_finish.set()
        await adapter.disconnect()
