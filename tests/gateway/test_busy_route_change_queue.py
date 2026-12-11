"""/model, /reasoning and /fast typed while a gateway turn runs are queued and applied when that
turn ends, through the idle command dispatcher (t_c8f8ebcb).

Real ``BasePlatformAdapter`` (real post-delivery callback, generation gate, pending-message drain)
and the real ``GatewayRunner`` busy dispatch, store and idle dispatcher; only the command
handlers' bodies are stubbed to record what ran.
"""

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, EphemeralReply, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from hermes_cli.commands import resolve_command

SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="4242", chat_type="dm", user_id="u1")
QUEUED = "queued: applies when this turn ends"


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(str(content))
        return SendResult(success=True, message_id="m1")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id) -> None:
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


def _rig(generation=3):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._voice_mode = {}
    runner._session_model_overrides = {}
    runner._draining = False
    key = runner._session_key_for_source(SOURCE)
    runner.session_store = SimpleNamespace(entry_for=lambda k: SimpleNamespace(origin=SOURCE) if k == key else None)
    adapter = _Adapter()
    adapter_key = adapter._source_session_key(SOURCE)
    running = asyncio.Event()
    running._hermes_run_generation = generation
    adapter._active_sessions[adapter_key] = running
    runner._delivery_adapter_for = lambda source: adapter
    runner._check_slash_access = lambda source, cmd: None
    runner._hm_quick_commands = lambda: {}
    runner._peek_session_state = lambda k: None
    runner._thread_metadata_for_source = lambda source: None
    runner.hooks = SimpleNamespace(emit_collect=AsyncMock(return_value=[]))
    # The handlers' bodies record and answer; dispatch to them is the runner's own.
    runner.ran = []

    def _handler(reply):
        async def _h(event):
            runner.ran.append(event.text)
            return reply
        return _h

    runner._handle_model_command = _handler("Switched to neon")
    runner._handle_reasoning_command = _handler("Reasoning set to high")
    runner._handle_fast_command = _handler("Fast mode on")
    return runner, key, adapter, adapter_key, running


def _typed(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=SOURCE, message_id=text)


async def _busy(runner, key, text):
    event = _typed(text)
    return await runner._dispatch_busy_slash_command(event, resolve_command(event.get_command()), key, SOURCE)


@pytest.mark.asyncio
async def test_mid_turn_model_is_acknowledged_and_the_running_turn_keeps_its_model():
    runner, key, adapter, adapter_key, running = _rig()
    live = SimpleNamespace(model="claude-opus-5-5", provider="claude-apr")
    assert await _busy(runner, key, "/model neon") == QUEUED
    await asyncio.sleep(0.05)  # anything scheduled eagerly would run now
    # The next request of the running turn builds from the live agent: nothing touched it.
    assert runner.ran == [] and live.model == "claude-opus-5-5" and runner._session_model_overrides == {}
    assert runner._agent_route_status(key)["queued_for_next_turn"] == ["/model neon"]
    assert list(adapter._post_delivery_callbacks) == [adapter_key]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/reasoning high", "/fast on"])
async def test_reasoning_and_fast_are_queued_too(text):
    runner, key, adapter, _k, running = _rig()
    assert await _busy(runner, key, text) == QUEUED
    await adapter._fire_post_delivery_callback(_k, running)
    assert runner.ran == [text]


@pytest.mark.asyncio
async def test_turn_end_runs_the_idle_dispatcher_once_before_the_queued_person_message():
    runner, key, adapter, adapter_key, running = _rig()
    order = []
    real_dispatch = runner._hm_dispatch_idle_commands

    async def _spy(event, source, quick_key):
        order.append(("idle", event.text))
        return await real_dispatch(event, source, quick_key)

    runner._hm_dispatch_idle_commands = _spy
    assert await _busy(runner, key, "/model neon") == QUEUED
    second_turn = asyncio.Event()

    async def _handler(event):
        order.append(("turn", event.text))
        if event.text == "next":
            second_turn.set()
        return f"reply to {event.text}"

    adapter._message_handler = _handler
    adapter._pending_messages[adapter_key] = _typed("next")  # the person's queued follow-up
    adapter._session_tasks[adapter_key] = asyncio.current_task()
    await adapter._process_message_background(_typed("first"), adapter_key)
    await asyncio.wait_for(second_turn.wait(), 5)

    assert order == [("turn", "first"), ("idle", "/model neon"), ("turn", "next")]
    assert runner.ran == ["/model neon"]
    assert adapter.sent.count("Switched to neon") == 1  # the handler's own reply, once


@pytest.mark.asyncio
async def test_a_refusing_command_hook_refuses_the_queued_command():
    runner, key, adapter, adapter_key, running = _rig()
    runner.hooks = SimpleNamespace(emit_collect=AsyncMock(
        return_value=[{"decision": "deny", "message": "no model changes in this chat"}]))
    assert await _busy(runner, key, "/model neon") == QUEUED
    runner.hooks.emit_collect.assert_not_awaited()  # the busy path fires no hooks (as on main)
    await adapter._fire_post_delivery_callback(adapter_key, running)
    runner.hooks.emit_collect.assert_awaited_once()
    assert runner.hooks.emit_collect.await_args.args[0] == "command:model"
    assert runner.ran == [] and adapter.sent == ["no model changes in this chat"]


@pytest.mark.asyncio
async def test_two_queued_models_the_last_wins_and_each_is_acknowledged():
    runner, key, adapter, adapter_key, running = _rig()
    assert await _busy(runner, key, "/model opus") == QUEUED
    assert await _busy(runner, key, "/reasoning low") == QUEUED
    assert await _busy(runner, key, "/model neon") == QUEUED
    assert len(adapter._post_delivery_callbacks) == 1
    await adapter._fire_post_delivery_callback(adapter_key, running)
    assert runner.ran == ["/model neon", "/reasoning low"]


