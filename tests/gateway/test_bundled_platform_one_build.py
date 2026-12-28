"""A running gateway never mixes files of two builds of one bundled platform plugin.

A bundled platform's package runs as ``hermes_plugins.platforms__<name>``, but its adapter imports its
siblings as ``plugins.platforms.<name>.<module>``. A forced re-discovery used to re-execute the first from
disk and keep the second from boot, so a deploy followed by any plugin enable ran the new adapter against
the old mixin (Matrix ``note_sync``, 2026-12-28).
"""
import asyncio
import importlib
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from gateway.config import Platform
from tests.gateway.test_platform_plugin_update_hot_swap import _boot, _reload

_NAME = "splitchat"

_ADAPTER = '''
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from plugins.platforms.splitchat.adapter_sync import SyncMixin


    class Adapter(SyncMixin, BasePlatformAdapter):
        async def connect(self, *, is_reconnect=False):
            self.synced = self.note_sync({args})
            self._mark_connected()
            return True

        async def disconnect(self):
            self._mark_disconnected()

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=True, message_id="1")

        async def get_chat_info(self, chat_id):
            return {{"name": chat_id, "type": "dm"}}


    def register(ctx):
        ctx.register_platform(
            name="splitchat", label="Split Chat", check_fn=lambda: True,
            adapter_factory=lambda cfg: Adapter(config=cfg, platform=Platform("splitchat")))
'''
_BUILDS = {  # what one build's adapter passes, and what the same build's mixin takes
    "v1": ("'data'", "data"),
    "v2": ("'data', True", "data, snapshot"),
}


def _deploy(bundled: Path, build: str) -> None:
    passed, taken = _BUILDS[build]
    plugin = bundled / "platforms" / _NAME
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.yaml").write_text(f"name: {_NAME}-platform\nkind: platform\nversion: 1.0.0\n", encoding="utf-8")
    (plugin / "__init__.py").write_text("from .adapter import register\n", encoding="utf-8")
    (plugin / "adapter.py").write_text(textwrap.dedent(_ADAPTER.format(args=passed)), encoding="utf-8")
    (plugin / "adapter_sync.py").write_text(
        f"class SyncMixin:\n    def note_sync(self, {taken}):\n        return {build!r}\n", encoding="utf-8")
    shutil.rmtree(plugin / "__pycache__", ignore_errors=True)


