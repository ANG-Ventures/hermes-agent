"""Saved questions while the "Needs you" list is on: extra fields, typed questions kept, closed by the asker."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from gateway import ask_store
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_clarify_delivery import close_asks
from gateway.session import SessionSource
from hermes_constants import get_hermes_home
from tests.gateway.test_ask_callback_nonblocking import _Adapter
from tools.clarify_tool import CLARIFY_SCHEMA, _listed_schema

QUESTION = {"question": "Pay $400?", "choices": ["Yes", "No"], "irreversible": True, "blocks": "The order"}


@pytest.fixture
def listed():
    (get_hermes_home() / "config.yaml").write_text("dashboard:\n  kanban:\n    needs_you: human:alex\n")


def _chat(key="s"):
    adapter = _Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        session_key=key, run_generation=3, _status_chat_id="c", _status_thread_metadata=None, _status_adapter=adapter,
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id="1"))
    agent = SimpleNamespace(clarify_callback=None, ask_callback=runner._ask_callback,
                            ask_close_callback=lambda refs: close_asks(runner, refs))
    return adapter, lambda args: json.loads(INLINE_TOOL_EXECUTORS["clarify"](agent, args, None))


async def _ask(adapter, call, *questions, key="s"):
    result = call({"wait": False, "questions": list(questions)})
    await adapter.pop_post_delivery_callback(key, generation=3)()
    return result


def _files():
    return list(ask_store.asks_dir().glob("*.json"))


@pytest.mark.asyncio
async def test_off_saves_nothing_new_and_keeps_the_stock_schema():
    adapter, call = _chat()
    result = await _ask(adapter, call, QUESTION)
    assert set(result) == {"outcome", "notice"}
    assert _files() == [] and _listed_schema() == {}


@pytest.mark.asyncio
async def test_typed_question_is_saved_then_closed_by_the_chat_that_asked(listed):
    adapter, call = _chat()
    first, second = (await _ask(adapter, call, QUESTION, {**QUESTION, "question": "Q2?"}))["ids"]
    record = ask_store.load(_files()[0])
    assert record["questions"][0]["blocks"] == "The order" and record["session_key"] == "s"

    _, stranger = _chat("other")
    assert stranger({"close": [first]}) == {"closed": [], "open": []}
    assert call({"close": [first]}) == {"closed": [first], "open": [{"id": second, "question": "Q2?"}]}
    assert call({"close": [second]}) == {"closed": [second], "open": []}
    assert _files() == []


@pytest.mark.asyncio
async def test_a_question_that_could_not_be_sent_is_not_listed(listed):
    adapter, call = _chat()
    adapter.send.return_value = SendResult(success=False, error="down")
    await _ask(adapter, call, QUESTION)
    assert _files() == []


@pytest.mark.parametrize("bad, names", [({"blocks": ""}, "blocks"), ({"link": "javascript:x"}, "link")])
def test_unusable_list_fields_are_rejected(listed, bad, names):
    _, call = _chat()
    assert names in call({"wait": False, "questions": [{**QUESTION, **bad}]})["error"]


def test_schema_grows_only_while_on(listed):
    grown = _listed_schema()["parameters"]
    assert "close" in grown["properties"] and "blocks" in grown["properties"]["questions"]["items"]["properties"]
    assert "close" not in CLARIFY_SCHEMA["parameters"]["properties"]
