"""Two fork rules for a message that lands during a turn (assembly ledger lines [04] of parity slice 3)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from approval import clarify_gateway
from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot

KEY = "agent:main:telegram:dm:" + CHAT
SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1")


@pytest.mark.asyncio
@pytest.mark.parametrize("in_process", [True, False], ids=["fork-queue", "durable-queue"])
async def test_prose_that_cancels_a_clarify_keeps_the_chats_busy_mode_on_the_fork_queue(tmp_path, monkeypatch, in_process):
    """Upstream lets that message take over the turn; in a fork chat queue still queues and steer still steers."""
    runner = GatewayBoot(monkeypatch, tmp_path).runner
    runner.chat_queue_in_process = in_process
    monkeypatch.setattr(clarify_gateway, "get_pending_for_session", lambda *_a, **_k: SimpleNamespace(clarify_id="c1"))
    monkeypatch.setattr(clarify_gateway, "attempt_text_response", lambda *_a: clarify_gateway.TEXT_REJECTED_PROSE)
    monkeypatch.setattr(runner, "_refused_clarify", lambda *_a: None)
    monkeypatch.setattr(runner, "_release_pending_clarify", AsyncMock(return_value=True))
    event = MessageEvent(text="no, do the other thing", message_type=MessageType.TEXT, source=SOURCE)

    assert await runner._hm_clarify_reply(event, SOURCE, KEY) is None  # it goes on to the busy handler
    runner._release_pending_clarify.assert_awaited_once()
    assert runner._clarify_takeover(event, KEY) is not in_process


@pytest.mark.asyncio
async def test_a_steer_with_a_photo_is_queued_whole_even_when_its_caption_is_a_queue_verb(tmp_path, monkeypatch):
    """``/steer list`` on a photo must queue the photo, not print the queue and drop it."""
    runner = GatewayBoot(monkeypatch, tmp_path).runner
    monkeypatch.setattr(runner, "_busy_enqueue_prompt", AsyncMock(return_value="queued"))
    event = MessageEvent(text="/steer list", message_type=MessageType.PHOTO, source=SOURCE,
                         media_urls=[str(tmp_path / "a.png")], media_types=["image/png"])

    assert await runner._busy_steer_command(event, KEY, SOURCE) == "queued"
    runner._busy_enqueue_prompt.assert_awaited_once_with(event, KEY, SOURCE, "list")
