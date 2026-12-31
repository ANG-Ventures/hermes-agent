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

A chat that lives on and loses rows (``/retry``, a cleared or replaced transcript) goes the same way: ``set_rows_aside``
gives those rows to an id that no session has, marked like a deleted chat's. So does a discarded copy, whose id has to be
free at once.

The files that a deleted chat's messages point at do not wait for the last row either: ``retire_archives`` notes them all
before the first one goes, and says so in the mark.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Callable, Collection, Iterable, Optional, Sequence

from persistence.core.identity import SessionId
from persistence.housekeeping.maintenance import OwedDelete
from persistence.sqlite._schema_ddl import COPY_CLAIM_PREFIX, DELETED_ROWS_PREFIX, SET_ASIDE_PREFIX
from persistence.sqlite._state.keys import prefix_range
from persistence.sqlite._state.lockowners import wal_reader_lines
from persistence.sqlite.housekeeping._index_scrub import CHECKPOINT_STEPS, WAL_BYTES_MAX, room_for_steps
from storage_errors import is_sqlite_lock_error

from .media import archives_named, note_archives, retire_spillover
from .retirement import RETIRED_PREFIX, mark_index_scrub_due, mark_wal_scrub_due

__all__ = ["drop_all_deleted_rows", "drop_deleted_rows", "drop_rows_set_aside", "leave_rows_behind", "owe_hooks", "owed_deletes",
           "retire_archives", "set_rows_aside", "settle_deletes", "while_gone"]

logger = logging.getLogger("hermes_state")

#: Seconds one step deletes rows for; its commit, which writes the index, comes on top.
STEP_S = 0.05
#: Seconds a step waits for the write lock before the rest is left for the next call.
_PATIENCE_S = 5.0
#: Calls in a row that failed on a chat's rows or got no step done, at which a WARNING names the store.
STALLED_CALLS = 5
#: Seconds until that WARNING is repeated while it goes on.
STALLED_WARN_EVERY_S = 3600.0
#: Seconds the write that set rows of a living chat aside stays to take them out. The gateway's tick does the rest.
_ASIDE_BUDGET_S = 0.5
#: Its id after ``SET_ASIDE_PREFIX`` starts with this when the words of the rows are to leave the search indexes too.
_CLEARED = "cleared:"
#: Or with this when a copy of the messages lives on elsewhere and names the same files, so that they stay.
_COPIED = "copied:"
#: After the count in a deleted chat's mark: the files its messages name are noted already (``retire_archives``), or stay.
_FILES_SETTLED = " files settled"
#: Ids one write of ``while_gone`` checks and removes the files of.
_GONE_BATCH = 100
#: ``state_meta`` key prefix, one row per deleting write whose work outside the store nobody has reported done.
OWED_HOOKS_PREFIX = "delete.hooks.v1:"


def leave_rows_behind(conn, session_ids: Iterable[str], *, copied: bool = False) -> None:
    """Delete the ``sessions`` rows of *session_ids* and mark their messages, in a write that runs with
    ``foreign_keys=False``: the messages' own reference is the one that may dangle, and every other one is kept here
    as SQLite would. *copied*: the messages live on elsewhere, so the files they name stay."""
    ids = list(session_ids)
    listed = json.dumps(ids)
    for session_id in ids:
        conn.execute("INSERT OR REPLACE INTO state_meta(key,value) SELECT ?, n || ? FROM "
                     "(SELECT COUNT(*) AS n FROM messages WHERE session_id=?) WHERE n > 0",
                     (DELETED_ROWS_PREFIX + session_id, _FILES_SETTLED if copied else "", session_id))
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


