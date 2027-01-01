"""Saved questions while the "Needs you" list is on: extra fields, typed questions kept, closed by the asker."""

import asyncio
import errno
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from gateway import ask_store, owner_reach
from gateway.config import Platform, PlatformConfig
from gateway.owner_reach import TEXT_AFTER_S
from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_clarify_delivery import close_asks
from gateway.session import SessionSource
from hermes_constants import get_hermes_home
from tests.gateway.test_ask_callback_nonblocking import _Adapter
from tests.gateway.test_owner_reach import OWNER, Fleet
from tools.clarify_tool import CLARIFY_SCHEMA, _listed_schema

QUESTION = {"question": "Pay $400?", "choices": ["Yes", "No"], "irreversible": True, "blocks": "The order"}


@pytest.fixture
def listed():
    (get_hermes_home() / "config.yaml").write_text("dashboard:\n  kanban:\n    needs_you: human:alex\n")


def _chat(key="s", user_id="1"):
    adapter = _Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    runner = TurnRunner.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        session_key=key, run_generation=3, _status_chat_id="c", _status_thread_metadata=None, _status_adapter=adapter,
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id=user_id))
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
async def test_typed_form_puts_each_questions_choices_under_it():
    """Telegram, Matrix and every other chat without lasting buttons: "1A 2B" in one reply names question and option."""
    adapter, call = _chat()
    result = await _ask(adapter, call, {**QUESTION, "question": "1. Pay $400?"},
                        {**QUESTION, "question": "2. Which?", "choices": ["A", "B"]})
    lines = adapter.send.await_args.kwargs["content"].split("\n")
    assert lines[:9] == ["❓ 1. Problem: Pay $400?", "  A. Yes", "  B. No", "Rec: A", "",
                         "❓ 2. Problem: Which?", "  A. A", "  B. B", "Rec: A"]
    assert '"1A, 2B"' in lines[-1] and '"1A 2C" answers two questions' in result["notice"]


@pytest.mark.asyncio
@pytest.mark.parametrize("why, rec", [
    (None, "Rec: A"), ("", "Rec: A"), ("The part is in\nstock today.", "Rec: A. The part is in stock today.")])
async def test_a_single_typed_question_is_a_one_three_one(why, rec):
    adapter, call = _chat()
    result = await _ask(adapter, call, {**QUESTION, **({} if why is None else {"why": why})})
    assert adapter.send.await_args.kwargs["content"].split("\n") == [
        "❓ Problem: Pay $400?", "  A. Yes", "  B. No", rec, "",
        "Reply with the letter, the option text, or your own answer."]
    assert '"b", or a bare "2", is the second option' in result["notice"]


def test_a_reason_too_long_for_one_line_is_an_error():
    _, call = _chat()
    assert "why" in call({"wait": False, "questions": [{**QUESTION, "why": "x" * 281}]})["error"]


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

    monkeypatch.setattr(owner_reach, "_active", SimpleNamespace(arm=arm, close=lambda session_key: None))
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

# ── the owner's reach follows the question ────────────────────────────────────────────────────

@pytest.fixture
def fleet(tmp_path, monkeypatch, listed):
    fleet = Fleet(tmp_path)
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    monkeypatch.setattr(owner_reach.time, "time", fleet.clock)
    return fleet


async def _blocking(fleet, *texts):
    """A chat of the owner's whose ``wait=false`` questions were just posted."""
    adapter, call = _chat(user_id=OWNER)
    await fleet.run(60)
    ids = (await _ask(adapter, call, *({**QUESTION, "question": text, "blocking": True} for text in texts)))["ids"]
    return call, ids


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [60, TEXT_AFTER_S + 60])
async def test_closing_a_posted_question_cancels_the_text_and_the_call(fleet, wait):
    call, ids = await _blocking(fleet, "Ship?")
    await fleet.run(wait)
    before = [kind for kind, *_ in fleet.sent]
    assert before == ["text"] * (wait > TEXT_AFTER_S)
    assert call({"close": ids})["closed"] == ids
    await fleet.run(7200)
    assert [kind for kind, *_ in fleet.sent] == before
    assert fleet.why() == ["the question was closed"]


@pytest.mark.asyncio
async def test_closing_one_of_two_posted_questions_keeps_the_reach_for_the_other(fleet):
    call, (first, second) = await _blocking(fleet, "Ship?", "Pay?")
    call({"close": [first]})
    await fleet.run(TEXT_AFTER_S + 60)
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Pay?")]
    call({"close": [second]})
    await fleet.run(7200)
    assert len(fleet.sent) == 1


