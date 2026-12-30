"""The message rows of deleted chats, taken out in short writes.

Taking one row out of the search indexes costs about 2 ms, and a chat can hold 100,000 rows. So the transaction that
deletes a chat removes its ``sessions`` row and leaves its ``messages`` rows behind under a mark
(``DELETED_ROWS_PREFIX``), which also keeps the id from being used again (trigger ``sessions_deleted_rows_guard``);
the rows go after it, a step at a time, off the write lock for as long as each step was on it. From the first commit on no
reader finds them: a listing or a search joins ``sessions``, and a read by session id asks for that row
(``conversation.messages._none_when_deleted``). The marks are durable, so any process finishes what another began.

The same write notes what the delete owes outside ``state.db`` (``owe_hooks``): the plugin hook, the context engine's copy
and the chat's files. The caller does that right after the commit, before any row goes, and takes the note back
(``settle_deletes``); a note still there is a delete that was killed in between, and ``session_retention.finish_deletes``
does its part.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Collection, Iterable, Optional

from persistence.core.identity import SessionId
from persistence.housekeeping.maintenance import OwedDelete
from persistence.sqlite._schema_ddl import DELETED_ROWS_PREFIX
from persistence.sqlite._state.keys import prefix_range
from persistence.sqlite.housekeeping._index_scrub import CHECKPOINT_STEPS, WAL_BYTES_MAX, room_for_steps
from storage_errors import is_sqlite_lock_error

from .media import retire_spillover
from .retirement import RETIRED_PREFIX, mark_index_scrub_due, mark_wal_scrub_due

__all__ = ["drop_all_deleted_rows", "drop_deleted_rows", "leave_rows_behind", "owe_hooks", "owed_deletes", "settle_deletes"]

logger = logging.getLogger("hermes_state")

#: Seconds one step deletes rows for; its commit, which writes the index, comes on top.
STEP_S = 0.05
#: Seconds a step waits for the write lock before the rest is left for the next call.
_PATIENCE_S = 5.0
#: Calls in a row that failed on a chat's rows or got no step done, at which one WARNING names the store.
STALLED_CALLS = 5
#: ``state_meta`` key prefix, one row per deleting write whose work outside the store nobody has reported done.
OWED_HOOKS_PREFIX = "delete.hooks.v1:"


def leave_rows_behind(conn, session_ids: Iterable[str]) -> None:
    """Delete the ``sessions`` rows of *session_ids* and mark their messages, in a write that runs with
    ``foreign_keys=False``: the messages' own reference is the one that may dangle, and every other one is kept here
    as SQLite would."""
    ids = list(session_ids)
    listed = json.dumps(ids)
    for session_id in ids:
        conn.execute("INSERT OR REPLACE INTO state_meta(key,value) SELECT ?, n FROM "
                     "(SELECT COUNT(*) AS n FROM messages WHERE session_id=?) WHERE n > 0", (DELETED_ROWS_PREFIX + session_id, session_id))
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


def owe_hooks(conn, session_ids: Collection[str], *, reason: str, primary: Optional[str] = None) -> None:
    """Note, in the write that deletes *session_ids*, that nobody outside the store has been told yet."""
    if session_ids:
        conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?)", (OWED_HOOKS_PREFIX + uuid.uuid4().hex, json.dumps(
            {"ids": list(session_ids), "reason": reason, "primary": primary})))


def _read_note(raw: bytes) -> OwedDelete:
    """ValueError for anything ``owe_hooks`` does not write: what follows removes files by these ids."""
    note = json.loads(raw)
    if not isinstance(note, dict):
        raise ValueError("not an object")
    ids, reason, primary = note.get("ids"), note.get("reason"), note.get("primary")
    if not isinstance(ids, list) or not all(isinstance(text, str) for text in (*ids, reason, primary or "")):
        raise ValueError("a field is missing or of the wrong type")
    if b"\0" in "".join(ids).encode():  # which fails on half a surrogate pair
        raise ValueError("an id holds a NUL")
    return OwedDelete(tuple(SessionId(sid) for sid in ids), reason, primary)


def _owed(holder, conn) -> list[tuple[str, OwedDelete]]:
    """The notes that can be read. One that cannot stays, is named in the log once, and holds up no other."""
    found = []
    # As a blob: SQLite itself fails the whole read on a text that is not UTF-8.
    for key, raw in conn.execute("SELECT key, CAST(value AS BLOB) FROM state_meta WHERE key >= ? AND key < ?",
                                 prefix_range(OWED_HOOKS_PREFIX)).fetchall():
        try:
            found.append((key, _read_note(raw or b"")))
        except ValueError as exc:
            if key not in holder._unreadable_delete_notes:
                holder._unreadable_delete_notes.add(key)
                logger.warning("The note %s in %s cannot be read (%s): files and plugin data of the sessions deleted with "
                               "it may be left. Other deletes go on", key, holder.db_path, type(exc).__name__)
    return found


def owed_deletes(holder) -> tuple[OwedDelete, ...]:
    with holder._read_ctx() as conn:
        return tuple(owed for _key, owed in _owed(holder, conn))


def settle_deletes(holder, session_ids: Iterable[str]) -> None:
    """Take back the notes of the writes that deleted none but *session_ids*: a prune is told of several at once."""
    told = set(session_ids)
    holder._execute_write(lambda conn: conn.executemany(
        "DELETE FROM state_meta WHERE key=?", [(key,) for key, owed in _owed(holder, conn) if told.issuperset(owed.session_ids)]))


def _next_due(conn, but: Collection[str] = ()) -> Optional[str]:
    """The deleted chat with the fewest messages (its mark says how many it had), so that none waits behind a large one."""
    row = conn.execute("SELECT key FROM state_meta WHERE key >= ? AND key < ? AND key NOT IN (SELECT ? || value FROM json_each(?)) "
                       "ORDER BY CAST(value AS INTEGER), key LIMIT 1",
                       (*prefix_range(DELETED_ROWS_PREFIX), DELETED_ROWS_PREFIX, json.dumps(list(but)))).fetchone()
    return None if row is None else row[0][len(DELETED_ROWS_PREFIX):]


def _trigger_needs_session(conn) -> bool:
    """Whether the trigram index's delete trigger will pass over these rows: it asks the ``sessions`` row, which is
    gone, whether they are indexed. The inline layout of older stores does not ask, and a damaged index has no trigger."""
    trigger = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='messages_fts_trigram_delete'").fetchone()
    return trigger is not None and "FROM sessions" in trigger[0]


class _Pass:
    """The chats one call failed on, which it leaves out from then on, and the one it is at."""

    def __init__(self) -> None:
        self.failed: dict[str, Exception] = {}
        self.at: Optional[str] = None


def _step(conn, limit_s: float, run: _Pass) -> bool:
    """Delete rows for *limit_s* seconds, inside the caller's write transaction -> whether none is left."""
    deadline = time.monotonic() + limit_s
    by_hand = _trigger_needs_session(conn)
    while (session_id := _next_due(conn, run.failed)) is not None:
        run.at = session_id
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
    while not _step(conn, 60.0, _Pass()):
        pass


