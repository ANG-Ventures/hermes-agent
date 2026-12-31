"""The gateway tells the adapter when intake consumed a message that leaves no transcript row.

A typed answer to the bot's question and a typed yes to an approval act at once. An adapter that reads its chats
again after a restart (Discord) took "no transcript row" as "never handled" and ran them as new requests hours later.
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
