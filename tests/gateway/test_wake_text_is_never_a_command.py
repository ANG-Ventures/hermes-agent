"""A wake's text is a prompt, never a gateway command, whatever it starts with (t_11ed88d7).

Two wakes sent through the control socket (hermes-home scripts/lib/gateway_wake.py) had titles starting
"/boomerang ..." and "/model ...": the receiving gateway ran the first as /boomerang. deliver_wake built its
MessageEvent with allow_gateway_control left at its default True, and MessageEvent.is_command() reads that
flag. These tests drive the real deliver_wake -> BasePlatformAdapter.handle_message -> GatewayRunner path,
idle and busy, with only the leaves stubbed: the turn runner and the command handlers.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionEntry, SessionSource, build_session_key
from gateway.wake import deliver_wake

WAKES = ("/new", "/model x", "/stop")


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.sent = []

    @property
    def name(self):
        return "telegram"

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        pass

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return SendResult(success=True)

    async def get_chat_info(self, chat_id):
        return {"id": chat_id, "type": "private"}


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="tester", chat_type="dm")


def _rig(monkeypatch):
    """A GatewayRunner wired to a real adapter. Leaves only: the turn and every command handler record."""
    import gateway.run as gateway_run
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    adapter = _Adapter()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._draining = False
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), emit_collect=AsyncMock(return_value=[]), loaded_hooks=False)
    entry = SessionEntry(session_key=build_session_key(_source()), session_id="sess-1", created_at=datetime.now(),
                         updated_at=datetime.now(), platform=Platform.TELEGRAM, chat_type="dm")
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = entry
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner.session_store.lookup_by_session_key.return_value = entry   # not /stop-paused
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._pending_approvals = {}
    runner._session_db = None
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._show_reasoning = False
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_a, **_k: False
    runner._send_voice_reply = AsyncMock()
    runner._capture_gateway_honcho_if_configured = lambda *a, **k: None
    runner._emit_gateway_run_progress = AsyncMock()
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})

    commands = []

    def _leaf(name):
        async def _handler(*_a, **_k):
            commands.append(name)
            return f"handled:{name}"
        return _handler
    plain, idle = runner._gateway_plain_command_handlers(), runner._gateway_idle_command_handlers()
    runner._gateway_plain_command_handlers = lambda: {k: _leaf(k) for k in plain}
    runner._gateway_idle_command_handlers = lambda: {k: _leaf(k) for k in idle}
    for name in ("new", "start", "undo", "egress"):   # canonical handlers that reply (no rewrite)
        async def _replies(*_a, _n=name, **_k):
            commands.append(_n)
            return True, f"handled:{_n}"
        setattr(runner, f"_hm_cmd_{name}", _replies)
    runner._hm_bundle_slash_rewrite = lambda *a, **k: False

    turns = []

    async def _turn(event, *_a, **_k):
        turns.append(event.text)
        return "TURN"
    runner._handle_message_with_agent = _turn
    adapter.set_message_handler(runner._handle_message)
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
    key = adapter._event_session_key(MessageEvent(text="", message_type=MessageType.TEXT, source=_source()))
    return SimpleNamespace(runner=runner, adapter=adapter, key=key, turns=turns, commands=commands)


async def _settle(adapter):
    for _ in range(50):
        pending = [t for t in adapter._background_tasks if not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", WAKES)
async def test_idle_wake_starting_with_a_slash_starts_a_turn_with_its_text(monkeypatch, text):
    rig = _rig(monkeypatch)
    await deliver_wake(rig.adapter, text=text, source=_source(), wake_kind="watcher")
    await _settle(rig.adapter)
    assert rig.commands == [], rig.commands
    assert rig.turns == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", WAKES)
async def test_busy_wake_starting_with_a_slash_is_queued_and_runs_as_a_turn(monkeypatch, text):
    rig = _rig(monkeypatch)
    rig.adapter._active_sessions[rig.key] = asyncio.Event()      # a turn is running
    await deliver_wake(rig.adapter, text=text, source=_source(), wake_kind="watcher")
    await _settle(rig.adapter)
    assert rig.commands == [], rig.commands
    assert not rig.adapter._active_sessions[rig.key].is_set(), "a wake must not interrupt the running turn"
    queued = rig.adapter._pending_messages.get(rig.key)
    assert queued is not None and queued.text == text and queued.internal
    assert queued.get_command() is None
    # The running turn ends; the queued wake is dispatched as the next turn.
    del rig.adapter._active_sessions[rig.key]
    rig.adapter._pending_messages.pop(rig.key)
    await rig.runner._handle_message(queued)
    assert rig.commands == [], rig.commands
    assert rig.turns == [text]


async def _drain(rig):
    """The running turn ends: production's drain pops the slot (_run_agent_drain_pending)."""
    return await rig.runner._run_agent_drain_pending({"final_response": "x"}, rig.adapter, _source(), rig.key)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", WAKES + ("/boomerang t",))