@pytest.mark.asyncio
async def test_a_persons_entry_survives_a_later_agent_request_of_the_same_kind():
    runner, key, adapter, adapter_key, running = _rig()
    assert await _busy(runner, key, "/model neon") == QUEUED
    refused = runner._queue_agent_route_request(key, ["/model opus --session", "/reasoning low"])
    assert refused == "the user queued /model neon for this turn's end; their choice stands"
    await adapter._fire_post_delivery_callback(adapter_key, running)
    assert runner.ran == ["/model neon"]  # nothing of the refused agent request was queued


@pytest.mark.asyncio
async def test_a_persons_entry_replaces_an_agent_entry_of_the_same_kind():
    runner, key, adapter, adapter_key, running = _rig()
    assert runner._queue_agent_route_request(key, ["/model opus --session", "/reasoning low"]) is None
    assert await _busy(runner, key, "/model neon") == QUEUED
    await adapter._fire_post_delivery_callback(adapter_key, running)
    assert runner.ran == ["/model neon", "/reasoning low"]


@pytest.mark.asyncio
async def test_stop_clears_before_the_interrupt_and_names_what_it_dropped(monkeypatch):
    from gateway import queue_mgmt
    runner, key, adapter, adapter_key, running = _rig()
    assert await _busy(runner, key, "/model neon") == QUEUED
    assert await _busy(runner, key, "/reasoning high") == QUEUED
    seen_at_interrupt = []

    async def _interrupt(*_a, **_k):
        seen_at_interrupt.append(dict(runner.__dict__.get("_agent_route_requests") or {}))

    runner._interrupt_and_clear_session = _interrupt
    monkeypatch.setattr(queue_mgmt, "stop_reply_suffix", lambda *a, **k: "")
    reply = await runner._busy_stop_command(_typed("/stop"), key, SOURCE)
    # Pinned order: the store is empty before the cancel path or the stale discard can run.
    assert seen_at_interrupt == [{}]
    assert isinstance(reply, EphemeralReply) and reply.endswith("\ndropped queued /model neon, /reasoning high")
    # The cancel finally fires the turn's callback: nothing applies.
    await adapter._fire_post_delivery_callback(adapter_key, running)
    assert runner.ran == [] and adapter.sent == []


@pytest.mark.asyncio
async def test_new_clears_with_the_line_and_nothing_applies_into_the_new_session():
    runner, key, adapter, adapter_key, running = _rig(generation=3)
    assert await _busy(runner, key, "/fast on") == QUEUED
    runner._interrupt_and_clear_session = AsyncMock()
    runner._handle_reset_command = AsyncMock(return_value="✨ New session started")
    reply = await runner._busy_new_command(_typed("/new"), key, SOURCE)
    assert reply == "✨ New session started\ndropped queued /fast on"
    # The new session's first turn (generation 4) queues its own change; the old turn's callback
    # (generation 3) then fires from the cancel path: it must neither apply nor take the new one.
    newer = asyncio.Event()
    newer._hermes_run_generation = 4
    callback = adapter.pop_post_delivery_callback(adapter_key, generation=3)
    adapter._active_sessions[adapter_key] = newer
    assert await _busy(runner, key, "/model neon") == QUEUED
    await callback()
    assert runner.ran == []
    assert runner._agent_route_status(key)["queued_for_next_turn"] == ["/model neon"]
    await adapter._fire_post_delivery_callback(adapter_key, newer)
    assert runner.ran == ["/model neon"]


@pytest.mark.asyncio
async def test_restart_drops_with_one_line_and_never_applies():
    runner, key, adapter, adapter_key, running = _rig()
    assert await _busy(runner, key, "/model neon") == QUEUED
    assert await runner._drop_queued_route_requests_at_shutdown() == 1
    assert adapter.sent == ["dropped queued /model neon (gateway restart); send it again"]
    await adapter._fire_post_delivery_callback(adapter_key, running)  # a turn ending in the drain
    assert runner.ran == [] and len(adapter.sent) == 1
    from gateway.run_shutdown import GatewayShutdownMixin
    teardown = inspect.getsource(GatewayShutdownMixin._stop_begin_teardown)
    assert teardown.index("_notify_active_sessions_of_shutdown()") < teardown.index(
        "_drop_queued_route_requests_at_shutdown") < teardown.index("_spool_held")


@pytest.mark.asyncio
async def test_idle_model_is_unchanged():
    """Typed at idle: the idle dispatcher runs the handler and returns its reply, as on main; no
    store entry, no callback. A bare /model mid-turn keeps main's reject text."""
    from agent.i18n import t
    runner, key, adapter, adapter_key, running = _rig()
    handled, reply = await runner._hm_dispatch_idle_commands(_typed("/model neon"), SOURCE, key)
    assert (handled, reply) == (True, "Switched to neon") and runner.ran == ["/model neon"]
    assert "_agent_route_requests" not in runner.__dict__ and adapter._post_delivery_callbacks == {}
    assert await _busy(runner, key, "/model") == t("gateway.busy.reject_model")


@pytest.mark.asyncio
async def test_no_running_turn_keeps_the_reject_text():
    from agent.i18n import t
    runner, key, adapter, adapter_key, running = _rig()
    adapter._active_sessions.clear()
    assert await _busy(runner, key, "/model neon") == t("gateway.busy.reject_model")
    assert await _busy(runner, key, "/reasoning high") == t("gateway.busy.slash_rejected", command="reasoning")
