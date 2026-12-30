"""The message rows of deleted chats, taken out in short writes.

Taking one row out of the search indexes costs about 2 ms, and a chat can hold 100,000 rows. So the transaction that
deletes a chat removes its ``sessions`` row and leaves its ``messages`` rows behind under a mark
(``DELETED_ROWS_PREFIX``), which also keeps the id from being used again (trigger ``sessions_deleted_rows_guard``);
the rows go after it, a step at a time, off the write lock for as long as each step was on it. From the first commit on no
reader finds them: a listing or a search joins ``sessions``, and a read by session id asks for that row
(``conversation.messages._none_when_deleted``). The marks are durable, so any process finishes what another began.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from functools import partial
from typing import Iterable, Optional

from persistence.sqlite._schema_ddl import DELETED_ROWS_PREFIX
from persistence.sqlite._state.keys import prefix_range
from persistence.sqlite.housekeeping._index_scrub import CHECKPOINT_STEPS, room_for_steps
from storage_errors import is_sqlite_lock_error

from .media import retire_spillover
from .retirement import RETIRED_PREFIX, mark_index_scrub_due, mark_wal_scrub_due

__all__ = ["drop_all_deleted_rows", "drop_deleted_rows", "drop_deleted_rows_now", "leave_rows_behind"]

logger = logging.getLogger("hermes_state")

#: Seconds one step deletes rows for; its commit, which writes the index, comes on top.
STEP_S = 0.05
#: Seconds the call that deletes a chat stays to take its rows out. The gateway's tick does the rest.
CALLER_BUDGET_S = 2.0
#: Seconds a step waits for the write lock before the rest is left for the next call.
_PATIENCE_S = 5.0


def leave_rows_behind(conn, session_ids: Iterable[str]) -> None:
    """Delete the ``sessions`` rows of *session_ids* and mark their messages, in a write that runs with
    ``foreign_keys=False``: the messages' own reference is the one that may dangle, and every other one is kept here
    as SQLite would."""
    ids = list(session_ids)
    listed = json.dumps(ids)
    for session_id in ids:
        conn.execute("INSERT OR REPLACE INTO state_meta(key,value) SELECT ?, '1' "
                     "WHERE EXISTS (SELECT 1 FROM messages WHERE session_id=?)", (DELETED_ROWS_PREFIX + session_id, session_id))
    references = [(table, column, rule) for table, column, rule in conn.execute(
        "SELECT m.name, f.\"from\", f.on_delete FROM sqlite_master m JOIN pragma_foreign_key_list(m.name) f "
        "WHERE m.type='table' AND f.\"table\"='sessions'").fetchall() if table != "messages"]
    for table, column, rule in references:
        if rule == "CASCADE":
            conn.execute(f'DELETE FROM "{table}" WHERE "{column}" IN (SELECT value FROM json_each(?))', (listed,))
    conn.execute("DELETE FROM sessions WHERE id IN (SELECT value FROM json_each(?))", (listed,))
    for table, column, _rule in references:
        if conn.execute(f'SELECT 1 FROM "{table}" WHERE "{column}" IN (SELECT value FROM json_each(?)) LIMIT 1',
                        (listed,)).fetchone():
            raise sqlite3.IntegrityError(f"FOREIGN KEY constraint failed: {table}.{column} names a deleted session")


def _next_due(conn) -> Optional[str]:
    row = conn.execute("SELECT key FROM state_meta WHERE key >= ? AND key < ? LIMIT 1",
                       prefix_range(DELETED_ROWS_PREFIX)).fetchone()
    return None if row is None else row[0][len(DELETED_ROWS_PREFIX):]


def _trigger_needs_session(conn) -> bool:
    """Whether the trigram index's delete trigger will pass over these rows: it asks the ``sessions`` row, which is
    gone, whether they are indexed. The inline layout of older stores does not ask, and a damaged index has no trigger."""
    trigger = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='messages_fts_trigram_delete'").fetchone()
    return trigger is not None and "FROM sessions" in trigger[0]


def _step(conn, limit_s: float) -> bool:
    """Delete rows for *limit_s* seconds, inside the caller's write transaction -> whether none is left."""
    deadline = time.monotonic() + limit_s
    by_hand = _trigger_needs_session(conn)
    while (session_id := _next_due(conn)) is not None:
        while (row := conn.execute("SELECT id FROM messages WHERE session_id=? ORDER BY id LIMIT 1",
                                   (session_id,)).fetchone()) is not None:
            retire_spillover(conn, row[0])
            if by_hand:  # only a row the index holds: a rebuild since the delete has left it out
                conn.execute(
                    "INSERT INTO messages_fts_trigram(messages_fts_trigram, rowid, content, tool_name) "
                    "SELECT 'delete', id, content, tool_name FROM messages WHERE id=? "
                    "AND EXISTS (SELECT 1 FROM messages_fts_trigram_docsize d WHERE d.id=messages.id)", (row[0],))
            conn.execute("DELETE FROM messages WHERE id=?", (row[0],))
            if time.monotonic() >= deadline:
                return False
        conn.execute("DELETE FROM state_meta WHERE key=?", (DELETED_ROWS_PREFIX + session_id,))
        # Again: a pass over the log or the index since the delete did not see these rows go.
        if conn.execute("SELECT 1 FROM state_meta WHERE key=? AND json_valid(value) AND json_extract(value, '$.deleted')",
                        (RETIRED_PREFIX + session_id,)).fetchone():
            mark_wal_scrub_due(conn)
            mark_index_scrub_due(conn)
    return True


def drop_all_deleted_rows(conn) -> None:
    """All of them in the caller's transaction, for a file no other process uses."""
    while not _step(conn, 60.0):
        pass


def drop_deleted_rows(holder, budget_s: float) -> Optional[bool]:
    """Take the rows deleted chats left behind out of the store for about *budget_s* seconds, half of them waiting ->
    True when that was the last one, False when some are left, None when there was none."""
    with holder._read_ctx() as conn:
        if _next_due(conn) is None:
            return None
    deadline = time.monotonic() + budget_s
    step = 0
    while True:
        # Not before the first ones: a small chat goes also when the disk is nearly full.
        if step and step % CHECKPOINT_STEPS == 0 and not room_for_steps(holder):
            return False
        step += 1
        began = time.monotonic()
        try:
            if holder._execute_write(partial(_step, limit_s=STEP_S), patience_s=_PATIENCE_S):
                return True
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock_error(exc):
                return False
            raise
        took = time.monotonic() - began
        if time.monotonic() + took >= deadline:
            return False
        time.sleep(took)  # off the write lock for as long as it was held


def drop_deleted_rows_now(holder) -> None:
    """What a delete does right after its commit. It has happened, so nothing here fails it."""
    try:
        drop_deleted_rows(holder, CALLER_BUDGET_S)
    except Exception as exc:  # health: allow BLE001 -- the delete has committed, and its marks stay for the next tick
        logger.warning("the rows of deleted sessions are not all out of %s yet: %s", holder.db_path, exc)
