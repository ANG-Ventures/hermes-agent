"""A restart follow-up parked in a SECONDARY bot's slot replays through that bot (Prism efa8beb427b3).

Repro: Telegram is served only by ``team_b``'s bot; chat 999 is routed ``bot_profile: team_b`` →
``profile: default``. The spooled ``SessionSource.to_dict()`` records the runtime profile
(``default``), not the receiving bot, so the boot replay looked for the default profile's Telegram
adapter, found none, and the follow-up was never delivered. The spool record now carries the
receiving bot (``transport_profile``) and the loader re-pins it.

Real ``GatewayRunner`` spool + load + drain over a temp ``HERMES_HOME``; the oracle is the
receiving adapter's ``handle_message`` receipts.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.fork_ext import restart_followups as rf
from gateway.pairing import PairingStore
from gateway.platforms.base import BasePlatformAdapter, MessageEvent
from gateway.profile_routing import parse_profile_routes
from gateway.session_identity import identity_of, resolve_identity


class _Stub(BasePlatformAdapter):
    pass


_Stub.__abstractmethods__ = frozenset()


def _stub(runner, received):
    adapter = _Stub.__new__(_Stub)
    adapter.platform, adapter.gateway_runner = Platform.TELEGRAM, runner
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._pending_messages, adapter._active_sessions = {}, {}

    async def _handle(event):
        received.append((event.source.chat_id, event.text))

    adapter.handle_message = _handle
    return adapter


_ROUTES = [{"name": "b-to-default", "platform": "telegram", "profile": "default",
            "chat_id": "999", "bot_profile": "team_b"}]


def _runner(home, received):
    """One process: Telegram served ONLY by team_b's bot (the primary has no Telegram adapter)."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True, sessions_dir=home / "sessions")
    runner.config.platforms = {Platform.TELEGRAM: PlatformConfig(enabled=True, extra={})}
    runner.config.profile_routes = parse_profile_routes(list(_ROUTES))
    runner.pairing_store = PairingStore(profile="default")
    runner.pairing_stores = {}
    runner._primary_profile_name = "default"
    team_b = _stub(runner, received)
    team_b.set_owner_profile("team_b")
    runner.adapters = {}
    runner._profile_adapters = {"team_b": {Platform.TELEGRAM: team_b}}
    runner._startup_restore_queue = []
    return SimpleNamespace(runner=runner, team_b=team_b, received=received)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hh"
    (home / "profiles" / "team_b").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    served = [("default", home), ("team_b", home / "profiles" / "team_b")]
    with patch("hermes_cli.profiles.profiles_to_serve", return_value=served), \
            patch("hermes_cli.profiles.get_profile_dir",
                  side_effect=lambda n: home if n == "default" else home / "profiles" / n), \
            patch("hermes_cli.profiles.profile_exists", return_value=True):
        yield home


async def _park_and_spool(home):
    """Previous life: a follow-up for chat 999 sits in team_b's pending slot at shutdown."""
    before = _runner(home, [])
    source = before.team_b.build_source(chat_id="999", chat_type="dm", user_id="999")
    identity = resolve_identity(source, runner=before.runner, transport_profile="team_b")
    assert (identity.transport_profile, identity.runtime_profile) == ("team_b", "default")
    key = "agent:main:telegram:dm:999"
    before.team_b._pending_messages[key] = MessageEvent(text="follow-up for team_b", source=source)
    assert await before.runner._spool_one_adapter_pending(before.team_b) == 1
    assert before.team_b._pending_messages == {}
    files = sorted(rf.spool_dir().glob("*.json"))
    assert len(files) == 1
    return files[0]


@pytest.mark.asyncio
async def test_secondary_bot_followup_replays_through_that_bot(home):
    path = await _park_and_spool(home)
    record = json.loads(path.read_text())
    assert record["transport_profile"] == "team_b"
    assert record["source"].get("profile") == "default"  # the runtime profile, not the bot

    after = _runner(home, [])
    assert await after.runner._load_restart_followups() == 1
    source = after.runner._startup_restore_queue[0].source
    pinned = identity_of(source)
    assert pinned is not None and pinned.transport_profile == "team_b"
    assert after.runner._adapter_for_source(source) is after.team_b


@pytest.mark.asyncio
async def test_secondary_bot_followup_is_delivered(home):
    await _park_and_spool(home)
    received: list = []
    after = _runner(home, received)
    assert await after.runner._load_restart_followups() == 1
    try:
        await asyncio.wait_for(after.runner._drain_startup_restore_queue(), timeout=3)
    except asyncio.TimeoutError:
        pass  # an undeliverable replay retries "adapter unavailable" forever; the receipts decide
    assert received == [("999", "follow-up for team_b")]


@pytest.mark.asyncio
async def test_record_without_transport_profile_replays_as_before(home):
    """A record from a build before the field: nothing is pinned, the old chain decides."""
    path = await _park_and_spool(home)
    record = json.loads(path.read_text())
    record.pop("transport_profile", None)
    path.write_text(json.dumps(record))
    after = _runner(home, [])
    await after.runner._load_restart_followups()
    source = after.runner._startup_restore_queue[0].source
    assert identity_of(source) is None
    assert after.runner._adapter_for_source(source) is None  # as before: runtime profile's bot


@pytest.mark.asyncio
async def test_unverified_transport_profile_is_not_honoured(home):
    """The name picks the authorizing bot, so a record the spool key does not vouch for loses it."""
    path = await _park_and_spool(home)
    record = json.loads(path.read_text())
    record["mac"] = "0" * 64
    path.write_text(json.dumps(record))
    after = _runner(home, [])
    await after.runner._load_restart_followups()
    source = after.runner._startup_restore_queue[0].source
    assert identity_of(source) is None
