"""A restart behind a quiet drain is quiet on both ends: no "shutting down", no "Gateway online".

``suppress_notification=true`` on the drain marker withheld the goodbye, but every restart path still
stamped ``.restart_pending.json``, so the next boot greeted home chats that were never told anything.
Each case runs the real ``stop()``, the real restart writer and the real boot replay over one home.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway import drain_control
from gateway import run as gateway_run
from gateway.config import HomeChannel, Platform, PlatformConfig
from gateway.restart_notice import planned_restart_marker_path, write_planned_restart_marker
from hermes_cli import gateway as gateway_cli
from hermes_cli import gateway_windows
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner

HOME_CHAT = "home-42"
ONLINE = "Gateway online"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    return tmp_path


def _runner():
    runner, adapter = make_restart_runner()
    runner.config.platforms[Platform.TELEGRAM].home_channel = HomeChannel(
        platform=Platform.TELEGRAM, chat_id=HOME_CHAT, name="Family")
    runner._restart_drain_timeout = 0.05
    return runner, adapter


def _run_task_in_home_chat(runner) -> None:
    agent = MagicMock()
    agent.interrupt.side_effect = lambda *a, **k: runner._running_agents.clear()
    runner._running_agents = {f"agent:main:telegram:dm:{HOME_CHAT}": agent}


async def _stop(runner, **kwargs) -> None:
    runner.adapters = dict(runner.adapters)
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop(**kwargs)


async def _restart_all(runner, home, monkeypatch) -> None:
    """``hermes gateway restart --all``: SIGTERM stops the host, then the CLI owes the notice."""
    await _stop(runner)
    monkeypatch.setattr(gateway_cli, "_stop_installed_service", lambda system: False)
    monkeypatch.setattr(gateway_cli, "_stop_host_multiplexer", lambda owner: 1)
    monkeypatch.setattr(gateway_cli, "_print_unfolded_gateway_note", lambda owner: None)
    monkeypatch.setattr(gateway_cli, "_wait_for_gateway_exit", lambda **kw: None)
    monkeypatch.setattr(gateway_cli, "_wait_for_api_server_port_free", lambda: None)
    monkeypatch.setattr(gateway_cli, "_discard_dead_host_record", lambda: None)
    monkeypatch.setattr(gateway_cli, "_forget_host_gateway_probe", lambda: None)
    monkeypatch.setattr(gateway_cli, "_installed_service_kind_for", lambda windows: "systemd")
    monkeypatch.setattr(gateway_cli, "_service_call", lambda kind, verb, system: None)
    owner = SimpleNamespace(pid=4242, profiles=["default"], home=home, describe=lambda: "host")
    monkeypatch.setattr(gateway_cli, "_host_multiplexer_for_all_verb", lambda: owner)
    monkeypatch.setattr(gateway_cli, "_host_multiplexer_is_ours", lambda o: True)
    gateway_cli._restart_all(system=False)


async def _windows_restart(runner, home, monkeypatch) -> None:
    """``hermes gateway restart`` on Windows: stop, then its marker writer, then start."""
    await _stop(runner)
    gateway_windows._mark_planned_restart()


async def _in_band_restart(runner, home, monkeypatch) -> None:
    """SIGUSR1 / pause-for-update: the gateway stamps the marker itself."""
    await _stop(runner, restart=True, service_restart=True)


async def _boot_online_notices(monkeypatch) -> int:
    """The next process's boot replay; returns how many "Gateway online" the home chat got."""
    runner, adapter = _runner()
    await runner._replay_pending_planned_restart_notification()
    return sum(1 for chat, text, _meta in adapter.sent_calls if chat == HOME_CHAT and ONLINE in text)


RESTARTS = pytest.mark.parametrize(
    "restart", [_restart_all, _windows_restart, _in_band_restart], ids=["restart-all", "windows-cli", "in-band"])


