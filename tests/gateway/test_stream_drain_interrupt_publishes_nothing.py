"""A streamed turn the shutdown drain interrupted publishes nothing from the stream.

#1145 blanks the shaped final response of a drain-interrupted turn (the next boot resumes the
turn and owns its reply). The streamed path sends on its own: ``_finish_stream_consumer`` called
a bare ``finish()``, which the consumer read as a normal completion, so it sent the buffered
partial text, and on WeCom native streaming closed the bubble with a lone ``✅``
(Prism d3cc6d1e4618 on hermes-agent#1145).

Both tests enter at ``TurnRunner._finish_stream_consumer`` with an interrupted result while the
runner is draining, and drive the real ``GatewayStreamConsumer.run()``.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from gateway.run_turn_runner import TurnRunner
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from gateway.turn_context import TurnContext

_INTERRUPTED = {
    "final_response": "Operation interrupted: retrying API call after error (retry 2/3).",
    "messages": [], "interrupted": True, "completed": False,
}


def _finish(consumer, *, draining: bool) -> None:
    runner = SimpleNamespace(_draining=draining)
    turn = TurnRunner(runner, TurnContext(_run_still_current=lambda: True))
    turn._finish_stream_consumer(dict(_INTERRUPTED), [], consumer)


def _edit_adapter() -> MagicMock:
    adapter = MagicMock()
    adapter.REQUIRES_EDIT_FINALIZE = False
    adapter.MAX_MESSAGE_LENGTH = 4096
    adapter.send = AsyncMock(return_value=SimpleNamespace(success=True, message_id="preview_1"))
    adapter.edit_message = AsyncMock(return_value=SimpleNamespace(success=True, message_id="preview_1"))
    adapter.delete_message = AsyncMock(return_value=True)
    return adapter


def _visible_texts(adapter) -> list:
    calls = adapter.send.call_args_list + adapter.edit_message.call_args_list
    return [c.kwargs.get("content", "") for c in calls]


@pytest.mark.asyncio
async def test_drain_interrupted_stream_sends_no_buffered_partial():
    adapter = _edit_adapter()
    consumer = GatewayStreamConsumer(adapter, "chat-1", StreamConsumerConfig())
    consumer.on_delta("Let me check the build log for the failing ")
    _finish(consumer, draining=True)
    await asyncio.wait_for(consumer.run(), 5)
    assert _visible_texts(adapter) == []
    assert not consumer.final_response_sent


@pytest.mark.asyncio
async def test_drain_interrupted_stream_retracts_preview_already_on_screen():
    adapter = _edit_adapter()
    consumer = GatewayStreamConsumer(adapter, "chat-1", StreamConsumerConfig(edit_interval=0.0))
    task = asyncio.create_task(consumer.run())
    try:
        consumer.on_delta("Let me check the build log for the failing ")
        for _ in range(100):
            if adapter.send.await_count:
                break
            await asyncio.sleep(0.02)
        assert adapter.send.await_count == 1  # the partial is on screen as a preview
        _finish(consumer, draining=True)
        await asyncio.wait_for(task, 5)
    finally:
        task.cancel()
    adapter.delete_message.assert_awaited()  # the preview is withdrawn, not finalized
    assert not consumer.final_response_sent


@pytest.mark.asyncio
async def test_interrupt_outside_drain_still_finalizes_partial():
    """Control: a /stop or provider interrupt with no drain keeps today's behaviour."""
    adapter = _edit_adapter()
    consumer = GatewayStreamConsumer(adapter, "chat-1", StreamConsumerConfig())
    consumer.on_delta("Let me check the build log for the failing ")
    _finish(consumer, draining=False)
    await asyncio.wait_for(consumer.run(), 5)
    assert _visible_texts(adapter) == ["Let me check the build log for the failing "]


