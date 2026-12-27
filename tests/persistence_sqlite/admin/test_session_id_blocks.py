"""``take_session_id_block`` on a SQLite home file: a block never holds an id the file's own ``messages`` has given out or
will give out next."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from persistence.core.admin import SESSION_ID_BLOCK
from persistence.core.errors import SessionFileRefused
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import store_for


def _prepared(backend, scope):
    """The profile-repair door of a store that has the session-file pieces: only ``prepare`` gives them."""
    admin = backend.open_profile_repair(scope, read_only=False)
    admin.prepare_session_files()
    return admin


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
    admin = _prepared(backend, scope_a)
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
    admin = _prepared(backend, scope_a)
    assert admin.take_session_id_block("a") == first
    assert admin.session_for_message_id(highest) is None
    assert admin.take_session_id_block("b") == first + SESSION_ID_BLOCK


def test_an_id_the_store_gave_out_and_deleted_still_counts(backend, scope_a):
    """``messages`` never gives an id out twice: its next row follows the deleted one, inside the block a count of
    the rows alone would hand to a session."""
    _plant(backend, scope_a, SESSION_ID_BLOCK + 5, delete=True)
    admin = _prepared(backend, scope_a)
    assert admin.take_session_id_block("a") == 2 * SESSION_ID_BLOCK
    (next_id,) = seed_messages(backend.open(scope_a), "s", {"role": "assistant", "content": "next"})
    assert next_id == 3 * SESSION_ID_BLOCK and admin.session_for_message_id(next_id) is None


@pytest.mark.parametrize("highest", [None, SESSION_ID_BLOCK - 1])
def test_the_store_numbers_its_next_message_above_a_block_it_handed_out(backend, scope_a, highest):
    """A store whose own next id is the block's first one (and a store that never numbered a message) must not give
    that id to a row of its own: the session's file numbers a row with it too."""
    store = backend.open(scope_a)
    if highest is None:
        seed_session(store, "s", "cli")
    else:
        _plant(backend, scope_a, highest)
    admin = _prepared(backend, scope_a)
    assert admin.take_session_id_block("a") == SESSION_ID_BLOCK
    (own,) = seed_messages(store, "s", {"role": "assistant", "content": "next"})
    assert own == 2 * SESSION_ID_BLOCK and admin.session_for_message_id(own) is None
    assert admin.take_session_id_block("b") == 3 * SESSION_ID_BLOCK
    (own,) = seed_messages(store, "s", {"role": "assistant", "content": "after"})
    assert own == 4 * SESSION_ID_BLOCK and admin.session_for_message_id(own) is None


def test_a_handle_on_a_store_without_the_table_names_no_session_and_takes_no_block(backend, scope_a):
    """A store that was never prepared for session files: no open and no verb but ``prepare`` adds the table."""
    seed_session(backend.open(scope_a), "s", "cli")
    with pytest.raises(SessionFileRefused) as refused:
        backend.open_profile_repair(scope_a, read_only=False).take_session_id_block("s")
    assert refused.value.reason == "unprepared"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'session_id_blocks'").fetchall()
    assert backend.open_profile_repair(scope_a, read_only=True).session_for_message_id(SESSION_ID_BLOCK) is None


def test_a_read_only_handle_on_a_profile_with_no_store_names_no_session(backend, scope_a):
    assert backend.open_profile_repair(scope_a, read_only=True).session_for_message_id(SESSION_ID_BLOCK) is None
    assert not store_for(scope_a).exists()


def test_a_recovered_store_keeps_its_blocks_and_numbers_above_them(backend, scope_a, tmp_path):
    """``recover_session_database`` copies and counts the block map, and the recovered file's own id counter starts
    above the blocks: without them it would hand the same range out a second time (operator item 3 on t_6bd54766)."""
    from persistence.sqlite.admin import SQLiteStoreAdmin

    _plant(backend, scope_a, 7)
    admin = _prepared(backend, scope_a)
    assert [admin.take_session_id_block(sid) for sid in ("a", "b")] == [SESSION_ID_BLOCK, 2 * SESSION_ID_BLOCK]
    backend.close()
    output = tmp_path / "recovered.db"
    report = SQLiteStoreAdmin.recover_transcripts(store_for(scope_a), output)
    assert report["complete"] is True and report["verification"]["table_counts"]["session_id_blocks"] == 2
    with closing(sqlite3.connect(output)) as conn:
        assert conn.execute("SELECT first_id, session_id FROM session_id_blocks ORDER BY first_id").fetchall() == [
            (SESSION_ID_BLOCK, "a"), (2 * SESSION_ID_BLOCK, "b")]
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s', 'user', 'next', 3.0)")
        assert conn.execute("SELECT MAX(id) FROM messages").fetchone()[0] == 3 * SESSION_ID_BLOCK


def test_a_store_older_than_the_block_table_recovers_complete(backend, scope_a, tmp_path):
    from persistence.sqlite.admin import SQLiteStoreAdmin

    _plant(backend, scope_a, 7)
    backend.close()
    report = SQLiteStoreAdmin.recover_transcripts(store_for(scope_a), tmp_path / "recovered.db")
    assert report["complete"] is True and report["copy"]["session_id_blocks"]["status"] == "missing"
