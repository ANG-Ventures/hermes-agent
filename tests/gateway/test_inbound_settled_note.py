"""The gateway tells the adapter when a message is done with and leaves no transcript row.

A typed answer to the bot's question and a typed yes to an approval act at once. An adapter that reads its chats
again after a restart (Discord) took "no transcript row" as "never handled" and ran them as new requests hours later.
A message the gateway drops on purpose (``/new``, ``/queue clear``, ``/mute``, the emergency stop) ran after the next
restart the same way (8 of 8).
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner


def _adapter():
    settled = []
    return SimpleNamespace(note_inbound_settled=settled.append, settled=settled,
                           _unwrap_ephemeral=lambda reply: (reply, None))


def _event(text):
    source = SimpleNamespace(platform=SimpleNamespace(value="discord"), chat_id="1", user_id="2")
    return MessageEvent(text=text, source=source, message_id="77")


@pytest.mark.asyncio
@pytest.mark.parametrize("clarify_reply, noted", [("", True), (None, False)])
async def test_a_typed_answer_to_a_pending_question_is_reported_settled(clarify_reply, noted):
    adapter, event = _adapter(), _event("2")
    runner = SimpleNamespace(
        _hm_update_prompt_reply=lambda event, key: None, _hm_clarify_reply=AsyncMock(return_value=clarify_reply),
        _hm_slash_confirm_reply=AsyncMock(return_value=None), _delivery_adapter_for=lambda source: adapter)

    reply = await GatewayRunner._hm_pending_reply_intercepts(runner, event, event.source, "key")

    assert reply == clarify_reply and adapter.settled == ([event] if noted else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("text, noted", [("yes", True), ("yes, drop the blue table", False)])
async def test_a_typed_approval_is_reported_settled(monkeypatch, text, noted):
    monkeypatch.setattr("approval.gate.has_blocking_approval", lambda key: True)
    adapter, event = _adapter(), _event(text)
    runner = SimpleNamespace(
        _plaintext_approval_words=lambda: {"yes": ("approve", "")}, _handle_approve_command=AsyncMock(return_value="ok"),
        _delivery_adapter_for=lambda source: adapter, _send_busy_reply=AsyncMock())

    consumed = await GatewayRunner._route_plaintext_approval_while_busy(runner, event, "key")

    assert consumed is noted and adapter.settled == ([event] if noted else [])


@pytest.mark.parametrize("op", ["reset_drop", "clear", "rm"])
def test_queued_messages_dropped_on_purpose_are_reported_settled(op):
    from gateway import queue_mgmt
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource

    adapter, queued = _adapter(), _event("queued behind a turn")
    source = SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="dm", user_id="2")
    steered = [MessageEvent(text=text, source=source, message_id=mid) for text, mid in (("one", "81"), ("two", "82"))]
    origin = GatewayRunner(config=GatewayConfig())._steer_text_with_origin
    # An unread steer of two messages: the ids are in its text only.
    unread = MessageEvent(text="\n\n".join(origin(e.text, e) for e in steered), source=source)

    queue_mgmt.drop_items(SimpleNamespace(_delivery_adapter_for=lambda source: adapter), op, "key", [queued, unread])

    assert adapter.settled == [queued, unread] and unread.merged_message_ids == ("81", "82")


def test_a_message_a_mute_drops_is_reported_settled(tmp_path, monkeypatch):
    from gateway import chat_mute

    monkeypatch.setattr(chat_mute, "get_process_hermes_home", lambda: tmp_path)
    chat_mute.set_chat_mute("discord:1", at=1000.0)
    adapter, muted, earlier, command = _adapter(), _event("hello"), _event("typed before the mute"), _event("/mute")
    muted._received_at = command._received_at = 1001.0
    earlier._received_at = 999.0

    assert [chat_mute.event_muted(event, "discord:1", adapter) for event in (muted, earlier, command)] == [True, False, False]
    assert adapter.settled == [muted]


def test_a_message_the_emergency_stop_blocks_is_reported_settled(monkeypatch):
    monkeypatch.setattr("agent.estop.paused_reply", lambda: "paused")
    adapter, event = _adapter(), _event("do the thing")
    runner = SimpleNamespace(_hm_estop_turn_allowed=lambda event, source: False, _mute_drops=lambda event: False,
                             _delivery_adapter_for=lambda source: adapter)

    assert GatewayRunner._hm_estop_gate(runner, event, event.source, False) == "paused"
    assert adapter.settled == [event]
