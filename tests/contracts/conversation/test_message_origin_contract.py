"""Contract cases for ``NewMessage.origin``: stored, returned by every row read and the replay projection, kept by a compaction and an in-place rewrite, dropped by a rewrite that folds another author's message in, and refused when unknown."""

from __future__ import annotations

from dataclasses import replace

import pytest

from persistence.conversation.messages import ConversationRequest, NewMessage, RowDisposition, TranscriptRead, TranscriptView
from persistence.conversation.sessions import NewSession

SID = "origin-contract"


@pytest.fixture
def store(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SID, "cli"))
    return store


def _origins(store, **read) -> list:
    return [row.origin for row in store.messages.read_transcript(SID, TranscriptRead(**read))]


def test_an_origin_is_stored_and_read_back(store):
    store.messages.append(SID, NewMessage("user", "one", timestamp=1.0, origin="human"))
    store.messages.append_batch(SID, [NewMessage("assistant", "a", timestamp=2.0), NewMessage("user", "two", timestamp=3.0, origin="wake")])
    assert _origins(store) == ["human", None, "wake"]
    rows = [row.as_wire_row() for row in store.messages.read_transcript(SID)]
    # CONTRACT: a row without an origin has no key, so what readers of such a row receive is unchanged.
    assert [row.get("origin", "absent") for row in rows] == ["human", "absent", "wake"]
    replay = [m.as_openai_message() for m in store.messages.read_conversation(SID)]
    assert [m.get("origin", "absent") for m in replay] == ["human", "absent", "wake"]
    assert [NewMessage.from_live(m).origin for m in replay] == ["human", None, "wake"]


@pytest.mark.parametrize("write", ["append", "append_batch"])
def test_an_unknown_origin_is_refused_and_nothing_is_written(store, write):
    bad = NewMessage("user", "x", origin="person")
    with pytest.raises(ValueError):
        store.messages.append(SID, bad) if write == "append" else store.messages.append_batch(SID, [NewMessage("user", "ok"), bad])
    assert store.messages.count_all() == 0


def test_a_compaction_keeps_the_origin_of_the_rows_it_carries(store):
    store.messages.append_batch(SID, [NewMessage("user", "one", timestamp=1.0, origin="human"), NewMessage("assistant", "a", timestamp=2.0),
                                      NewMessage("user", "two", timestamp=3.0, origin="wake")])
    live = [m.as_openai_message() for m in store.messages.read_conversation(SID, ConversationRequest(include_row_ids=True))]
    store.messages.compact(SID, [NewMessage("user", "summary", compressed_summary=True, origin="summary"), NewMessage.from_live(live[2])])
    assert _origins(store) == ["summary", "wake"]
    assert "human" in _origins(store, view=TranscriptView.ALL)


def test_the_ownership_version_does_not_depend_on_it(store):
    result = store.messages.append_batch(SID, [NewMessage("user", "same", timestamp=1.0), NewMessage("user", "same", timestamp=2.0, origin="human")])
    assert result.outcomes[0].db_row_snapshot == result.outcomes[1].db_row_snapshot


def test_a_rewrite_in_place_keeps_it_until_another_message_is_folded_in(store):
    outcome = store.messages.append_batch(SID, [NewMessage("user", "one", timestamp=1.0, origin="wake")]).outcomes[0]
    edit = NewMessage("user", "one, redacted", repair_target=outcome.id, db_row_snapshot=outcome.db_row_snapshot, message_uid=outcome.message_uid)
    outcome = store.messages.append_batch(SID, [edit]).outcomes[0]
    assert outcome.disposition is RowDisposition.REPAIRED and _origins(store) == ["wake"]
    folded = replace(edit, content="one\n\nship it", db_row_snapshot=outcome.db_row_snapshot, absorbed_message_uids=("f" * 32,))
    store.messages.append_batch(SID, [folded])
    # CONTRACT: the row now holds two authors' words, so it takes the caller's origin: none.
    assert _origins(store) == [None]


def test_reordering_the_absorbed_uids_folds_nothing_in(store):
    a, b, c = "a" * 32, "b" * 32, "c" * 32
    row = NewMessage("user", "one", timestamp=1.0, origin="wake", absorbed_message_uids=(a, b))
    outcome = store.messages.append_batch(SID, [row]).outcomes[0]
    edit = NewMessage("user", "one, redacted", repair_target=outcome.id, db_row_snapshot=outcome.db_row_snapshot,
                      message_uid=outcome.message_uid, absorbed_message_uids=(b, a))
    outcome = store.messages.append_batch(SID, [edit]).outcomes[0]
    assert outcome.disposition is RowDisposition.REPAIRED and _origins(store) == ["wake"]
    store.messages.append_batch(SID, [replace(edit, db_row_snapshot=outcome.db_row_snapshot, absorbed_message_uids=(b, a, c))])
    assert _origins(store) == [None]


def test_a_rewrite_that_joined_a_row_without_a_uid_takes_the_callers_origin(store):
    outcome = store.messages.append_batch(SID, [NewMessage("user", "one", timestamp=1.0, origin="wake")]).outcomes[0]
    joined = NewMessage("user", "one\n\nship it", repair_target=outcome.id, db_row_snapshot=outcome.db_row_snapshot,
                        message_uid=outcome.message_uid, merged_turn=True)
    outcome = store.messages.append_batch(SID, [joined]).outcomes[0]
    # CONTRACT: no uid records the join, so the caller says so; the row then takes the caller's origin: none.
    assert outcome.disposition is RowDisposition.REPAIRED and _origins(store) == [None]
    assert NewMessage.from_live({"role": "user", "content": "x", "_merged_turn_prefix": ""}).merged_turn
