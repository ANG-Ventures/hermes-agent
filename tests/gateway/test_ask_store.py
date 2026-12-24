"""Saved questions while the "Needs you" list is on: extra fields, typed questions kept, closed by the asker."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from gateway import ask_store, owner_reach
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
@pytest.mark.parametrize("is_bot, asked", [(False, "999"), (True, "")])
async def test_a_bot_that_started_the_turn_is_not_saved_as_the_person_asked(listed, is_bot, asked):
    adapter, _ = _chat()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id="999", is_bot=is_bot)
    await adapter.send_ask("c", [{**QUESTION, "prefix": "", "ref": "r1"}], source=source, session_key="s")
    assert ask_store.load(_files()[0])["user_id"] == asked


@pytest.mark.asyncio
async def test_switching_the_list_off_also_stops_closing(listed):
    adapter, call = _chat()
    ids = (await _ask(adapter, call, QUESTION))["ids"]
    (get_hermes_home() / "config.yaml").write_text("dashboard:\n  kanban:\n    needs_you: ''\n")
    assert "switched off" in call({"close": ids})["error"]
    assert len(_files()) == 1


@pytest.mark.asyncio
async def test_a_question_that_could_not_be_sent_is_not_listed(listed):
    adapter, call = _chat()
    adapter.send.return_value = SendResult(success=False, error="down")
    await _ask(adapter, call, QUESTION)
    assert _files() == []


@pytest.mark.asyncio
async def test_question_closed_before_the_turn_ends_is_never_posted(listed):
    adapter, call = _chat()
    first, second = call({"wait": False, "questions": [QUESTION, {**QUESTION, "question": "Q2?"}]})["ids"]
    assert call({"close": [first]}) == {"closed": [first], "open": [{"id": second, "question": "Q2?"}]}
    await adapter.pop_post_delivery_callback("s", generation=3)()
    assert "Q2?" in adapter.send.await_args.kwargs["content"]
    assert QUESTION["question"] not in adapter.send.await_args.kwargs["content"]
    assert [q["question"] for q in ask_store.load(_files()[0])["questions"]] == ["Q2?"]
    assert call({"close": []})["open"] == [{"id": second, "question": "Q2?"}]


@pytest.mark.asyncio
async def test_nothing_is_posted_when_every_question_was_closed_first(listed):
    adapter, call = _chat()
    call({"close": call({"wait": False, "questions": [QUESTION]})["ids"]})
    await adapter.pop_post_delivery_callback("s", generation=3)()
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_owner_is_not_reached_about_a_question_closed_before_it_was_posted(listed, monkeypatch):
    armed = []

    async def arm(key, text, source, **kwargs):
        armed.append(text)

    monkeypatch.setattr(owner_reach, "_active", SimpleNamespace(arm=arm))
    adapter, call = _chat()
    first, _ = call({"wait": False, "questions": [
        {**QUESTION, "blocking": True}, {**QUESTION, "question": "Q2?", "blocking": True}]})["ids"]
    call({"close": [first]})
    await adapter.pop_post_delivery_callback("s", generation=3)()
    assert armed == ["Q2?"]


@pytest.mark.asyncio
async def test_conversation_with_the_stock_schema_can_still_ask(listed):
    adapter, call = _chat()
    result = await _ask(adapter, call, {k: v for k, v in QUESTION.items() if k != "blocks"})
    assert result["outcome"] == "posted" and len(result["ids"]) == 1
    assert len(_files()) == 1


def test_question_saved_before_the_list_was_on_can_be_closed(listed):
    adapter, call = _chat()
    record = ask_store.new_record([{"question": "Old?", "choices": ["A", "B"], "irreversible": False, "prefix": ""}],
                                  user_id="1", session_key="s")
    ask_store.write(adapter._asks_dir / f"{record['id']}.json", record)
    [found] = call({"close": []})["open"]
    assert found["question"] == "Old?"
    assert call({"close": [found["id"]]}) == {"closed": [found["id"]], "open": []}
    assert _files() == []


@pytest.mark.parametrize("bad, names", [({"blocks": "x" * 281}, "blocks"), ({"link": "javascript:x"}, "link"), ({"link": "https://[::1"}, "link")])
def test_unusable_list_fields_are_rejected(listed, bad, names):
    _, call = _chat()
    assert names in call({"wait": False, "questions": [{**QUESTION, **bad}]})["error"]


def test_schema_grows_only_while_on(listed):
    grown = _listed_schema()["parameters"]
    assert "close" in grown["properties"] and "blocks" in grown["properties"]["questions"]["items"]["properties"]
    assert "close" not in CLARIFY_SCHEMA["parameters"]["properties"]
