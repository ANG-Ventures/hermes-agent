"""The control verb ``note`` with ``records.owed_wakes`` on: only a chat the conversation store holds (t_138bf671).

Same lookup as the verb ``wake`` (``_control_source``), so the two can never answer differently for one address.
"""
import asyncio
from dataclasses import replace

import pytest

from gateway import session_note as sn
from gateway.control_address import AddressRefused
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401
from hermes_cli import conversations


@pytest.fixture
def board(request):
    return request.getfixturevalue("rig")


def _note(board, **address):
    params = dict(platform="telegram", chat_id="chat-1", chat_type="group", text="line", user_id="member")
    return asyncio.run(sn.accept(board.runner(), {**params, **address}))


def test_a_chat_the_store_holds_gets_the_note(board):
    assert _note(board)["session_key"] == board.entry.session_key


def test_a_chat_without_a_conversation_is_refused(board):
    """It has a session, so the old lookup found one."""
    board.store.get_or_create_session(replace(board.entry.origin, chat_id="unrecorded"))
    with pytest.raises(AddressRefused, match="StoredRouteGone"):
        _note(board, chat_id="unrecorded")


def test_a_request_that_names_no_member_is_not_given_one(board):
    with pytest.raises(AddressRefused, match="StoredRouteGone"):
        _note(board, user_id="")


def test_a_chat_whose_session_now_runs_in_another_chat_is_refused(board):
    asked = board.store.get_or_create_session(replace(board.entry.origin, chat_id="asked"))
    other = board.store.get_or_create_session(replace(board.entry.origin, chat_id="other"))
    conversations.upsert(other.origin, profile="default", session_key=other.session_key,
                         session_id=asked.session_id)   # /resume of it in another chat
    with pytest.raises(AddressRefused, match="StoredRouteGone"):
        _note(board, chat_id="asked")


def test_a_merged_chats_note_goes_to_the_survivor(board):
    source = replace(board.entry.origin, user_id="survivor")
    survivor = board.store.get_or_create_session(source)
    cid = conversations.upsert(source, profile="default", session_key=survivor.session_key,
                               session_id=survivor.session_id)
    assert conversations.merge(board.cid, cid)
    assert _note(board)["session_key"] == survivor.session_key
