"""``gateway.chat_queue_in_process``: who holds a chat message that arrives while a turn runs.

Upstream v0.23 starts a session authority on every boot and its durable queue takes every plain busy message
before the fork's busy handler sees it, with no error. The fork's /queue verbs, /stop hold, steer placement,
person-first order and restart spool act on the in-process queue, so chats stay on it unless a profile sets
the key to false (operator ruling, parity slice 2). The same switch keeps the chat handlers installed while
the gateway drains: a message sent then is spooled and answered after the restart, not dropped.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.drain_notice import kept
from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_runtime import drain_gateway_runtime
from gateway.session import build_session_key
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner, make_restart_source
from tests.waiting import async_wait_until


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


@pytest.mark.parametrize("config, expected", [
    ({}, True), ({"gateway": {}}, True), ({"gateway": {"chat_queue_in_process": None}}, True),
    ({"gateway": {"chat_queue_in_process": True}}, True), ({"gateway": {"chat_queue_in_process": False}}, False),
])
def test_only_an_explicit_false_leaves_the_in_process_queue(monkeypatch, config, expected):
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda *a, **k: config)
    assert GatewayRunner._load_chat_queue_in_process() is expected


def _busy_runner(monkeypatch, *, in_process):
    """A runner with a live session authority and one running turn, on the real adapter path."""
    runner, adapter = make_restart_runner(RestartTestAdapter())
    adapter.set_message_handler(runner._handle_message)
    runner.session_authority = SimpleNamespace(hosted_room_service=None)
    runner.chat_queue_in_process = in_process
    runner._busy_input_mode = "queue"
    source = make_restart_source(chat_id="4242")
    key = build_session_key(source)
    adapter._active_sessions[key] = asyncio.Event()
    seen = {"busy": [], "authority": []}
    real_busy = runner._handle_active_session_busy_message

    async def _busy(event, session_key, *a, **k):
        seen["busy"].append(event.text)
        return await real_busy(event, session_key, *a, **k)

    async def _burst(_adapter, event, _session_key):
        seen["authority"].append(event.text)

    adapter.set_busy_session_handler(_busy)
    monkeypatch.setattr("gateway.session_ingress_burst.dispatch_busy_burst", _burst)
    return runner, adapter, source, key, seen


def _text(source, text, message_id):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=message_id)


@pytest.mark.asyncio
async def test_a_message_during_a_turn_reaches_the_forks_busy_handler(home, monkeypatch):
    runner, adapter, source, _key, seen = _busy_runner(monkeypatch, in_process=True)
    await adapter.handle_message(_text(source, "while you work", "m1"))
    assert seen == {"busy": ["while you work"], "authority": []}


@pytest.mark.asyncio
async def test_switched_off_the_session_authority_takes_it(home, monkeypatch):
    _runner, adapter, source, _key, seen = _busy_runner(monkeypatch, in_process=False)
    await adapter.handle_message(_text(source, "while you work", "m1"))
    assert seen == {"busy": [], "authority": ["while you work"]}


@pytest.mark.asyncio
async def test_a_message_after_shutdown_began_is_spooled_once_for_the_next_boot(home, monkeypatch):
    runner, adapter, source, _key, _seen = _busy_runner(monkeypatch, in_process=True)
    api = RestartTestAdapter()
    api.set_message_handler(runner._handle_message)
    runner.adapters[Platform.API_SERVER] = api
    runner.session_runtime_descriptor = {}
    runner._restart_requested = True

    await drain_gateway_runtime(runner)
    assert api._message_handler is None  # sessions of the authority stop taking input
    await adapter.handle_message(_text(source, "sent during the restart", "m2"))
    await runner._spool_adapter_pending_for_restart()

    records, _stale = rf.take_followups()
    assert [r["text"] for r in records] == ["sent during the restart"]
    assert records[0]["source"]["chat_id"] == "4242"

    # The next boot answers it, once: a second replay finds nothing.
    booted, new_adapter = make_restart_runner(RestartTestAdapter())
    answered = []

    async def _turn(event):
        answered.append(event.text)

    new_adapter.set_message_handler(_turn)
    for _ in range(2):
        await booted._load_restart_followups()
        await asyncio.wait_for(booted._drain_startup_restore_queue(), timeout=5)
        while pending := [t for t in new_adapter._background_tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)
    await async_wait_until(lambda: not kept(booted).in_work, what="the end of the answered message")
    assert answered == ["sent during the restart"]
    assert rf.take_followups()[0] == []


@pytest.mark.asyncio
async def test_switched_off_the_drain_withdraws_every_handler(home, monkeypatch):
    runner, adapter, *_ = _busy_runner(monkeypatch, in_process=False)
    runner.session_runtime_descriptor = {}
    await drain_gateway_runtime(runner)
    assert adapter._message_handler is None


@pytest.mark.asyncio
async def test_a_plugin_origin_injection_reaches_the_chat_on_the_in_process_queue(home, monkeypatch):
    """The durable FIFO's "no human message admitted yet" refusal is not for a chat it does not own: such
    a chat never holds an admission, so every ``inject_message(origin=...)`` would be refused."""
    from gateway.run_plugin_injection import GatewayPluginInjectionMixin as P

    runner, adapter, source, key, _seen = _busy_runner(monkeypatch, in_process=True)
    runner._running = True
    monkeypatch.setattr("gateway.session_authorities.active_authority", lambda _r: runner.session_authority)
    monkeypatch.setattr("gateway.session_authorities.authority_for_home", lambda _r, _h: runner.session_authority)
    runner._delivery_adapter_for = lambda _source: adapter
    runner._plugin_injection_authorized = lambda *a, **k: True
    got = []

    async def handle(event):
        got.append((event.text, event.wake_kind, event.metadata["gateway_session_key"]))
    monkeypatch.setattr(adapter, "handle_message", handle)

    assert P._plugin_origin_admissible(runner, source, plugin_home=home, plugin_id="desk") is True
    assert await P._dispatch_plugin_origin_injection(runner, source=source, content="reminder", plugin_id="desk")
    assert got == [("reminder", "plugin", key)]