@RESTARTS
@pytest.mark.asyncio
async def test_quiet_drain_restart_sends_no_online_notice(home, monkeypatch, restart):
    drain_control.write_drain_request(principal="nas", suppress_notification=True)
    runner, adapter = _runner()

    await restart(runner, home, monkeypatch)

    assert [chat for chat, *_ in adapter.sent_calls if chat == HOME_CHAT] == []
    assert await _boot_online_notices(monkeypatch) == 0


@RESTARTS
@pytest.mark.parametrize("drain", [None, False], ids=["no-drain", "drain-not-quiet"])
@pytest.mark.asyncio
async def test_restart_without_a_quiet_drain_still_says_online(home, monkeypatch, restart, drain):
    if drain is not None:
        drain_control.write_drain_request(principal="nas", suppress_notification=drain)
    runner, adapter = _runner()

    await restart(runner, home, monkeypatch)

    assert len([chat for chat, *_ in adapter.sent_calls if chat == HOME_CHAT]) == 1
    assert await _boot_online_notices(monkeypatch) == 1


@RESTARTS
@pytest.mark.asyncio
async def test_home_chat_told_by_its_running_task_is_still_owed_online(home, monkeypatch, restart):
    """A quiet drain keeps the per-session notice, so a home chat that got one is owed the answer."""
    drain_control.write_drain_request(principal="nas", suppress_notification=True)
    runner, adapter = _runner()
    _run_task_in_home_chat(runner)

    await restart(runner, home, monkeypatch)

    assert len([chat for chat, *_ in adapter.sent_calls if chat == HOME_CHAT]) == 1
    assert await _boot_online_notices(monkeypatch) == 1


def _add_idle_home(runner):
    """A second home chat, on its own platform and adapter, with no task running in it."""
    adapter = RestartTestAdapter()
    adapter.platform = Platform.DISCORD
    runner.config.platforms[Platform.DISCORD] = PlatformConfig(
        enabled=True, token="***",
        home_channel=HomeChannel(platform=Platform.DISCORD, chat_id="idle-home", name="Idle"))
    runner.adapters = {**runner.adapters, Platform.DISCORD: adapter}
    return adapter


@RESTARTS
@pytest.mark.parametrize("quiet", [True, False], ids=["quiet", "not-quiet"])
@pytest.mark.asyncio
async def test_only_the_home_chat_that_was_told_is_owed_online(home, monkeypatch, restart, quiet):
    """One busy home must not make a quiet restart noisy in the homes it told nothing."""
    drain_control.write_drain_request(principal="nas", suppress_notification=quiet)
    runner, _adapter = _runner()
    idle_stop = _add_idle_home(runner)
    _run_task_in_home_chat(runner)

    await restart(runner, home, monkeypatch)

    booted, busy_boot = _runner()
    idle_boot = _add_idle_home(booted)
    await booted._replay_pending_planned_restart_notification()

    assert len(idle_stop.sent) == (0 if quiet else 1)
    assert [text for text in idle_boot.sent if ONLINE in text] == idle_boot.sent
    assert len(idle_boot.sent) == (0 if quiet else 1)
    assert len([text for text in busy_boot.sent if ONLINE in text]) == 1
    assert not planned_restart_marker_path().exists()


@pytest.mark.asyncio
async def test_quiet_stop_drops_a_marker_stamped_before_the_drain(home, monkeypatch):
    write_planned_restart_marker()
    assert planned_restart_marker_path().exists()
    drain_control.write_drain_request(principal="nas", suppress_notification=True)
    runner, _adapter = _runner()

    await _stop(runner)

    assert await _boot_online_notices(monkeypatch) == 0


def test_unreadable_drain_marker_keeps_the_online_notice(home):
    """Undecodable bytes raise out of the drain check: fail toward the louder behaviour."""
    drain_control.drain_request_path().write_bytes(b"\xff\xfe\xff")

    write_planned_restart_marker()

    assert planned_restart_marker_path().exists()