@pytest.fixture
def bundled(tmp_path, monkeypatch):
    import plugins.platforms
    from gateway import code_skew, run_plugin_rewire
    from gateway.platform_registry import platform_registry
    from hermes_cli import plugins as manager

    home, bundled = tmp_path / "home", tmp_path / "bundled"
    (home / "plugins" / "newcomer").mkdir(parents=True)
    (home / "plugins" / "newcomer" / "plugin.yaml").write_text("name: newcomer\nversion: '1.0'\n", encoding="utf-8")
    (home / "plugins" / "newcomer" / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    _configure(home, enabled="[]")
    _deploy(bundled, "v1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(plugins.platforms, "__path__", [*plugins.platforms.__path__, str(bundled / "platforms")])
    monkeypatch.setattr(run_plugin_rewire, "_reconcile_plugin_mcp_servers", lambda *_a: None)
    monkeypatch.setattr(code_skew, "_boot_fingerprint", "git:refs/heads/main:" + "a" * 40)
    monkeypatch.setattr(code_skew, "_fingerprint", lambda: "git:refs/heads/main:" + "a" * 40)
    importlib.invalidate_caches()
    manager._reset_plugin_managers_for_tests()
    manager.discover_plugins(force=True)
    try:
        yield bundled
    finally:
        manager._reset_plugin_managers_for_tests()
        platform_registry.unregister(_NAME)
        for name in [m for m in sys.modules if m.startswith(f"plugins.platforms.{_NAME}")]:
            del sys.modules[name]


def _configure(home: Path, enabled: str, platform_on: bool = True) -> None:
    platforms = f"platforms:\n  {_NAME}:\n    enabled: true\n" if platform_on else ""
    (home / "config.yaml").write_text(
        f"gateway:\n  multiplex_profiles: false\nplugins:\n  enabled: {enabled}\n{platforms}", encoding="utf-8")


def _move_checkout(monkeypatch) -> None:
    from gateway import code_skew
    monkeypatch.setattr(code_skew, "_fingerprint", lambda: "git:refs/heads/main:" + "b" * 40)


def test_a_plugin_enable_after_a_deploy_keeps_one_build_of_a_bundled_platform(bundled, tmp_path, monkeypatch):
    async def scenario():
        runner = await _boot(tmp_path / "home")
        assert runner.adapters[Platform(_NAME)].synced == "v1"
        _deploy(bundled, "v2")
        _move_checkout(monkeypatch)
        _configure(tmp_path / "home", enabled="[newcomer]")  # `hermes plugins enable newcomer`
        assert (await _reload(runner))["reloaded"] is True
        adapter = runner.adapters.get(Platform(_NAME))
        assert adapter is not None, "the platform went down: its adapter and its mixin are of two builds"
        # What a transport reconnect does with the registered factory.
        from gateway.platform_registry import platform_registry
        fresh = platform_registry.get(_NAME).adapter_factory(adapter.config)
        await fresh.connect(is_reconnect=True)
        return adapter.synced, fresh.synced

    assert asyncio.run(scenario()) == ("v1", "v1")


def test_a_deploy_alone_restarts_no_bundled_adapter(bundled, tmp_path, monkeypatch):
    async def scenario():
        runner = await _boot(tmp_path / "home")
        adapter = runner.adapters[Platform(_NAME)]
        _deploy(bundled, "v2")
        _move_checkout(monkeypatch)
        answer = await _reload(runner)
        assert answer["platforms_restarted"] == [], answer
        assert runner.adapters.get(Platform(_NAME)) is adapter and adapter.is_connected

    asyncio.run(scenario())


def _status(key: str = _NAME) -> str:
    from gateway.status import flush_runtime_status, read_runtime_status
    assert flush_runtime_status(timeout=10)
    return read_runtime_status()["platforms"][key]["error_message"]


@pytest.mark.parametrize("deployed", [False, True])
def test_a_bundled_platform_first_switched_on_after_a_deploy_waits_for_a_restart(
        bundled, tmp_path, monkeypatch, deployed):
    from hermes_cli.plugins import get_plugin_manager
    _configure(tmp_path / "home", enabled="[]", platform_on=False)

    async def scenario():
        runner = await _boot(tmp_path / "home")
        assert Platform(_NAME) not in runner.adapters
        assert f"hermes_plugins.platforms__{_NAME}" not in sys.modules
        if deployed:
            _deploy(bundled, "v2")
            _move_checkout(monkeypatch)
        _configure(tmp_path / "home", enabled="[]")
        await runner.reconcile_profile_platforms(None, reason="config")
        if deployed:
            statuses.append(_status())
            due = runner._failed_platforms[Platform(_NAME)]["next_retry"]
            await runner._reconnect_failed_platform(Platform(_NAME), due)  # the watcher's next retry
            statuses.append(_status())
        return runner.adapters.get(Platform(_NAME))

    statuses = []
    adapter = asyncio.run(scenario())
    loaded = get_plugin_manager()._plugins[f"platforms/{_NAME}"]
    if deployed:
        assert adapter is None
        assert all(s.startswith("restart the gateway") for s in statuses), statuses
        assert loaded.error.startswith(f"restart the gateway to load {_NAME}")
        assert statuses == [loaded.error] * 2
    else:
        assert adapter.synced == "v1" and not loaded.error


def test_a_load_that_failed_for_another_reason_keeps_the_generic_status(bundled, tmp_path):
    (bundled / "platforms" / _NAME / "adapter.py").write_text("raise ImportError('no such sdk')\n", encoding="utf-8")

    async def scenario():
        runner = await _boot(tmp_path / "home")
        assert Platform(_NAME) not in runner.adapters

    asyncio.run(scenario())
    assert _status() == (f"No adapter available for enabled {_NAME}; check the plugin, dependencies, and "
                         "credentials. Retrying in the background.")


def test_a_secondary_profile_refused_after_a_deploy_says_restart_from_its_first_status(bundled, tmp_path, monkeypatch):
    """Plugin managers are per profile: the launch profile, with the platform off, holds no failed load to read."""
    reviewer = tmp_path / "home" / "profiles" / "reviewer"
    reviewer.mkdir(parents=True)
    (reviewer / ".env").write_text("", encoding="utf-8")
    _configure(reviewer, enabled="[]")
    _configure(tmp_path / "home", enabled="[]", platform_on=False)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda _name: reviewer)

    async def scenario():
        runner = await _boot(tmp_path / "home")
        _deploy(bundled, "v2")
        _move_checkout(monkeypatch)
        monkeypatch.setattr(runner, "_schedule_secondary_profile_startup_reconnect", lambda *_a: None)
        await runner._start_one_profile_adapters("reviewer", reviewer, {})

    asyncio.run(scenario())
    assert _status(f"reviewer:{_NAME}").startswith(f"restart the gateway to load {_NAME}: ")
