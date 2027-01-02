"""Which messages name which archived file: what a delete asks before it removes a file another chat may still need.

``message_archives`` has a row for each (archive, message) pair, so the answer is an index lookup however large the store
is. Triggers note a message whose text may name one under the empty name; ``index_archives`` reads the names, in the write
that takes the note back. A store that is older than the table is read once, from its newest message down, in reads of
``READ_S`` each: a read that lasts keeps the ``-wal`` from being emptied, and the messages of deleted chats stay while it
is long. How far that is, is a row of the table itself, so a store that lost the table starts again. Until it is through,
the answer is "not known" and every file stays.

An archive goes by the name a retired one has: ``x.txt`` in ``cache/spillover``, ``cache/pruned/y.json``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable, Collection, Optional, Sequence

from persistence.sqlite._schema_ddl import NOT_DELETED_ROW_SQL, names_archive_sql
from persistence.sqlite._session_router import each_file
from session_rules.media import retirement_candidates_in_text
from storage_errors import is_sqlite_lock_error

__all__ = ["archives_named", "begin_if_empty", "index_archives", "run_steps", "write_step"]

#: Seconds one read of ``messages`` stays open.
READ_S = 0.5
#: Seconds one write reads the names of noted messages for.
STEP_S = 0.05
#: Seconds a write waits for the lock before the rest is left for the next call.
PATIENCE_S = 5.0
#: Under this name, which no file has: minus the id of the message the reading of an older store is at, 0 when it is
#: through. Negative, so that no message's own rows are meant by it.
_PROGRESS = "*"


def begin_if_empty(cursor) -> None:
    """A store without messages has nothing to read. Asked first: the write alone would take the lock at every open."""
    if cursor.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is None and _at(cursor) is None:
        cursor.execute("INSERT OR IGNORE INTO message_archives(name, message_id) VALUES(?, 0)", (_PROGRESS,))


def _at(conn) -> Optional[int]:
    """The message the reading of an older store goes on at, 0 when there is none left, None when it has not begun."""
    row = conn.execute("SELECT -message_id FROM message_archives WHERE name=?", (_PROGRESS,)).fetchone()
    return None if row is None else row[0]


def _names(texts: Sequence[Optional[bytes]]) -> set[str]:
    """Of texts read as blobs: SQLite fails the whole read on one that is not UTF-8, and a name is ASCII."""
    return retirement_candidates_in_text(*(text.decode("utf-8", "replace") for text in texts if text is not None))


def read_down(holder, select: str, params: Sequence[Any], from_id: int) -> tuple[list[tuple], int]:
    """One read of the messages from *from_id* down, for ``READ_S`` seconds. *select* is ``SELECT id, ... FROM messages``
    without a condition, NULL in every other column of a row that is not wanted: a condition would have SQLite go on to the
    next match however long that takes -> the wanted rows, and the id to go on at, 0 when none is left."""
    found, last, deadline = [], 0, time.monotonic() + READ_S
    with holder._read_ctx() as conn:
        cursor = conn.execute(f"{select} WHERE id <= ? ORDER BY id DESC", (*params, from_id))
        try:
            for row in cursor:
                last = row[0]
                if any(value is not None for value in row[1:]):
                    found.append(tuple(row))
                if time.monotonic() >= deadline:
                    return found, last - 1
        finally:
            cursor.close()  # ends the read
    return found, 0


def _read_noted(conn) -> None:
    """The names in noted messages, for ``STEP_S`` seconds, inside the caller's write: a text that changes gets its note
    in the write that changes it, so none is missed."""
    deadline = time.monotonic() + STEP_S
    while (noted := conn.execute("SELECT message_id FROM message_archives WHERE name='' LIMIT 1").fetchone()) is not None:
        texts = conn.execute("SELECT CAST(content AS BLOB), CAST(api_content AS BLOB) FROM messages WHERE id=?", noted).fetchone()
        conn.execute("DELETE FROM message_archives WHERE name='' AND message_id=?", noted)
        _add(conn, [(name, noted[0]) for name in _names(texts or ())])
        if time.monotonic() >= deadline:
            return


def _add(conn, pairs: Collection[tuple[str, int]]) -> None:
    conn.executemany("INSERT OR IGNORE INTO message_archives(name, message_id) VALUES(?,?)", pairs)


def _read_older(holder, at: Optional[int]) -> None:
    """One read of a store that is older than the table, and the write that notes what it found. A message that changes
    between the two has its own note, so a name found here can only be one too many, which keeps a file."""
    if at is None:  # every message after this one has met the triggers
        at = holder._read_one("SELECT COALESCE(MAX(id), 0) FROM messages")[0]
    wanted = ", ".join(f"CASE WHEN {names_archive_sql(text)} THEN CAST({text} AS BLOB) END" for text in ("content", "api_content"))
    rows, left = read_down(holder, f"SELECT id, {wanted} FROM messages", (), at)
    pairs = [(name, row[0]) for row in rows for name in _names(row[1:])]

    def _do(conn) -> None:
        _add(conn, pairs)
        conn.execute("DELETE FROM message_archives WHERE name=?", (_PROGRESS,))
        conn.execute("INSERT INTO message_archives(name, message_id) VALUES(?,?)", (_PROGRESS, -left))
    holder._execute_write(_do, patience_s=PATIENCE_S)


def write_step(holder, step: Callable[[sqlite3.Connection], None]) -> None:
    """One write of about ``STEP_S`` seconds, then as long off the write lock."""
    holder._execute_write(step, patience_s=PATIENCE_S)
    time.sleep(STEP_S)


def run_steps(step: Callable[[], bool], deadline: float) -> bool:
    """*step* until it finds nothing to do -> True, or until *deadline* or a lock that is held too long -> False."""
    while True:
        try:
            if not step():
                return True
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock_error(exc):
                return False
            raise
        if time.monotonic() >= deadline:
            return False


def _step(holder) -> bool:
    with holder._read_ctx() as conn:
        noted = conn.execute("SELECT 1 FROM message_archives WHERE name='' LIMIT 1").fetchone() is not None
        at = _at(conn)
    if noted:
        write_step(holder, _read_noted)
    elif at != 0:
        _read_older(holder, at)
    return noted or at != 0


def index_archives(holder, deadline: float) -> bool:
    """Read the names that are not read yet until about *deadline* -> whether none is left. A read when so."""
    return run_steps(lambda: _step(holder), deadline)


def archives_named(holder, names: Collection[str]) -> Optional[frozenset[str]]:
    """Those of *names* that a message which is not a deleted chat's names; None while that is not known: the reading of an
    older store is not through, or the noted messages took longer than ``READ_S``. Noted messages and table are read by ONE
    statement: an edit takes a name from the table back to a note, and two reads could miss it in both."""
    wanted, named, deadline = frozenset(names), set(), time.monotonic() + READ_S
    from . import media

    with holder._read_ctx() as conn:
        if _at(conn) != 0:  # once 0, it stays 0
            return None
        read = set()
        for session_id, rows in each_file(holder, conn):  # before ``state.db``: one folded meanwhile is read there
            read.add(session_id)
            named |= media.archives_named(rows, "session_id=?", session_id)
        cursor = conn.execute(
            "SELECT value, NULL, NULL FROM json_each(?) WHERE EXISTS (SELECT 1 FROM message_archives a CROSS JOIN messages m "
            f"ON m.id = a.message_id WHERE a.name = json_each.value AND m.{NOT_DELETED_ROW_SQL}) UNION ALL "
            "SELECT NULL, CAST(m.content AS BLOB), CAST(m.api_content AS BLOB) FROM message_archives a "
            f"CROSS JOIN messages m ON m.id = a.message_id WHERE a.name='' AND m.{NOT_DELETED_ROW_SQL}", (json.dumps(list(wanted)),))
        try:
            for name, *texts in cursor:
                if name is None and time.monotonic() >= deadline:
                    return None
                named |= _names(texts) if name is None else {name}
        finally:
            cursor.close()  # ends the read
        for session_id, rows in each_file(holder, conn, but=read):  # heated meanwhile
            named |= media.archives_named(rows, "session_id=?", session_id)
    return wanted & named
