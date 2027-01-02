"""His answer by text to a chat question: the code in the text, and the ``owner-answer`` verb that brings his words back."""

import asyncio
from types import SimpleNamespace

import pytest

from approval import clarify_gateway
from gateway import ask_store, ask_taps, owner_reach, owner_reach_answers
from gateway.config import Platform
from gateway.owner_reach import TEXT_AFTER_S
from gateway.platforms.base import SendResult
from gateway.session import SessionSource
from tests.gateway import test_owner_reach
from tests.gateway.test_owner_reach import SOURCE

fleet = test_owner_reach.fleet  # the fixture

WORDS = "q12: No, the OTHER one\n(call me)"


class Runner:
    def __init__(self):
        self.woken, self.result = [], {"delivered": True, "error": ""}

    async def _deliver_control_wake(self, params):
        self.woken.append(params)
        return self.result


def text(words=WORDS, ref="gvoice:m1", **extra):
    return {"ref": ref, "words": words, "live": True, **extra}


async def _asked(fleet, monkeypatch, *, source=SOURCE, wait=True):
    """A question whose text went out. -> (reach, asked, the agent's wait)"""
    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    await fleet.run(60)
    clarify_gateway.register("c1", "s1", "Ship it?", ["Yes", "No"], authority={})
    waiter = asyncio.create_task(asyncio.to_thread(clarify_gateway.wait_for_response, "c1", 30 if wait else 0.01))
    asked = owner_reach.Asked([{"question": "Ship it?", "blocking": True}], "s1")
    asked.since = fleet.clock()
    await asked.posted(source, SendResult(success=True, message_id="55"), clarify_id="c1")
    if not wait:
        assert await waiter is None
        asked.expired()
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]
    return reach, asked, waiter


@pytest.mark.asyncio
async def test_the_text_carries_a_code_and_his_words_end_the_wait(fleet, monkeypatch):
    _, asked, waiter = await _asked(fleet, monkeypatch)
    row = next(r for r in fleet.ledger() if r["event"] == "would_text")
    assert row["code"] == "Q11"
    runner = Runner()
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["delivered"] is True
    answer = await waiter
    assert answer.startswith(WORDS + "\n") and "ref gvoice:m1" in answer and runner.woken == []
    asked.closed()
    await fleet.run(3600)
    assert [kind for kind, *_ in fleet.sent] == ["text"]  # no call
    # the same text again is done; a new one finds the question closed
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["delivered"] is True
    late = await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text(ref="gvoice:m2")]})
    assert late["closed"] is True and late["delivered"] is False and runner.woken == []


@pytest.mark.asyncio
async def test_after_the_wait_his_words_wake_the_chat_and_stop_the_call(fleet, monkeypatch):
    await _asked(fleet, monkeypatch, wait=False)
    runner = Runner()
    runner.result = {"delivered": False, "error": "downgraded"}
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["delivered"] is False
    runner.result = {"delivered": True}
    for _ in range(2):  # the reader asks again when it did not hear the answer
        assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["delivered"] is True
    assert len(runner.woken) == 2
    wake = runner.woken[-1]
    assert (wake["platform"], wake["chat_id"], wake["user_id"], wake["scope_id"], wake["chat_type"]) == ("discord", "7", "42", "9", "dm")
    assert WORDS in wake["text"] and "ref gvoice:m1" in wake["text"] and "Ship it?" in wake["text"]
    await fleet.run(3600)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
async def test_a_restart_keeps_the_code(fleet, monkeypatch):
    await _asked(fleet, monkeypatch, wait=False)
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    runner = Runner()
    await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]})
    assert len(runner.woken) == 1
    assert owner_reach_answers.next_code(fleet.ledger()) == "Q12"


@pytest.mark.asyncio
async def test_a_question_withdrawn_after_a_restart_closes_its_code(fleet, monkeypatch):
    monkeypatch.setattr(owner_reach, "_closed", set())
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    await fleet.run(60)
    asked = owner_reach.Asked([{"question": "Ship it?", "blocking": True, "ref": ref} for ref in ("r1", "r2")], "s1")
    asked.since = fleet.clock()
    await asked.posted(SOURCE, SendResult(success=True, message_id="55"))
    await fleet.run(TEXT_AFTER_S + 60)
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    runner = Runner()
    for closing in (("s1", ["r1"]), ("s2", ["r2"])):  # one of two is still open; another chat's
        owner_reach.close(*closing)
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["delivered"] is True
    for _ in range(2):
        owner_reach.close("s1", ["r2"])
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text(ref="gvoice:m2")]}))["closed"] is True
    assert len(runner.woken) == 1 and [r["event"] for r in fleet.ledger()].count("code_closed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["tap", "reply"])
async def test_an_answer_on_the_card_closes_the_code(fleet, monkeypatch, tmp_path, how):
    monkeypatch.setattr(owner_reach, "_closed", set())
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    await fleet.run(60)
    question = {"question": "Ship it?", "blocking": True, "ref": "r1", "choices": ["Yes", "No"], "irreversible": False}
    asked = owner_reach.Asked([question], "s1")
    asked.since = fleet.clock()
    await asked.posted(SOURCE, SendResult(success=True, message_id="55"))
    await fleet.run(TEXT_AFTER_S + 60)
    record = {**ask_store.new_record([question], user_id="42", session_key="s1"), "channel_id": "7", "message_id": "55"}
    path = tmp_path / "asks" / f"{record['id']}.json"
    ask_store.write(path, record)
    if how == "tap":
        ask_taps.answer(path, 0, 0)
    else:
        assert ask_taps._close_replied(SimpleNamespace(_asks_dir=path.parent), "55", "42", "7")
    runner = Runner()
    assert (await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [text()]}))["closed"] is True
    assert runner.woken == []


