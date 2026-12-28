"""Contract cases for the fork's message verbs and arguments (gateway wakes, steer redelivery, voice notes, served prompts)."""

from __future__ import annotations

import pytest

from persistence.conversation.messages import ConversationRequest, NewMessage, TranscriptRead, TranscriptView
from persistence.conversation.sessions import NewSession
from session_rules.fork_markers import OVERSIZED_USER_PROMPT, STEER_ORIGIN_HEADER, UNANSWERED_VOICE_NOTE_KEY

SID = "fork-verbs"


@pytest.fixture
def store(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SID, "cli", session_key="key-1"))
    return store


def _user(store, content="ask", **fields):
    return store.messages.append(SID, NewMessage("user", content, **fields))


def _row(store, message_id):
    (row,) = store.messages.get_messages_by_ids(SID, [message_id])
    return row


def test_rows_are_read_by_id_and_by_uid(store):
    first = _user(store, "one", message_uid="uid-1", api_content="sent one")
    second = store.messages.append(SID, NewMessage("assistant", "two", message_uid="uid-2"))
    assert [row.content for row in store.messages.get_messages_by_ids(SID, [second, first, 9999])] == ["one", "two"]
    assert store.messages.active_user_row_by_message_uid(SID, "uid-1") == (first, "one", "sent one")
    assert store.messages.active_user_row_by_message_uid(SID, "uid-2") is None, "an assistant row is no user row"
    store.messages.deactivate_message(SID, first)
    assert store.messages.get_messages_by_ids(SID, [first]) == ()
    assert store.messages.active_user_row_by_message_uid(SID, "uid-1") is None


def test_a_wake_needle_matches_a_whole_word_of_a_user_row(store):
    _user(store, "Event: X:g10\nnext", timestamp=1_800_000_000.0)
    contains = store.messages.user_message_contains
    assert contains([SID], "Event: X:g10") is True
    assert contains([SID], "Event: X:g1") is False, "a longer id is another event"
    assert contains([], "Event: X:g10", session_key="key-1") is True
    assert contains([SID], "Event: X:g10", since=1_900_000_000.0) is False
    assert contains([SID], "") is False


def test_a_flagged_row_does_not_count_as_a_delivered_platform_message(store):
    note = _user(store, "voice", platform_message_id="42", display_metadata={UNANSWERED_VOICE_NOTE_KEY: True})
    has = store.messages.has_platform_message_id
    assert has(SID, "42") is True and has(SID, "42", unless_flag=UNANSWERED_VOICE_NOTE_KEY) is False
    assert store.messages.active_user_row_ids_flagged(SID, "42", UNANSWERED_VOICE_NOTE_KEY) == (note,)
    assert store.messages.active_user_row_ids_flagged(SID, "42", "other") == ()
    # The live replay leaves the unanswered note out; the restart redelivery runs it as its own turn.
    assert [m.content for m in store.messages.read_conversation(SID, ConversationRequest(repair_alternation=True))] == []


def test_a_platform_message_is_known_to_the_store_whatever_its_session(store):
    store.sessions.create(NewSession("other", "cli"))
    store.messages.append("other", NewMessage("user", "hi", platform_message_id="42"))
    _user(store, "voice", platform_message_id="43", display_metadata={UNANSWERED_VOICE_NOTE_KEY: True})
    knows = store.messages.knows_platform_message_id
    assert [knows(id_, unless_flag=UNANSWERED_VOICE_NOTE_KEY) for id_ in ("42", "4", "43")] == [True, False, False]


def test_a_platform_message_is_known_for_a_bot_only_by_a_session_that_names_it(store):
    store.sessions.create(NewSession("theirs", "discord", transport_profile="work"))
    store.messages.append("theirs", NewMessage("user", "hi", platform_message_id="42"))
    _user(store, "no bot named", platform_message_id="43")
    found = {(id_, bot): store.messages.knows_platform_message_id(
        id_, unless_flag=UNANSWERED_VOICE_NOTE_KEY, transport_profile=bot) for id_ in ("42", "43") for bot in ("work", "default")}
    assert found == {("42", "work"): True, ("42", "default"): False, ("43", "work"): False, ("43", "default"): False}


def test_a_steered_message_is_found_by_the_id_in_its_origin_header(store):
    _user(store, f'{STEER_ORIGIN_HEADER}\n{{"message_id": "77", "chat": 1}}\n\nhello')
    _user(store, "the prompt", display_kind="steer", api_content=f'{STEER_ORIGIN_HEADER}\n{{"message_id": 78, "chat": 1}}')
    _user(store, 'quoted {"message_id": "79"}')
    first, second = (f'{STEER_ORIGIN_HEADER}\n{{"message_id": "{mid}"}}\n\nsee {{"message_id": "82"}}' for mid in ("80", "81"))
    _user(store, f"[Mon 2026-12-28 01:47:42 PST] {first}\n{second}")  # a leftover turn: two steers, dated
    has = store.messages.has_steered_platform_message_id
    assert [has(SID, mid) for mid in ("77", "78", "80", "81")] == [True] * 4
    assert [has(SID, mid) for mid in ("79", "7", "82")] == [False] * 3


def test_metadata_patches_land_with_the_write_they_ride_on(store):
    row = _user(store, "ask", api_content="sent", display_metadata={"a": 1})
    assert store.messages.set_user_message_content(SID, row, "edited", display_metadata_patch={"b": 2}) is True
    assert (_row(store, row).content, _row(store, row).api_content, _row(store, row).display_metadata) == ("edited", "sent", {"a": 1, "b": 2})
    assert store.messages.set_user_message_content(SID, row, "again", clear_api_content=True) is True
    assert _row(store, row).api_content is None
    assert store.messages.set_message_api_content(SID, row, "not the content", "x", {"c": 3}) is False
    assert store.messages.set_message_api_content(SID, row, "again", "wire", {"a": None}) is True
    assert (_row(store, row).api_content, _row(store, row).display_metadata) == ("wire", {"b": 2})


def test_an_oversized_prompt_is_restored_on_display_reads_only(store):
    _user(store, "note: " + OVERSIZED_USER_PROMPT, display_metadata={"withheld_prompt": "the long original"})
    shown = store.messages.read_transcript(SID, TranscriptRead(view=TranscriptView.DISPLAY))
    assert [row.content for row in shown] == ["note: the long original"]
    assert [m.content for m in store.messages.read_conversation(SID)] == ["note: " + OVERSIZED_USER_PROMPT]


def test_a_batch_append_accepts_the_recency_recompute(store):
    result = store.messages.append_batch(SID, [NewMessage("user", "q"), NewMessage("assistant", "a")], recompute_last_active=True)
    assert [row.content for row in store.messages.get_messages_by_ids(SID, [o.id for o in result.outcomes])] == ["q", "a"]
