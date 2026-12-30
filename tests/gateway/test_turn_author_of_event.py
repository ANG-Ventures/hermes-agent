"""``inbound_record.turn_author``: whose words the turn this context runs holds. Names and ids are invented."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.turn_author import parse_turn_author
from gateway.config import Platform
from gateway.inbound_record import turn_author
from gateway.platforms.event import MessageEvent
from gateway.queue_mgmt import merge_user_events
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from gateway.session_api_turn import api_execution, prepare_api_execution
from gateway.session_authority import admission_row
from gateway.session_context import scoped_turn_actor
from gateway.session_contract import SessionRef
from gateway.session_ingress import admission_author, execute_admission
from gateway.turn_context import TurnContext
from plugins.memory.mem0.attribution import header
from tests.gateway.test_automation_notification_category import _native_owner

DANA = {"id": "U1", "name": "Dana Example", "is_bot": False}


def _event(user_id="U1", name="Dana Example", **kwargs):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="g", chat_type="group", user_id=user_id, user_name=name)
    return MessageEvent(**{"text": "hello", "source": source, **kwargs})


def _handed_to_agent(event, api=None, stamped=None):
    """What the real runner hands the agent for *event*'s turn."""
    seen = {}
    agent = SimpleNamespace(run_conversation=lambda message, *, turn_author=None, **kw: seen.update(author=turn_author) or {})
    turn = TurnRunner(SimpleNamespace(session_authority=None, _consume_pending_native_image_paths=lambda key: []),
                      TurnContext(message="hello", session_id="s", session_key="k", _run_still_current=lambda: True,
                                  source=event.source))
    slot = SimpleNamespace(running_follow_up=lambda e: nullcontext())
    tokens = api_execution.set(api), admission_author.set(stamped)
    try:
        with scoped_turn_actor(event, slot):
            turn._run_conversation_with_approval(agent, [], None, None, None)
    finally:
        api_execution.reset(tokens[0])
        admission_author.reset(tokens[1])
    return seen["author"], agent._turn_authored


def test_one_sender():
    assert _handed_to_agent(_event()) == (DANA, False)


def test_a_notice_is_not_authored():
    assert _handed_to_agent(_event(internal=True))[1] is False


def _prepared(api_turn):
    """What the real API preparation binds for an admission with this ``api_turn_v1`` (None: a queued notice)."""
    ref = SimpleNamespace(session_id="s")
    payload = {"text": "hello", **({"api_turn_v1": api_turn} if api_turn else {})}
    authority = SimpleNamespace(sessions={"s": None})
    with (patch("gateway.session_api_turn.check_api_turn", return_value=None),
          patch("gateway.session_api_turn.api_settings", return_value={})):
        return prepare_api_execution(authority, ref, payload)


@pytest.mark.parametrize("history", [[], None])   # None: the request runs on the session's stored history
@pytest.mark.parametrize("author", [DANA, None])
def test_an_api_request_is_authored_although_internal(author, history):
    api = _prepared({"history": history, "settings": {}, "turn_author": author})
    assert _handed_to_agent(_event(internal=True), api=api) == (author, True)


def test_a_notice_queued_on_an_api_session_is_not_authored():
    api = _prepared(None)
    assert _handed_to_agent(_event(internal=True), api=api) == (None, False)


def test_a_bots_delivery_is_authored_and_a_notice_in_its_session_is_not():
    bot = {"id": "bot:relay", "name": "relay", "is_bot": True}
    assert _handed_to_agent(_event(internal=True, metadata={"turn_author": bot}), stamped=bot) == (bot, True)
    assert _handed_to_agent(_event(internal=True), stamped=bot) == (bot, False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("stamped", [True, False])
async def test_a_bots_delivery_to_a_handed_off_chat_keeps_its_author_through_the_native_row(tmp_path, monkeypatch, stamped):
    """The Bot Chat was handed to a messaging chat: the delivery is stored on that chat's native route and run from it."""
    bot = {"id": "bot:relay", "name": "Relay", "is_bot": True}
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    ran = []

    async def run_turn(event):
        ran.append(_handed_to_agent(event, stamped=admission_author.get()))
        return ""

    try:
        event = MessageEvent(text="I ordered gloves", source=source, internal=True,
                             metadata={**metadata, **({"turn_author": bot} if stamped else {})})
        receipt = await authority.admit_automation(adapter, event, "bot:1")
        row = admission_row(authority.persistence.admissions.get(admission_id=receipt.admission_id))
        assert "native_text_v1" in row["payload"]
        monkeypatch.setattr(runner, "_handle_message", run_turn)
        ref = SessionRef(authority.profile_id, authority.logical_owner(metadata["gateway_session_id"]))
        await execute_admission(authority, ref, {**row, "owner_epoch": authority.epoch, "generation": 1})
    finally:
        runner.session_store.close_all_db_handles()
    [(author, authored)] = ran
    assert authored is stamped and (author == bot) is stamped


def test_an_observed_group_keeps_the_sender_the_event_knows():
    event = _event(None, None)
    event.user_id, event.user_name = "U1", "Dana Example"
    assert _handed_to_agent(event) == (DANA, False)


def test_a_merged_queue_release_names_every_sender_and_no_single_id():
    merged = merge_user_events([_event(), _event("U2", "Lee"), _event()])
    assert _handed_to_agent(merged)[0] == {
        "id": None, "name": "Dana Example and Lee", "names": ["Dana Example", "Lee"],
        "senders": [("U1", "Dana Example"), ("U2", "Lee")], "is_bot": False}
    assert _handed_to_agent(merge_user_events([_event(), _event()]))[0] == DANA


def test_a_bot_in_a_merged_release_stands_behind_the_people():
    """In "bot Relay and Lee" Lee would read as a bot."""
    relay = _event("B1", "Relay")
    relay.source.is_bot = True
    assert _handed_to_agent(merge_user_events([relay, _event("U2", "Lee")]))[0]["name"] == "Lee and bot Relay"


def test_no_bound_event_reads_the_source():
    assert turn_author(None, _event().source) == (DANA, False)


def test_a_large_merged_group_keeps_every_name_past_the_field_cap():
    names = [f"Example Person Number {n:02d} Of Staff" for n in range(7)]
    author, _ = _handed_to_agent(merge_user_events([_event(f"U{n}", name) for n, name in enumerate(names)]))
    line = header("telegram", parse_turn_author(author))   # build_turn_context parses what the runner hands over
    assert line == f"Telegram, sender {' and '.join(names)}"


def test_a_batch_replayed_after_a_restart_still_names_everyone_when_it_merges_again():
    replayed = merge_user_events([_event(), _event("U2", "Lee")])
    replayed._senders = json.loads(json.dumps(replayed._senders))
    merged = merge_user_events([replayed, _event("U3", "Kim")])
    assert _handed_to_agent(merged)[0]["names"] == ["Dana Example", "Lee", "Kim"]