@pytest.mark.asyncio
async def test_a_proven_text_ends_the_wait_with_an_unproven_one_beside_it(fleet, monkeypatch):
    _, _, waiter = await _asked(fleet, monkeypatch)
    runner = Runner()
    sms = text("Q11 no", ref="gvoice:m0", live=False, note="a carrier SMS")
    try:
        await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [sms, text()]})
        assert runner.woken == []
    finally:
        clarify_gateway.resolve_gateway_clarify("c1", "nothing ended it")
    answer = await waiter
    assert WORDS + "\n[the owner's text" in answer and "[a text message, word for word; ref gvoice:m0; a carrier SMS]" in answer


def test_the_wake_goes_through_the_bot_that_got_the_question(tmp_path):
    """A chat of team_b's bot whose turns run in ``default``, which has no Discord bot of its own."""
    from gateway.control_address import AddressRefused, control_address
    from gateway.session_identity import RoutingIdentity
    source = SessionSource(Platform.DISCORD, "999", chat_type="channel", user_id="42", profile="default")
    source._identity = RoutingIdentity("team_b", "default", tmp_path, tmp_path)
    bot = SimpleNamespace(supports_async_delivery=True, handle_message=None)
    runner = SimpleNamespace(_kanban_route_adapter=lambda platform, profile: {"team_b": bot}.get(profile))
    origin = {**owner_reach_answers.origin_of(source, "default"), "text": "x"}
    address = control_address(runner, origin)
    assert (address.adapter, address.profile) == (bot, "default")
    with pytest.raises(AddressRefused):
        control_address(runner, {**origin, "transport_profile": ""})


@pytest.mark.asyncio
async def test_a_text_of_an_unproven_sender_ends_no_wait(fleet, monkeypatch):
    _, _, waiter = await _asked(fleet, monkeypatch)
    runner = Runner()
    unmarked = {"ref": "gvoice:m2", "words": "yes"}
    for unproven in (text(live=False, note="a carrier SMS"), text(ref="gvoice:m3", live="false"), unmarked):
        await owner_reach_answers.accept(runner, {"code": "Q11", "texts": [unproven]})
    assert not waiter.done() and "a carrier SMS" in runner.woken[0]["text"] and len(runner.woken) == 3
    for wake in runner.woken:  # it still waits, and the words may not be his
        assert "no longer wait" not in wake["text"] and "act on them" not in wake["text"] and "the owner's text" not in wake["text"]
    clarify_gateway.resolve_gateway_clarify("c1", "x")
    await waiter


@pytest.mark.asyncio
async def test_an_unknown_code_and_a_question_answered_in_the_chat_are_closed(fleet, monkeypatch):
    _, asked, waiter = await _asked(fleet, monkeypatch)
    clarify_gateway.resolve_gateway_clarify("c1", "Yes")
    await waiter
    asked.closed()
    runner = Runner()
    for code in ("Q11", "Q99"):
        assert (await owner_reach_answers.accept(runner, {"code": code, "texts": [text()]}))["closed"] is True
    assert runner.woken == []


@pytest.mark.asyncio
async def test_his_text_is_the_result_of_the_agents_question(fleet, monkeypatch):
    """Through the real turn runner: it says which wait an answer ends."""
    from tests.gateway.test_owner_reach_faults import _CardAdapter, async_wait_until, clarify_runner
    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    monkeypatch.setattr(owner_reach.time, "time", fleet.clock)
    await fleet.run(60)

    async def card():
        return SendResult(success=True, message_id="55")
    runner = clarify_runner(_CardAdapter(card), asyncio.get_running_loop(), monkeypatch, timeout=3600)
    runner._ctx.source, runner._approval_owner = SOURCE, None
    turn = asyncio.create_task(asyncio.to_thread(runner._clarify_callback_sync, [
        {"qid": "q0", "question": "Ship?", "choices": ["yes", "no"], "multi_select": False, "blocking": True}]))
    await async_wait_until(lambda: reach.questions, timeout=30)
    await fleet.run(TEXT_AFTER_S + 60)
    try:
        await owner_reach_answers.accept(Runner(), {"code": "Q11", "texts": [text()]})
        reply = await asyncio.wait_for(asyncio.shield(turn), 10)
    finally:
        clarify_gateway.clear_session("sk-fallback")  # else a failure here waits out the hour
    assert reply["answers"]["q0"].startswith(WORDS) and not reach.questions and not reach.coded


@pytest.mark.parametrize("source, kind, thread", [
    (SessionSource(Platform.DISCORD, "7", chat_type="channel", prospective_thread_id="8"), "thread", "8"),
    (SessionSource(Platform.DISCORD, "8", chat_type="thread", thread_id="8"), "thread", "8"),
    (SessionSource(Platform.TELEGRAM, "7", chat_type="dm"), "dm", None)])
def test_the_wake_goes_to_the_session_that_asked(source, kind, thread):
    from gateway.session import build_session_key
    origin = owner_reach_answers.origin_of(source, "default")
    assert (origin["chat_type"], origin.get("thread_id")) == (kind, thread)
    again = SessionSource(source.platform, origin["chat_id"], chat_type=kind, thread_id=thread)
    assert build_session_key(again) == build_session_key(source)


def test_the_verb_answers_on_the_socket_thread(monkeypatch):
    async def run():
        monkeypatch.setattr(owner_reach, "_active", None)
        handler = owner_reach_answers.verb(SimpleNamespace(), asyncio.get_running_loop())
        return await asyncio.to_thread(handler, {"code": "Q11", "texts": [text()]})
    assert asyncio.run(run()) == {"delivered": False, "error": "owner reach is off"}
