"""``take_session_id_block`` on a SQLite home file: a block never holds an id the file's own ``messages`` has given out or
will give out next."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from persistence.core.admin import SESSION_ID_BLOCK
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import store_for


def _plant(backend, scope, message_id: int, *, delete: bool = False) -> None:
    """Give the store's ``messages`` the row id ``message_id``, as a store that long has; with ``delete`` the row goes
    again and only the id counter remembers it."""
    store = backend.open(scope)
    seed_session(store, "s", "cli")
    seed_messages(store, "s", {"role": "user", "content": "first"})
    with closing(sqlite3.connect(store_for(scope))) as conn:
        conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, 's', 'user', 'late', 2.0)",
                     (message_id,))
        if delete:
            conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        conn.commit()


def test_two_blocks_are_one_block_apart(backend, scope_a):
    admin = backend.open_profile_repair(scope_a, read_only=False)
    assert [admin.take_session_id_block(sid) for sid in ("a", "b", "c")] == [
        SESSION_ID_BLOCK, 2 * SESSION_ID_BLOCK, 3 * SESSION_ID_BLOCK]
    assert SESSION_ID_BLOCK == 16_777_216


@pytest.mark.parametrize("highest, first", [
    (SESSION_ID_BLOCK - 1, SESSION_ID_BLOCK),
    (SESSION_ID_BLOCK, 2 * SESSION_ID_BLOCK),          # the id that opens a block lies in it
    (SESSION_ID_BLOCK + 5, 2 * SESSION_ID_BLOCK),
    (3 * SESSION_ID_BLOCK + 1, 4 * SESSION_ID_BLOCK),
])
def test_the_first_block_starts_above_the_highest_message_id(backend, scope_a, highest, first):
    _plant(backend, scope_a, highest)
    admin = backend.open_profile_repair(scope_a, read_only=False)
    assert admin.take_session_id_block("a") == first
    assert admin.session_for_message_id(highest) is None
    assert admin.take_session_id_block("b") == first + SESSION_ID_BLOCK


def test_an_id_the_store_gave_out_and_deleted_still_counts(backend, scope_a):
    """``messages`` never gives an id out twice: its next row follows the deleted one, inside the block a count of
    the rows alone would hand to a session."""
    _plant(backend, scope_a, SESSION_ID_BLOCK + 5, delete=True)
    admin = backend.open_profile_repair(scope_a, read_only=False)
    assert admin.take_session_id_block("a") == 2 * SESSION_ID_BLOCK
    (next_id,) = seed_messages(backend.open(scope_a), "s", {"role": "assistant", "content": "next"})
    assert next_id == SESSION_ID_BLOCK + 6 and admin.session_for_message_id(next_id) is None


def test_a_read_only_handle_on_a_profile_with_no_store_names_no_session(backend, scope_a):
    assert backend.open_profile_repair(scope_a, read_only=True).session_for_message_id(SESSION_ID_BLOCK) is None
    assert not store_for(scope_a).exists()