def _wal_is_long(holder) -> bool:
    try:
        return Path(f"{holder.db_path}-wal").stat().st_size > WAL_BYTES_MAX
    except OSError:
        return False


def _steps(holder, budget_s: float, run: _Pass) -> tuple[int, bool]:
    """-> the steps that were written, and whether no chat but the failed ones has rows left."""
    deadline = time.monotonic() + budget_s
    tried = written = 0
    while True:
        # At the first one only when the log is long already: a small chat goes also when the disk is nearly full.
        if tried % CHECKPOINT_STEPS == 0 and (tried or _wal_is_long(holder)) and not room_for_steps(holder):
            return written, False
        tried += 1
        began = time.monotonic()
        run.at = None
        try:
            done = holder._execute_write(partial(_step, limit_s=STEP_S, run=run), patience_s=_PATIENCE_S)
            written += 1
        except Exception as exc:
            if isinstance(exc, sqlite3.OperationalError) and is_sqlite_lock_error(exc):
                return written, False
            if run.at is None:  # not a chat's rows: the store itself
                raise
            run.failed[run.at] = exc
            done = False
        if done:
            return written, True
        took = time.monotonic() - began
        if time.monotonic() + took >= deadline:
            return written, False
        time.sleep(took)  # off the write lock for as long as it was held


def drop_deleted_rows(holder, budget_s: float) -> Optional[bool]:
    """Take the rows deleted chats left behind out of the store for about *budget_s* seconds, half of them waiting ->
    True when that was the last one, False when some are left, None when there was none. A chat whose rows cannot be
    deleted holds up no other: what stopped it is raised once the others are done."""
    with holder._read_ctx() as conn:
        if _next_due(conn) is None:
            return None
    run, written, done, error = _Pass(), 0, False, None
    try:
        written, done = _steps(holder, budget_s, run)
    except Exception as exc:  # health: allow BLE001 -- raised below, once it is counted
        error = exc
    failure = error or next(iter(run.failed.values()), None)
    holder._deleted_rows_stalled = holder._deleted_rows_stalled + 1 if failure or not written else 0
    if holder._deleted_rows_stalled == STALLED_CALLS:
        logger.warning("Messages of deleted sessions are still in %s: %d tries in a row did not take them all out (%s). No "
                       "list, search or resume shows them. It goes on trying",
                       holder.db_path, STALLED_CALLS, f"{type(failure).__name__}: {failure}" if failure else
                       "other connections keep the store busy or the disk is short of room")
    if error is not None or (done and failure is not None):
        raise failure
    return done