def set_rows_aside(conn, session_id: str, *, from_id: int = 0, active_only: bool = False, cleared: bool = False,
                   copied: bool = False) -> bool:
    """Take the messages of *session_id*, a chat that lives on or whose id is to be free, from row *from_id* on away from
    it, in a write that runs with ``foreign_keys=False`` -> whether there were any. No trigger and no index of the words is
    involved, so this costs about 0.1 ms a row at 6 KB; ``drop_deleted_rows`` deletes them. *cleared*: their words leave
    the search indexes too. *copied*: the files they name stay."""
    aside = SET_ASIDE_PREFIX + (_CLEARED if cleared else _COPIED if copied else "") + uuid.uuid4().hex
    moved = conn.execute(f"UPDATE messages SET session_id=? WHERE session_id=? AND id >= ?{' AND active = 1' if active_only else ''}",
                         (aside, session_id, from_id)).rowcount
    if not moved:
        return False
    conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?)", (DELETED_ROWS_PREFIX + aside, moved))
    if active_only:  # what the trigger messages_display_identity_delete does for the copies that stay
        conn.execute(
            "UPDATE messages SET display_order = (SELECT MIN(peer.id) FROM messages AS peer WHERE peer.session_id = ?1 "
            "AND (peer.active = 1 OR peer.compacted = 1) AND peer.display_identity = messages.display_identity) "
            "WHERE session_id = ?1 AND (active = 1 OR compacted = 1) AND display_identity IN (SELECT display_identity "
            "FROM messages WHERE session_id = ?2 AND display_identity IS NOT NULL)", (session_id, aside))
    return True


def drop_rows_set_aside(holder, budget_s: float = _ASIDE_BUDGET_S) -> None:
    """After the commit of a write that called ``set_rows_aside``. It has succeeded, so nothing here fails it."""
    try:
        drop_deleted_rows(holder, budget_s)
    except Exception as exc:  # health: allow BLE001 -- the next ticks go on, and say what stops them
        logger.debug("replaced messages are not all out of the store yet: %s", exc)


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


