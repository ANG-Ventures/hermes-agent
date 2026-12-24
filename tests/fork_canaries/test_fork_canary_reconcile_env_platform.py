"""Fork canary: the platform reconcile keeps a plugin platform that only the profile's ``.env`` enables (t_63ca9507).

Home Assistant has no ``platforms:`` block on the fleet: ``HASS_TOKEN`` enables it through the plugin's
``is_connected`` (``env_is_connected``). A standalone gateway starts failing closed on unscoped secret reads once
its process hosts another profile's home (``activate_multi_profile_hosting``). The reconcile re-read the config
with no scope, ``is_connected`` raised, the raise read as "not configured", and the live adapter was stopped.

RED: in ``gateway/run_platform_reconcile.py`` ``_read_primary_platforms``, drop ``_process_env_secrets()``.
"""
import asyncio
import os

import pytest

from gateway.config import Platform

_NAME = "envhouse"
_TOKEN = "ENVHOUSE_TOKEN"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """``(home, runner, platform)``: a standalone gateway booted with the platform connected from env alone."""
    from agent import secret_scope
    from gateway.config import load_gateway_config
    from gateway.platform_registry import PlatformEntry, platform_registry
    from gateway.platforms._shared import env_is_connected, seed_extra_from_env
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.run import GatewayRunner
    from tui_gateway import launch_profile_policy

    class _Adapter(BasePlatformAdapter):
        def __init__(self, config):
            super().__init__(config=config, platform=Platform(_NAME))

        async def connect(self, *, is_reconnect=False):
            self._mark_connected()
            return True

        async def disconnect(self):
            self._mark_disconnected()

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=True, message_id="1")

        async def get_chat_info(self, chat_id):
            return {"name": chat_id, "type": "dm"}

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("gateway:\n  multiplex_profiles: false\n", encoding="utf-8")
    (home / ".env").write_text(f"{_TOKEN}=tok\nENVHOUSE_URL=http://127.0.0.1:9\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv(_TOKEN, "tok")  # as the boot's dotenv load leaves it
    monkeypatch.setenv("ENVHOUSE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(launch_profile_policy, "_snapshot", None)
    platform_registry.register(PlatformEntry(
        name=_NAME, label="Env House", adapter_factory=_Adapter, check_fn=lambda: True, source="plugin",
        is_connected=env_is_connected(_TOKEN),
        env_enablement_fn=lambda: seed_extra_from_env([("ENVHOUSE_URL", "url", None)])))
    try:
        runner = GatewayRunner(load_gateway_config())
        platform = Platform(_NAME)

        async def _boot():
            _aborted, _count, _skipped, pending = await runner._start_prefilter_platforms()
            await runner._start_aggregate_connect_results(await runner._start_connect_pending(pending) or [], [], [])
            await runner._note_boot_platform_signature()

        asyncio.run(_boot())
        runner._running = True
        assert platform in runner.adapters
        yield home, runner, platform
    finally:
        secret_scope.set_multiplex_active(False)
        platform_registry.unregister(_NAME)


def _edit_and_reconcile(home, runner, reason):
    with (home / "config.yaml").open("a", encoding="utf-8") as fh:
        fh.write(f"# edited before {reason}\n")
    before = runner._primary_platform_signature
    if reason == "startup":
        asyncio.run(runner._start_primary_platform_watch())
    else:
        asyncio.run(runner._reconcile_primary_platforms_if_changed())
    assert runner._primary_platform_signature != before, "the reconcile did not run"


@pytest.mark.parametrize("hosts_second_home", [False, True])
def test_env_enabled_platform_survives_startup_and_watcher_reconcile(gateway, hosts_second_home):
    from tui_gateway.launch_profile_policy import activate_multi_profile_hosting

    home, runner, platform = gateway
    if hosts_second_home:
        activate_multi_profile_hosting()
    adapter = runner.adapters[platform]
    for reason in ("startup", "watcher"):
        _edit_and_reconcile(home, runner, reason)
        assert runner.adapters.get(platform) is adapter, f"the {reason} reconcile stopped or rebuilt it"


def test_removing_the_token_still_stops_the_platform(gateway):
    """The launch env frozen at activation still holds the token; the reconcile must follow the ``.env``."""
    from tui_gateway.launch_profile_policy import activate_multi_profile_hosting

    home, runner, platform = gateway
    activate_multi_profile_hosting()
    (home / ".env").write_text("ENVHOUSE_URL=http://127.0.0.1:9\n", encoding="utf-8")
    _edit_and_reconcile(home, runner, "watcher")
    assert platform not in runner.adapters


@pytest.fixture
def interpolated_gateway(gateway, monkeypatch):
    """The gateway booted from ``ENVHOUSE_TOKEN=${ENVHOUSE_SOURCE}``: the launch published the expanded value."""
    from gateway.run_platform_reconcile import boot_platform_baseline

    home, runner, platform = gateway
    monkeypatch.setenv("ENVHOUSE_SOURCE", "tok")
    (home / ".env").write_text(f"{_TOKEN}=${{ENVHOUSE_SOURCE}}\nENVHOUSE_URL=http://127.0.0.1:9\n", encoding="utf-8")
    runner._boot_platform_baseline = boot_platform_baseline(home)
    asyncio.run(runner._note_boot_platform_signature())
    return home, runner, platform


def test_removing_an_interpolated_token_stops_the_platform(interpolated_gateway):
    home, runner, platform = interpolated_gateway
    (home / ".env").write_text("ENVHOUSE_URL=http://127.0.0.1:9\n", encoding="utf-8")
    _edit_and_reconcile(home, runner, "watcher")
    assert _TOKEN not in os.environ
    assert platform not in runner.adapters


def test_reconcile_keeps_the_expanded_value_of_an_interpolated_token(interpolated_gateway):
    home, runner, platform = interpolated_gateway
    adapter = runner.adapters[platform]
    _edit_and_reconcile(home, runner, "watcher")
    assert os.environ[_TOKEN] == "tok"
    assert runner.adapters.get(platform) is adapter


def test_removing_an_ignored_launch_only_line_keeps_the_launch_value(gateway, monkeypatch, tmp_path):
    """The loader never publishes a launch-only name, so its ``.env`` line is not the reconcile's to remove."""
    from gateway.run_platform_reconcile import boot_platform_baseline

    home, runner, _platform = gateway
    managed = str(tmp_path / "managed")
    monkeypatch.setenv("HERMES_MANAGED_DIR", managed)
    kept = (home / ".env").read_text(encoding="utf-8")
    (home / ".env").write_text(kept + "HERMES_MANAGED_DIR=${HERMES_MANAGED_DIR}\n", encoding="utf-8")
    runner._boot_platform_baseline = boot_platform_baseline(home)
    asyncio.run(runner._note_boot_platform_signature())
    (home / ".env").write_text(kept, encoding="utf-8")
    _edit_and_reconcile(home, runner, "watcher")
    assert os.environ.get("HERMES_MANAGED_DIR") == managed


def test_removing_a_hot_added_source_stops_the_platform(gateway, monkeypatch):
    """A source variable the reconcile itself published is not the environment's: once its line is gone,
    the token that expands it is gone too."""
    home, runner, platform = gateway
    monkeypatch.delenv("ENVHOUSE_SOURCE", raising=False)
    token = f"{_TOKEN}=${{ENVHOUSE_SOURCE}}\nENVHOUSE_URL=http://127.0.0.1:9\n"
    (home / ".env").write_text("ENVHOUSE_SOURCE=tok\n" + token, encoding="utf-8")
    _edit_and_reconcile(home, runner, "startup")
    assert os.environ[_TOKEN] == "tok" and platform in runner.adapters
    (home / ".env").write_text(token, encoding="utf-8")
    _edit_and_reconcile(home, runner, "watcher")
    assert "ENVHOUSE_SOURCE" not in os.environ
    assert not os.environ.get(_TOKEN)
    assert platform not in runner.adapters


@pytest.mark.parametrize("line_removed", [False, True])
def test_reconcile_leaves_an_administrator_managed_value_alone(gateway, monkeypatch, line_removed):
    """The managed ``.env`` won at launch; the profile's own line neither replaces nor removes its value."""
    from gateway.run_platform_reconcile import boot_platform_baseline
    from hermes_cli import env_loader

    home, runner, _platform = gateway
    kept = (home / ".env").read_text(encoding="utf-8")
    profile = "0" if line_removed else "1"
    monkeypatch.setenv("ENVHOUSE_ALLOW_ALL_USERS", "0")
    monkeypatch.setattr(env_loader, "_MANAGED_DOTENV_KEYS", {"ENVHOUSE_ALLOW_ALL_USERS"})
    (home / ".env").write_text(kept + f"ENVHOUSE_ALLOW_ALL_USERS={profile}\n", encoding="utf-8")
    runner._boot_platform_baseline = boot_platform_baseline(home)
    asyncio.run(runner._note_boot_platform_signature())
    if line_removed:
        (home / ".env").write_text(kept, encoding="utf-8")
    _edit_and_reconcile(home, runner, "watcher")
    assert os.environ.get("ENVHOUSE_ALLOW_ALL_USERS") == "0"