@pytest.mark.asyncio
async def test_wecom_drain_interrupted_stream_emits_no_check_mark():
    """Prism repro: WeCom native stream seeded, the turn is interrupted in a provider retry with
    no text deltas while the gateway drains. No finish frame may carry ``✅``."""
    from plugins.platforms.wecom.adapter import WeComAdapter

    adapter = WeComAdapter(PlatformConfig(enabled=True, extra={}))
    adapter._last_chat_req_ids["chat-w"] = "req-w"
    reply = AsyncMock(return_value={"errcode": 0})
    adapter._send_stream_reply = reply
    try:
        consumer = GatewayStreamConsumer(adapter, "chat-w", StreamConsumerConfig())
        task = asyncio.create_task(consumer.run())
        for _ in range(100):
            if reply.await_count:
                break
            await asyncio.sleep(0.02)
        assert reply.await_count >= 1  # typing seed is on screen
        _finish(consumer, draining=True)
        await asyncio.wait_for(task, 5)
        finish_frames = [c.args[2] for c in reply.await_args_list if c.kwargs.get("finish") is True]
        assert finish_frames, "the open typing bubble must still be closed"
        assert all(not (frame or "").replace("\u200b", "").strip() for frame in finish_frames), finish_frames
        assert not consumer.final_response_sent
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_drain_interrupted_stream_sends_no_queued_commentary():
    """Prism 7ba620b2eecb: commentary queued before withdraw() must not go out. _drain_queue()
    stops at a commentary boundary before it reaches _DONE, so the withdrawal is checked first."""
    adapter = _edit_adapter()
    consumer = GatewayStreamConsumer(adapter, "chat-1", StreamConsumerConfig())
    consumer.on_commentary("Checking the build logs now")
    consumer.on_delta("Let me check the build log for the failing ")
    _finish(consumer, draining=True)
    await asyncio.wait_for(consumer.run(), 5)
    assert _visible_texts(adapter) == []
    assert not consumer.final_response_sent


@pytest.mark.asyncio
async def test_withdrawal_cancelled_mid_delete_publishes_nothing():
    """Prism 0fba73f8979c: the preview delete outlasts the gateway's 5 s stream wait and the task
    is cancelled. _on_cancelled() must not finalize the partial (plus the unseen delta) by edit."""
    adapter = _edit_adapter()
    delete_started = asyncio.Event()

    async def _blocking_delete(*_a, **_k):
        delete_started.set()
        await asyncio.Event().wait()  # until cancelled

    adapter.delete_message = AsyncMock(side_effect=_blocking_delete)
    consumer = GatewayStreamConsumer(adapter, "chat-1", StreamConsumerConfig(edit_interval=1000.0))
    task = asyncio.create_task(consumer.run())
    try:
        consumer.on_delta("Let me check the build log for the failing ")
        for _ in range(100):
            if adapter.send.await_count:
                break
            await asyncio.sleep(0.02)
        assert adapter.send.await_count == 1  # visible preview
        consumer.on_delta("test, then rerun it.")  # queued, never shown (edit interval)
        _finish(consumer, draining=True)
        await asyncio.wait_for(delete_started.wait(), 5)
        task.cancel()  # what _await_stream_task does after its 5 s wait
        with contextlib.suppress(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
    edits = [c.kwargs.get("content", "") for c in adapter.edit_message.call_args_list]
    assert not any(e.strip() for e in edits), edits
    assert not consumer.final_response_sent


@pytest.mark.asyncio
async def test_withdrawal_does_not_touch_relay_draft_streams():
    """Named limit (withdraw() docstring): withdrawal never calls the relay draft-abandon path. For a
    turn with no message or reply id that path falls back to the only open draft in the chat, which
    can belong to another thread (Prism 2fd3bc247bcb), and its seal can outlast the stream wait
    (Prism e24eb2e8eddf)."""
    from tests.gateway.test_stream_abandon_on_turn_death import _consumer

    consumer, adapter, transport = _consumer()
    other = {"draft_id": "draft-of-thread-A"}
    adapter._open_draft_by_chat[consumer.chat_id] = other  # another thread's open draft
    abandon = AsyncMock()
    adapter.abandon_open_draft = abandon
    consumer.withdraw()  # this turn never sent a frame
    await asyncio.wait_for(consumer.run(), 5)
    abandon.assert_not_awaited()
    assert adapter._open_draft_by_chat.get(consumer.chat_id) is other
    assert not consumer.final_response_sent