@pytest.mark.asyncio
async def test_another_chat_cannot_cancel_the_reach(fleet):
    _, ids = await _blocking(fleet, "Ship?")
    _, stranger = _chat("other")
    stranger({"close": ids})
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
async def test_a_question_closed_while_it_is_being_sent_is_not_reached_about(fleet):
    adapter, call = _chat(user_id=OWNER)
    await fleet.run(60)
    ids = call({"wait": False, "questions": [{**QUESTION, "blocking": True}]})["ids"]

    async def send(**kwargs):
        call({"close": ids})
        return SendResult(success=True)

    adapter.send = send
    await adapter.pop_post_delivery_callback("s", generation=3)()
    await fleet.run(7200)
    assert fleet.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_a_failed_save_keeps_the_reach_until_the_question_is_closed(fleet, monkeypatch, closed):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ask_store, "atomic_json_write", full)
    call, ids = await _blocking(fleet, "Ship?")
    assert _files() == []
    if closed:
        call({"close": ids})
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ([] if closed else ["text"])


@pytest.mark.asyncio
async def test_a_full_disk_does_not_keep_the_reach_of_closed_questions(fleet, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    call, first = await _blocking(fleet, "Ship?")
    _, second = await _blocking(fleet, "Pay?")
    reach = owner_reach._active
    assert len(reach.questions) == 2
    monkeypatch.setattr(reach, "_append", full)
    call({"close": first + second})
    assert reach.questions == {}


@pytest.mark.asyncio
async def test_a_failed_ledger_row_for_a_closed_question_keeps_the_reach_of_the_others(fleet, monkeypatch):
    """The "cancelled" row of one close fails once: the open question in the other chat is still reached about."""
    call, first = await _blocking(fleet, "Ship?")
    await _blocking(fleet, "Pay?")
    reach = owner_reach._active
    append, failed = reach._append, []

    def full_once(event, key, **fields):
        if event == "cancelled" and not failed:
            failed.append(key)
            raise OSError(errno.ENOSPC, "No space left on device")
        append(event, key, **fields)

    monkeypatch.setattr(reach, "_append", full_once)
    call({"close": first})
    await fleet.run(7200)
    assert len(failed) == 1
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Pay?"), ("call", "Pay?")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, step", [(k, s) for k in ("text", "call") for s in ("_reserve", "_survey")])
async def test_a_question_closed_just_before_the_send_is_not_named_in_it(fleet, monkeypatch, kind, step):
    """The close lands between the decision to reach him and the send, after ``step`` gave its answer."""
    call, (first, *_) = await _blocking(fleet, "Ship?", "Pay?", "Go?")
    reach = owner_reach._active
    original, closed = getattr(reach, step), []

    def then_close(*args):
        answer = original(*args)
        q = next(iter(reach.questions.values()))
        if q.busy and q.texted == (kind == "call") and not closed:
            closed.extend(call({"close": [first]})["closed"])
        return answer

    monkeypatch.setattr(reach, step, then_close)
    await fleet.run(7200)
    assert closed == [first]
    sent = {k: text for k, text, _ in fleet.sent}
    assert list(sent) == ["text", "call"] and sent[kind] == "Pay? (and 1 more)"


@pytest.mark.asyncio
async def test_a_question_closed_while_it_is_being_dropped_does_not_stop_the_tick(fleet, monkeypatch):
    """``close`` runs on the agent thread, so it can take the question out between the check and the removal."""
    call, ids = await _blocking(fleet, "Ship?")
    reach = owner_reach._active
    is_open = reach._open

    def then_close(q):
        answer = is_open(q)
        call({"close": ids})
        return answer

    monkeypatch.setattr(reach, "_open", then_close)
    await reach._drop(next(iter(reach.questions.values())), "off switch")
    assert reach.questions == {}


@pytest.mark.asyncio
async def test_a_question_closed_while_the_owner_answers_is_no_gap(fleet, monkeypatch):
    """The same race in ``saw``: raised there, it would count as a gap and drop the questions of every chat."""
    await _blocking(fleet, "Ship?")
    reach = owner_reach._active

    class Closing(dict):
        def values(self):
            found = list(super().values())
            if found:
                self.clear()  # what the agent thread's ``close`` does, right after they were listed
            return found

    monkeypatch.setattr(reach, "questions", Closing(reach.questions))
    reach.saw("telegram", "message")
    await fleet.settle()
    assert reach.questions == {}


def _fail_once(monkeypatch, reach, event):
    """The next ``event`` row does not reach the ledger. Returns the keys of the rows that failed."""
    append, failed = reach._append, []

    def full_once(name, key, **fields):
        if name == event and not failed:
            failed.append(key)
            raise OSError(errno.ENOSPC, "No space left on device")
        append(name, key, **fields)

    monkeypatch.setattr(reach, "_append", full_once)
    return failed


@pytest.mark.asyncio
async def test_a_failed_asked_row_keeps_the_reach_of_every_question(fleet, monkeypatch):
    await _blocking(fleet, "Ship?")
    failed = _fail_once(monkeypatch, owner_reach._active, "asked")
    await _blocking(fleet, "Pay?")
    await fleet.run(7200)
    assert len(failed) == 1
    assert sorted((kind, text) for kind, text, _ in fleet.sent) == [
        ("call", "Pay?"), ("call", "Ship?"), ("text", "Pay?"), ("text", "Ship?")]