async def test_busy_wake_starting_with_a_slash_survives_the_real_drain_as_its_text(monkeypatch, text):
    """F182: the drain's safety net discarded any pending text whose first word is a command, so a busy
    slash wake was neither a command nor a prompt. It runs once, as its text."""
    rig = _rig(monkeypatch)
    rig.adapter._active_sessions[rig.key] = asyncio.Event()
    await deliver_wake(rig.adapter, text=text, source=_source(), wake_kind="watcher")
    pending_event, pending = await _drain(rig)
    assert pending == text and pending_event is not None and pending_event.text == text
    assert pending_event.internal and pending_event.get_command() is None
    assert rig.commands == []
    assert await _drain(rig) == (None, None), "the wake runs once"


@pytest.mark.asyncio
async def test_a_persons_queued_slash_command_is_still_discarded_at_the_drain(monkeypatch):
    rig = _rig(monkeypatch)
    rig.adapter._pending_messages[rig.key] = MessageEvent(text="/model x", message_type=MessageType.TEXT,
                                                          source=_source(), message_id="m2")
    assert await _drain(rig) == (None, None)
    assert rig.commands == [] and rig.turns == []


@pytest.mark.asyncio
async def test_a_kanban_owner_wake_with_slash_text_runs_as_a_prompt_at_the_drain(monkeypatch):
    """kanban_owner_wake already builds its event with allow_gateway_control=False; main discarded its text
    at the drain when it began with a command word. It is a wake: its text runs."""
    from gateway.wake_kind import KANBAN
    rig = _rig(monkeypatch)
    ev = MessageEvent(text="/new card t_x is ready", message_type=MessageType.TEXT, source=_source(),
                      internal=True, allow_gateway_control=False, wake_kind=KANBAN,
                      metadata={"kanban_owner_wake": True})
    rig.adapter._pending_messages[rig.key] = ev
    pending_event, pending = await _drain(rig)
    assert pending_event is ev and pending == ev.text and rig.commands == []


@pytest.mark.asyncio
async def test_busy_identityless_wake_is_still_admitted(monkeypatch):
    """The busy path admits a gateway wake without external-user auth (test_busy_wake_admission); a wake
    that may not control the gateway keeps that admission."""
    rig = _rig(monkeypatch)
    rig.runner._is_user_authorized = lambda _source: False
    rig.adapter._active_sessions[rig.key] = asyncio.Event()
    src = SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm")
    await deliver_wake(rig.adapter, text="/new", source=src, wake_kind="watcher")
    queued = rig.adapter._pending_messages.get(rig.key) or rig.runner._overflow_queue(rig.key)[0]
    assert queued.text == "/new" and queued.get_command() is None
    assert rig.commands == [] and not rig.adapter.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("text", WAKES)
async def test_spooled_wake_replayed_after_a_restart_is_not_a_command(monkeypatch, tmp_path, text):
    from gateway.fork_ext import restart_followups as rf
    rig = _rig(monkeypatch)
    rig.adapter._active_sessions[rig.key] = asyncio.Event()
    await deliver_wake(rig.adapter, text=text, source=_source(), wake_kind="watcher")
    queued = rig.adapter._pending_messages[rig.key]
    fields, bad = rf.event_fields(queued)
    assert fields is not None, bad
    assert rf.spool_followup(rig.key, queued.text, queued.source.to_dict(), home=tmp_path, event=fields)
    (record,), _stale = rf.take_followups(home=tmp_path)
    replayed = MessageEvent(text=record["text"], source=SessionSource.from_dict(record["source"]),
                            **rf.event_kwargs(record["event"]))
    assert replayed.get_command() is None
    rig2 = _rig(monkeypatch)
    await rig2.runner._handle_message(replayed)
    assert rig2.commands == [] and rig2.turns == [text]


@pytest.mark.asyncio
async def test_a_person_typed_slash_new_is_still_a_command(monkeypatch):
    rig = _rig(monkeypatch)
    await rig.adapter.handle_message(MessageEvent(text="/new", message_type=MessageType.TEXT, source=_source(),
                                                  message_id="m1"))
    await _settle(rig.adapter)
    assert rig.commands == ["new"] and rig.turns == []


