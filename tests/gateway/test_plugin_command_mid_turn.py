"""A plugin slash command registered with ``busy_policy="dispatch"`` runs while the chat's turn
does (a side thread beside the main turn), on both messaging busy paths; one registered without
it keeps main's behaviour (queued or read as a follow-up). The plugin loads through real discovery
from a temp ``HERMES_HOME``."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import hermes_yaml as yaml
import pytest

import gateway.run as gateway_run
import hermes_cli.plugins as plugins_mod
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.agent.test_redact_cards import VISA

_BODY = (
    "def register(ctx):\n"
    "    ctx.register_command('side-look', lambda raw: 'side: ' + raw, description='d', busy_policy='dispatch')\n"
    "    ctx.register_command('side_snake', lambda raw: 'snake: ' + raw, description='d', busy_policy='dispatch')\n"
    "    ctx.register_command('later', lambda raw: 'later: ' + raw, description='d')\n"
)
_REPLIES = {"side-look": "side: x", "side_snake": "snake: x"}  # the busy_policy="dispatch" commands


@pytest.fixture
def sidecar(monkeypatch):
    plugin_dir = Path(os.environ["HERMES_HOME"]) / "plugins" / "sidecar"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(yaml.safe_dump({"name": "sidecar"}), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_BODY, encoding="utf-8")
    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": ["sidecar"]}}), encoding="utf-8")
    monkeypatch.setattr(plugins_mod, "_plugin_manager", plugins_mod.PluginManager())
    plugins_mod.discover_plugins(force=True)


def _event(text: str) -> MessageEvent:
    return MessageEvent(text=text, source=SessionSource(
        platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="tester", chat_type="dm"))


@pytest.mark.asyncio
async def test_an_opted_in_plugin_command_runs_on_the_busy_fast_path(sidecar):
    """Telegram's underscored spelling included; the default command falls through untouched."""
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = None
    runner._hm_run_plugin_handler = AsyncMock(side_effect=lambda handler, event, source: handler("x"))
    opted, default = _event("/side_look x"), _event("/later x")
    assert await runner._hm_busy_slash_or_photo(opted, opted.source, "k") == (True, "side: x")
    assert await runner._hm_busy_slash_or_photo(default, default.source, "k") == (False, None)


def _busy_runner():
    """A runner whose busy handler passes its admission gates and queues plain follow-ups."""
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = None
    runner._draining = False
    runner._is_user_authorized_for_source = lambda source: True
    runner._admit_bot_message_for_source = lambda source: True
    runner._admit_bot_chain = lambda event: True
    runner._mute_drops = lambda event: False
    runner._effective_busy_input_mode = lambda source: "interrupt"
    runner._effective_busy_text_mode = lambda source: "queue"
    runner._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    runner._delivery_adapter_for = lambda source: object()
    runner._busy_skill_turn = AsyncMock(return_value=(False, None))
    runner._hm_run_plugin_handler = AsyncMock(side_effect=lambda handler, event, source: handler("x"))
    runner.replies = []
    runner._send_busy_reply = AsyncMock(side_effect=lambda event, adapter, text: runner.replies.append(text))
    return runner


def _routed_sidecar(monkeypatch) -> Path:
    """The home of profile ``routed``, which alone has the plugin."""
    routed = Path(os.environ["HERMES_HOME"]) / "profiles" / "routed"
    plugin_dir = routed / "plugins" / "sidecar"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(yaml.safe_dump({"name": "sidecar"}), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(_BODY, encoding="utf-8")
    (routed / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["sidecar"]}}), encoding="utf-8")
    monkeypatch.setattr(plugins_mod, "_plugin_manager", None)
    monkeypatch.setattr(plugins_mod, "_plugin_managers_by_home", {})
    return routed


@pytest.mark.asyncio
async def test_the_busy_handler_reads_the_routed_profiles_plugins(monkeypatch):
    """A shared bot routes the chat to profile ``routed``; only that profile has the opted-in command.
    The adapter's busy guard runs before routing (ambient profile: no such plugin), so the lookup
    belongs to the busy handler, which runs in the routed profile's scope."""
    from gateway.run import _async_profile_runtime_scope
    routed = _routed_sidecar(monkeypatch)
    runner = _busy_runner()
    assert await runner._handle_active_session_busy_message(_event("/side-look x"), "k") is False  # ambient: queued
    async with _async_profile_runtime_scope(routed):
        assert await runner._handle_active_session_busy_message(_event("/side-look x"), "k") is True
    assert runner.replies == ["side: x"]


