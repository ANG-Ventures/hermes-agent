"""``clarify(wait=false)`` in the gateway: the tool returns at once and the question follows the turn's
final message."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource


class _Adapter(BasePlatformAdapter):
    async def connect(self): ...
    async def disconnect(self): ...
    async def get_chat_info(self, chat_id): ...
    async def send(self, chat_id, content, reply_to=None, metadata=None): ...


@pytest.mark.asyncio
async def test_question_is_posted_only_after_the_turns_delivery():
    adapter = _Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        session_key="s", run_generation=3, _status_chat_id="c", _status_thread_metadata=None, _status_adapter=adapter,
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id="1"))

    def _would_block(questions):
        raise AssertionError("wait=false must not reach the blocking prompt")

    agent = SimpleNamespace(clarify_callback=_would_block, ask_callback=runner._ask_callback)
    result = json.loads(INLINE_TOOL_EXECUTORS["clarify"](agent, {
        "wait": False, "questions": [{"question": "Ship?", "choices": ["Yes", "No"], "irreversible": False,
                                         "blocking": True}]}, None))

    assert result["outcome"] == "posted"
    adapter.send.assert_not_awaited()
    await adapter.pop_post_delivery_callback("s", generation=3)()
    assert "Ship?" in adapter.send.await_args.kwargs["content"]


def test_every_turn_wires_the_callback_onto_the_agent():
    from tests.gateway.test_display_null_turn_wiring import _wire

    assert callable(_wire({}).ask_callback)