@pytest.mark.asyncio
async def test_a_question_closed_while_its_asked_row_fails_is_not_reached_about(fleet, monkeypatch):
    adapter, call = _chat(user_id=OWNER)
    await fleet.run(60)
    ids = call({"wait": False, "questions": [{**QUESTION, "blocking": True}]})["ids"]

    async def send(**kwargs):
        call({"close": ids})
        return SendResult(success=True)

    adapter.send = send
    failed = _fail_once(monkeypatch, owner_reach._active, "asked")
    await adapter.pop_post_delivery_callback("s", generation=3)()
    await fleet.run(7200)
    assert len(failed) == 1 and fleet.sent == []


@pytest.mark.asyncio
async def test_a_failed_row_for_a_question_nobody_is_reached_about_keeps_the_others(fleet, monkeypatch):
    """``arm`` turns a question down with a row of its own: here the turn answers somebody else."""
    await _blocking(fleet, "Ship?")
    failed = _fail_once(monkeypatch, owner_reach._active, "not_armed")
    adapter, call = _chat("other", user_id="somebody else")
    await _ask(adapter, call, {**QUESTION, "blocking": True}, key="other")
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(failed) == 1
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Ship?")]


@pytest.mark.asyncio
async def test_a_failed_row_for_a_dropped_question_does_not_stop_the_tick(fleet, monkeypatch):
    """Raised out of ``tick``, it would restart the watcher, which forgets every question."""
    await _blocking(fleet, "Ship?")
    fleet.door_row("text", "Ship?")  # a hand text about "Ship?" drops it at the next tick; "Pay?" keeps its timer
    fleet.clock.now += 1
    adapter, call = _chat("other", user_id=OWNER)
    await _ask(adapter, call, {**QUESTION, "question": "Pay?", "blocking": True}, key="other")
    failed = _fail_once(monkeypatch, owner_reach._active, "cancelled")
    await fleet.run(7200)
    assert len(failed) == 1
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Pay?"), ("call", "Pay?")]


@pytest.mark.asyncio
async def test_a_failed_row_for_an_answered_question_keeps_the_reach_of_the_others(fleet, monkeypatch):
    """The questions the agent waits for end through ``Asked.closed``."""
    await _blocking(fleet, "Ship?")
    asked = owner_reach.Asked([{"question": "Pay?", "blocking": True}], "other")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id=OWNER)
    await asked.posted(source, SendResult(success=True))
    failed = _fail_once(monkeypatch, owner_reach._active, "cancelled")
    asked.closed()
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(failed) == 1
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Ship?")]


@pytest.mark.asyncio
async def test_a_failed_row_after_a_text_stops_only_that_question(fleet, monkeypatch):
    """Without the row that says how the text went there is no call about it."""
    await _blocking(fleet, "Ship?")
    await _blocking(fleet, "Pay?")
    failed = _fail_once(monkeypatch, owner_reach._active, "texted")
    await fleet.run(7200)
    assert len(failed) == 1
    assert sorted(kind for kind, *_ in fleet.sent) == ["call", "text", "text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("set_back", [False, True])
async def test_a_question_closed_while_it_is_cancelled_gets_one_row(fleet, monkeypatch, set_back):
    """The close lands after ``saw`` or the clock check listed the open questions, before it takes them out."""
    call, ids = await _blocking(fleet, "Ship?")
    reach = owner_reach._active

    class ThenClose(dict):
        closing = False

        def values(self):
            found = list(super().values())
            if found and not self.closing:
                self.closing = True
                call({"close": ids})
            return found

    monkeypatch.setattr(reach, "questions", ThenClose(reach.questions))
    if set_back:
        fleet.clock.set_back = 30
        reach._check_clock()
    else:
        reach.saw("telegram", "message")
    await fleet.settle()
    assert reach.questions == {} and fleet.why() == ["the question was closed"]


@pytest.mark.asyncio
async def test_a_send_waits_for_a_close_that_is_halfway(fleet, monkeypatch):
    """``close`` on its own thread took "Ship?" off the question but has not worded the rest yet (``_close_lock``)."""
    call, (first, _) = await _blocking(fleet, "Ship?", "Pay?")
    reach = owner_reach._active
    survey, door, summary = reach._survey, reach._door, owner_reach._summary
    halfway, sent, closing = threading.Event(), threading.Event(), []

    def slow_summary(asks):
        if closing and threading.current_thread() is closing[0]:
            halfway.set()
            sent.wait(0.5)  # with the lock the send waits for us, so this runs out; without it, it is woken
        return summary(asks)

    def then_half_close(q):
        answer = survey(q)
        if q.busy and not closing:
            closing.append(threading.Thread(target=call, args=({"close": [first]},)))
            closing[0].start()
            assert halfway.wait(10)
        return answer

    async def noted_door(*args):
        sent.set()
        return await door(*args)

    monkeypatch.setattr(owner_reach, "_summary", slow_summary)
    monkeypatch.setattr(reach, "_survey", then_half_close)
    monkeypatch.setattr(reach, "_door", noted_door)
    await fleet.run(TEXT_AFTER_S + 60)
    await asyncio.to_thread(closing[0].join, 10)
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Pay?")]