@pytest.mark.asyncio
async def test_an_alias_of_the_routed_profiles_plugin_command_runs_mid_turn(monkeypatch):
    """The adapter's guard sees the launch profile's plugins, so the alias waited (t_72469414)."""
    from gateway.run import _async_profile_runtime_scope
    from gateway.session import build_session_key
    from tests.gateway.test_deferred_settings import _Adapter
    routed = _routed_sidecar(monkeypatch)
    runner = _busy_runner()
    runner.config = {"quick_commands": {"look": {"type": "alias", "target": "/side-look"}}}

    async def scoped(event, key):
        async with _async_profile_runtime_scope(routed):
            return await runner._handle_active_session_busy_message(event, key)

    adapter, event = _Adapter(), _event("/look x")
    adapter.gateway_runner = runner
    adapter.set_busy_session_handler(scoped)
    key = build_session_key(event.source)
    adapter._active_sessions[key] = asyncio.Event()
    await adapter._handle_message_while_active(event, key)
    assert runner.replies == ["side: x"]
    assert runner._session_state(key).conversation.deferred_settings == []


def _spellings(registered: str) -> set[str]:
    """What a user may type for *registered*: as registered, case-changed, ``_``/``-`` respelt."""
    swapped = registered.translate(str.maketrans("-_", "_-"))
    return {v for base in (registered, swapped) for v in (base, base.upper(), base.title())}


@pytest.mark.asyncio
async def test_every_spelling_idle_dispatch_runs_also_runs_mid_turn_gated_on_the_same_name(sidecar):
    """For each busy_policy="dispatch" command and each spelling the idle path runs, both busy paths run
    it too, and the access gate is asked about the same registered name idle asks about."""
    for registered, reply in _REPLIES.items():
        for typed in _spellings(registered):
            runner = _busy_runner()
            gated: list = []
            runner._check_slash_access = lambda source, name: gated.append(name)
            idle = _event(f"/{typed} x")
            handled, idle_reply, _cmd = await runner._hm_dispatch_plugin_command(idle, idle.source, idle.get_command())
            if not handled:
                continue  # a spelling idle dispatch refuses is not this property's
            assert idle_reply == reply, typed
            busy = _event(f"/{typed} x")
            assert await runner._hm_busy_slash_or_photo(busy, busy.source, "k") == (True, reply), typed
            assert await runner._handle_active_session_busy_message(_event(f"/{typed} x"), "k") is True, typed
            assert runner.replies == [reply], typed
            assert gated == [registered] * 3, (typed, gated)


@pytest.mark.asyncio
async def test_a_quick_command_shadowing_a_dispatch_plugin_command_never_runs_mid_turn(sidecar):
    """Idle dispatch runs the quick command named ``side-look``, not the plugin's: mid-turn the same
    owner decides, and a quick command never dispatches beside the turn (it waits for the chat to be idle)."""
    runner = _busy_runner()
    runner.config = {"quick_commands": {"side-look": {"type": "exec", "command": "echo quick"}}}
    busy = _event("/side-look x")
    assert await runner._hm_busy_slash_or_photo(busy, busy.source, "k") == (False, None)
    assert await runner._handle_active_session_busy_message(_event("/side-look x"), "k") is True
    assert [e.text for e in runner._session_state("k").conversation.deferred_settings] == ["/side-look x"]
    runner._hm_run_plugin_handler.assert_not_called()


@pytest.mark.parametrize("target, runs", [("/side_look", True), ("/later", False), ("/mine", False)])
def test_an_alias_of_a_dispatch_plugin_command_becomes_it_mid_turn(sidecar, target, runs):
    """``/mine`` is a quick command itself: it waits, as it does when typed."""
    runner = _busy_runner()
    runner.config = {"quick_commands": {"look": {"type": "alias", "target": target},
                                        "mine": {"type": "exec", "command": "echo"}}}
    event = _event("/look x")
    runner.expand_busy_alias(event)
    assert event.text == (f"{target} x" if runs else "/look x")


@pytest.mark.asyncio
@pytest.mark.parametrize("masking", [True, False])
async def test_a_plugins_command_beside_a_running_turn_is_given_no_number(sidecar, masking):
    runner = _busy_runner()
    runner._hm_run_plugin_handler = AsyncMock(side_effect=lambda _handler, event, _source: event.get_command_args())
    config = Path(os.environ["HERMES_HOME"]) / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + yaml.safe_dump(
        {"security": {"mask_card_numbers_user_messages": masking}}), encoding="utf-8")
    assert await runner._handle_active_session_busy_message(_event(f"/side-look {VISA}"), "k") is True
    assert runner.replies == ["X" * 12 + VISA[-4:] if masking else VISA]