async def _deliver_wake_event(monkeypatch, text="/new"):
    """The MessageEvent deliver_wake builds, captured at admission."""
    import gateway.wake as wake
    seen = []

    async def _capture(_adapter, event):
        seen.append(event)
    monkeypatch.setattr(wake, "admit_internal_event", _capture)
    await deliver_wake(_Adapter(), text=text, source=_source(), wake_kind="watcher")
    return seen[0]


def _owner_wake_event(text="/new card t_x"):
    from gateway.wake_kind import KANBAN
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), internal=True,
                        allow_gateway_control=False, wake_kind=KANBAN, metadata={"kanban_owner_wake": True})


def _plugin_injection_event(text="/new"):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), internal=True,
                        allow_gateway_control=False, wake_kind="plugin",
                        metadata={"hermes_plugin_id": "p", "hermes_plugin_injection": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("producer,early_on_main", [
    ("deliver_wake", True),            # allow_gateway_control True on main; marked hermes_gateway_wake now
    ("kanban_owner_wake", False),      # allow_gateway_control False on main too
    ("plugin_injection", False),
    ("internal_flag_true", True),
])
async def test_busy_early_admission_membership_is_mains(monkeypatch, producer, early_on_main):
    """Prism a6f7df6196ce: the busy 'gateway wake, admit before auth' branch admits exactly main's set.
    The early branch never asks auth; the path below it drops an unauthorized sender."""
    if producer == "deliver_wake":
        event = await _deliver_wake_event(monkeypatch)
    else:
        event = {
            "kanban_owner_wake": _owner_wake_event,
            "plugin_injection": _plugin_injection_event,
            "internal_flag_true": lambda: MessageEvent(text="/new", message_type=MessageType.TEXT,
                                                       source=_source(), internal=True),
        }[producer]()
    rig = _rig(monkeypatch)
    auth_asked = []
    rig.runner._is_user_authorized_for_source = lambda *_a, **_k: auth_asked.append(1) or False
    rig.adapter._active_sessions[rig.key] = asyncio.Event()
    handled = await rig.runner._handle_active_session_busy_message(event, rig.key)
    took_early = (handled is False) and not auth_asked
    assert took_early is early_on_main, (handled, auth_asked)


@pytest.mark.asyncio
async def test_owner_wake_with_an_empty_slot_queues_behind_older_overflow(monkeypatch):
    """Prism a6f7df6196ce: slot empty (its head just popped to run), older wakes in overflow. The owner wake
    takes main's FIFO path: the oldest is re-armed into the slot and the owner wake goes to the back."""
    rig = _rig(monkeypatch)
    rig.adapter._active_sessions[rig.key] = asyncio.Event()
    older = [MessageEvent(text=f"older {i}", message_type=MessageType.TEXT, source=_source(), internal=True,
                          allow_gateway_control=False, metadata={"hermes_gateway_wake": True})
             for i in (1, 2)]
    rig.runner._session_state(rig.key).conversation.queued_events.extend(older)
    owner = _owner_wake_event("owner wake")
    await rig.runner._handle_active_session_busy_message(owner, rig.key)
    assert rig.adapter._pending_messages.get(rig.key) is older[0]
    assert rig.runner._overflow_queue(rig.key) == [older[1], owner]


async def _ledgered(monkeypatch, event):
    import gateway.delivery_ledger as dl
    recorded = []

    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)
    monkeypatch.setattr(dl, "record_obligation", lambda **kw: recorded.append(kw))
    monkeypatch.setattr(dl, "mark_attempting", lambda *_a, **_k: None)
    adapter = _Adapter()
    oid = await adapter._record_delivery_obligation(event, "k", "ANSWER", adapter, False)
    return oid, recorded


@pytest.mark.asyncio
async def test_a_slash_led_wakes_final_reply_is_ledgered(monkeypatch):
    """Prism 3865a9b30ecf: the wake ran as a turn, so its reply gets delivery recovery like any turn's."""
    event = await _deliver_wake_event(monkeypatch, "/model mid-turn queue: step 1 done")
    oid, recorded = await _ledgered(monkeypatch, event)
    assert oid and len(recorded) == 1


@pytest.mark.asyncio
async def test_a_persons_slash_command_reply_is_still_not_ledgered(monkeypatch):
    event = MessageEvent(text="/model x", message_type=MessageType.TEXT, source=_source(), message_id="m1")
    oid, recorded = await _ledgered(monkeypatch, event)
    assert oid is None and recorded == []