def while_gone(holder, session_ids: Sequence[SessionId], remove: Callable[[list[SessionId]], None]) -> None:
    """Call *remove* with those of *session_ids* that no session has, inside the write that looked: an id can be used
    again, and no session can take one while *remove* deletes the files that carry it."""
    ids = list(session_ids)
    for at in range(0, len(ids), _GONE_BATCH):
        batch = ids[at:at + _GONE_BATCH]

        def _do(conn) -> None:
            taken = {row[0] for row in conn.execute(
                "SELECT id FROM sessions WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(batch),))}
            if gone := [sid for sid in batch if sid not in taken]:
                remove(gone)
        holder._execute_write(_do)


def retire_archives(holder, session_ids: Sequence[SessionId]) -> bool:
    """Note what the messages of these deleted chats point at as candidates for removal, all of it at once: reading a long
    chat takes seconds, so that is done off the write lock. Only a chat whose mark is still there is noted, and while it is
    no session can take the id (nor is one being written under it) -> whether one of them has messages left."""
    ids, left = list(session_ids), False
    for at in range(0, len(ids), _GONE_BATCH):
        batch = json.dumps([DELETED_ROWS_PREFIX + sid for sid in ids[at:at + _GONE_BATCH]])
        with holder._read_ctx() as conn:
            marks = conn.execute("SELECT key, value FROM state_meta WHERE key IN (SELECT value FROM json_each(?))", (batch,)).fetchall()
            left = left or bool(marks)
            found = [(key, value, archives_named(conn, "session_id=?", key[len(DELETED_ROWS_PREFIX):]))
                     for key, value in marks if not str(value).endswith(_FILES_SETTLED)]

        def _do(conn) -> None:
            for key, value, names in found:
                if conn.execute("UPDATE state_meta SET value = value || ? WHERE key=? AND value=? AND NOT EXISTS "
                                "(SELECT 1 FROM state_meta WHERE key=?)", (_FILES_SETTLED, key, value,
                                COPY_CLAIM_PREFIX + key[len(DELETED_ROWS_PREFIX):])).rowcount:
                    note_archives(conn, names)
        if found:
            holder._execute_write(_do)
    return left


def _next_due(conn, but: Collection[str] = (), *, claimed_too: bool = False) -> Optional[str]:
    """The deleted chat with the fewest messages (its mark says how many it had), so that none waits behind a large one.
    A session that is being written is none, unless *claimed_too*."""
    row = conn.execute("SELECT key FROM state_meta WHERE key >= ? AND key < ? AND key NOT IN (SELECT ? || value FROM json_each(?)) "
                       "AND NOT EXISTS (SELECT 1 FROM state_meta c WHERE c.key = ? || substr(state_meta.key, ?) AND CAST(c.value AS REAL) > ?) "
                       "ORDER BY CAST(value AS INTEGER), key LIMIT 1",
                       (*prefix_range(DELETED_ROWS_PREFIX), DELETED_ROWS_PREFIX, json.dumps(list(but)), COPY_CLAIM_PREFIX,
                        len(DELETED_ROWS_PREFIX) + 1, float("inf") if claimed_too else time.time())).fetchone()
    return None if row is None else row[0][len(DELETED_ROWS_PREFIX):]


def trigram_needs_session(conn, event: str) -> bool:
    """Whether the trigram index's *event* trigger will pass over rows without a session: it asks the ``sessions`` row
    whether they are indexed. The inline layout of older stores does not ask, and a damaged index has no trigger."""
    trigger = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (f"messages_fts_trigram_{event}",)).fetchone()
    return trigger is not None and "FROM sessions" in trigger[0]


class _Pass:
    """The chats one call failed on, which it leaves out from then on, and the one it is at."""

    def __init__(self, *, claimed_too: bool = False) -> None:
        self.claimed_too = claimed_too
        self.failed: dict[str, Exception] = {}
        self.at: Optional[str] = None


def _step(conn, limit_s: float, run: _Pass) -> bool:
    """Delete rows for *limit_s* seconds, inside the caller's write transaction -> whether none is left."""
    deadline = time.monotonic() + limit_s
    by_hand = trigram_needs_session(conn, "delete")
    while (session_id := _next_due(conn, run.failed, claimed_too=run.claimed_too)) is not None:
        run.at = session_id
        conn.execute("DELETE FROM state_meta WHERE key=?", (COPY_CLAIM_PREFIX + session_id,))  # its writer stops there
        mark = conn.execute("SELECT value FROM state_meta WHERE key=?", (DELETED_ROWS_PREFIX + session_id,)).fetchone()[0]
        files_stay = str(mark).endswith(_FILES_SETTLED) or session_id.startswith(SET_ASIDE_PREFIX + _COPIED)
        while (row := conn.execute("SELECT id FROM messages WHERE session_id=? ORDER BY id LIMIT 1",
                                   (session_id,)).fetchone()) is not None:
            if not files_stay:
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
        if session_id.startswith(SET_ASIDE_PREFIX + _CLEARED):
            mark_index_scrub_due(conn)
        elif conn.execute("SELECT 1 FROM state_meta WHERE key=? AND json_valid(value) AND json_extract(value, '$.deleted')",
                          (RETIRED_PREFIX + session_id,)).fetchone():
            mark_wal_scrub_due(conn)
            mark_index_scrub_due(conn)
    return True


def drop_all_deleted_rows(conn) -> None:
    """All of them in the caller's transaction, for a file no other process uses."""
    run = _Pass(claimed_too=True)
    while not _step(conn, 60.0, run):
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


def _why_stalled(holder, failure: Optional[Exception]) -> str:
    if failure is not None:
        return f"{type(failure).__name__}: {failure}"
    if not _wal_is_long(holder):
        return "other connections keep the store busy or the disk is short of room"
    readers = " | ".join(wal_reader_lines(holder.db_path)) or "this system does not say which process"
    return (f"a read that does not end keeps the {Path(f'{holder.db_path}-wal').stat().st_size >> 20} MB log from being "
            f"emptied: {readers}")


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
    if holder._deleted_rows_stalled >= STALLED_CALLS and time.monotonic() >= holder._deleted_rows_warn_at:
        holder._deleted_rows_warn_at = time.monotonic() + STALLED_WARN_EVERY_S
        logger.warning("Messages of deleted sessions are still in %s: %d tries in a row did not take them all out (%s). No "
                       "list, search or resume shows them. It goes on trying",
                       holder.db_path, holder._deleted_rows_stalled, _why_stalled(holder, failure))
    if error is not None or (done and failure is not None):
        raise failure
    return done
