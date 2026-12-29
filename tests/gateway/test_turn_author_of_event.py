"""``inbound_record.turn_author``: whose words the turn this context runs holds. Names and ids are invented."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.inbound_record import turn_author
from gateway.platforms.event import MessageEvent
from gateway.queue_mgmt import merge_user_events
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from gateway.session_api_turn import api_execution
from gateway.session_context import scoped_turn_actor
from gateway.session_ingress import admission_author
from gateway.turn_context import TurnContext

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


@pytest.mark.parametrize("author", [DANA, None])
def test_an_api_request_is_authored_although_internal(author):
    api = {"history": [], "turn_author": author, "content": "hello"}
    assert _handed_to_agent(_event(internal=True), api=api) == (author, True)


def test_a_notice_queued_on_an_api_session_is_not_authored():
    api = {"history": None, "turn_author": None, "content": "hello"}
    assert _handed_to_agent(_event(internal=True), api=api) == (None, False)


def test_a_bots_delivery_is_authored_and_a_notice_in_its_session_is_not():
    bot = {"id": "bot:relay", "name": "relay", "is_bot": True}
    assert _handed_to_agent(_event(internal=True, metadata={"turn_author": bot}), stamped=bot) == (bot, True)
    assert _handed_to_agent(_event(internal=True), stamped=bot) == (bot, False)


def test_an_observed_group_keeps_the_sender_the_event_knows():
    event = _event(None, None)
    event.user_id, event.user_name = "U1", "Dana Example"
    assert _handed_to_agent(event) == (DANA, False)


def test_a_merged_queue_release_names_every_sender_and_no_single_id():
    merged = merge_user_events([_event(), _event("U2", "Lee"), _event()])
    assert _handed_to_agent(merged)[0] == {"id": None, "name": "Dana Example and Lee", "is_bot": False}
    assert _handed_to_agent(merge_user_events([_event(), _event()]))[0] == DANA


def test_no_bound_event_reads_the_source():
    assert turn_author(None, _event().source) == (DANA, False)
