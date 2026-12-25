"""A platform the profile does not configure is never reported ``unavailable``, whatever loaded its adapter.

An installed plugin platform the profile does not configure (Home Assistant) makes the watcher's start look for
a late plugin. That imports every bundled adapter and runs one reconcile, which then listed each of them whose
requirements are unmet (buzz first) as blocked. Owner reach read the gateway as deaf from its boot on.
"""
import asyncio
import types

import pytest

from gateway.owner_reach import _intake
from gateway.platform_registry import PlatformEntry, platform_registry

_LATE, _BLOCKED = "latechat", "blockedchat"
_IDS = {name: frozenset({"42"}) for name in ("webhook", "buzz", _BLOCKED)}


def _boot(home, monkeypatch, *, env=""):
    """A launch profile that configures only the webhook, up to and including the platform watcher's start."""
    from gateway.config import Platform, load_gateway_config
    from gateway.run import GatewayRunner

    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "gateway:\n  multiplex_profiles: false\nplatforms:\n  webhook:\n    enabled: true\n", encoding="utf-8")
    (home / ".env").write_text(env, encoding="utf-8")
    runner = GatewayRunner(load_gateway_config())
    runner._running = True
    runner._recover_primary_plugins = lambda _home: []
    runner.adapters[Platform.WEBHOOK] = types.SimpleNamespace(intake_age=0.0)

    async def _already_running(*_args, **_kwargs):
        """The webhook adapter above stands for the one boot connected."""

    runner._hot_start_primary_platforms = _already_running

    async def _start():
        await runner._note_boot_platform_signature()
        assert runner._plugin_platform_unknown_to_boot_config()  # what makes the start reconcile
        await runner._start_primary_platform_watch()

    asyncio.run(_start())
    return runner


@pytest.fixture
def plugins():
    """Two installed plugin platforms: one that could run, one whose dependency is missing."""
    for name, met in ((_LATE, True), (_BLOCKED, False)):
        platform_registry.register(PlatformEntry(
            name=name, label=name, adapter_factory=lambda cfg: None, check_fn=lambda met=met: met,
            is_connected=lambda cfg: False, source="plugin"))
    yield
    for name in (_LATE, _BLOCKED):
        platform_registry.unregister(name)


def test_adapters_loaded_without_being_configured_do_not_make_the_gateway_deaf(tmp_path, monkeypatch, plugins):
    runner = _boot(tmp_path / "home", monkeypatch)
    assert {"buzz", _BLOCKED} <= {entry.name for entry in platform_registry.loaded_entries()}
    assert runner._primary_platform_states() == {"webhook": "connected"}
    assert _intake(runner, _IDS) == ("", 0.0)


def test_a_configured_platform_whose_dependency_is_missing_still_reads_unavailable(tmp_path, monkeypatch, plugins):
    runner = _boot(tmp_path / "home", monkeypatch, env=f"{_BLOCKED.upper()}_TOKEN=x\n")
    assert runner._primary_platform_states() == {"webhook": "connected", _BLOCKED: "unavailable"}
    assert _intake(runner, _IDS) == (f"{_BLOCKED} is unavailable", 0.0)
