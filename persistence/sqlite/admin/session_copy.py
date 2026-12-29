"""What the fabric's sync loop reads from one ``state.db``: a version for every message row and every session, and the
rows written after a version (fork-only; t_5a2fe582).

The tables and triggers here are not part of the core schema. ``prepare`` puts them in one store, once, when an
operator asks for it; every other store has neither, and pays nothing. They are needed because nothing the store
already keeps says which ROWS changed: a compaction changes only ``active`` and ``compacted`` of the old rows, and the
session change journal follows the ``sessions`` table only and forgets after 4,096 changes.

One counter (``session_copy_clock.version``) goes up at every write of a message, session or usage row, and the row
written (for usage: its session) is stamped with it. The counter starts at the time of the preparation in milliseconds.
Rows that were there already are not stamped, however many there are: until it is written again, such a row's version is
``base + id``. ``created`` is the version a row had when it came into its session, so the rows a reader at version V must
hold are those with ``created <= V``: when it holds more, a row was deleted.

A version alone does not say which write it was: a store put back from a backup counts on from an older version and gives
the later ones a second time. So each version also gets a random mark (``session_copy_marks``). A reader is told the marks
it has seen; a store that does not hold them is not the one it read, or an older copy of it. The last ``_RECENT`` marks are
kept, and every ``_EVERY``-th for good, so that a reader that was away for long still finds one it knows.

``session_copy_format`` says how the store was prepared: ``_FORMAT``, and a digest of the triggers as they were put in.
Each read finds that digest again, so a store that lost a trigger is refused from then on. ``prepare`` puts the triggers
of a newer release in place of an older one's and keeps the versions: nothing is copied again.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from persistence import StoreReplaced
from persistence.core.admin import (
    SessionCopyDelta, SessionCopyIncomplete, SessionCopyMarks, SessionCopyUnprepared, SessionCopyWentBack)

from .._backend import translated
from .._holder import StoreHolder

__all__ = ["SQLiteSessionCopyReader", "drop", "prepare", "prepared"]

_RECENT, _EVERY = 4096, 1024
#: Raise it when the versions an older release stamped cannot be gone on from: its tables differ, or its triggers missed
#: a write. ``prepare`` then starts the store over, and each session is copied whole again.
_FORMAT = 1
_TABLES = """
CREATE TABLE IF NOT EXISTS session_copy_format (
    format INTEGER NOT NULL,
    triggers TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_copy_clock (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    base INTEGER NOT NULL,
    start INTEGER NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS session_copy_rows (
    row_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    created INTEGER NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS session_copy_sessions (
    session_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS session_copy_marks (
    version INTEGER PRIMARY KEY,
    mark INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS session_copy_rows_by_version ON session_copy_rows (session_id, version);
CREATE INDEX IF NOT EXISTS session_copy_sessions_by_version ON session_copy_sessions (version);
"""
_NOW = "(SELECT version FROM session_copy_clock)"
_TICK = f"""UPDATE session_copy_clock SET version = version + 1;
    INSERT INTO session_copy_marks VALUES ({_NOW}, random());
    DELETE FROM session_copy_marks WHERE version = {_NOW} - {_RECENT} AND version % {_EVERY} <> 0;"""
#: For a trigger of a session's own file on a table the triggers here do not follow (``session_file``).
TICK = _TICK
# ON CONFLICT DO UPDATE and not OR REPLACE: a trigger's OR clause gives way to the one of the statement that fired it.
_STAMP_SESSION = (f"INSERT INTO session_copy_sessions VALUES (%s, {_NOW}) "
                  "ON CONFLICT (session_id) DO UPDATE SET version = excluded.version;")
_TRIGGERS = {
    "session_copy_message_insert": f"""CREATE TRIGGER session_copy_message_insert AFTER INSERT ON messages BEGIN
    {_TICK}
    INSERT INTO session_copy_rows VALUES (new.id, new.session_id, {_NOW}, {_NOW})
    ON CONFLICT (row_id) DO UPDATE SET session_id = excluded.session_id, created = excluded.created,
        version = excluded.version;
    {_STAMP_SESSION % "new.session_id"}
END""",
    "session_copy_message_update": f"""CREATE TRIGGER session_copy_message_update AFTER UPDATE ON messages BEGIN
    {_TICK}
    DELETE FROM session_copy_rows WHERE row_id = old.id AND old.id <> new.id;
    INSERT INTO session_copy_rows VALUES (new.id, new.session_id, CASE WHEN new.session_id IS old.session_id
        AND new.id = old.id THEN (SELECT base FROM session_copy_clock) + new.id ELSE {_NOW} END, {_NOW})
    ON CONFLICT (row_id) DO UPDATE SET session_id = excluded.session_id, version = excluded.version,
        created = CASE WHEN new.session_id IS old.session_id THEN created ELSE excluded.created END;
    {_STAMP_SESSION % "old.session_id"}
    {_STAMP_SESSION % "new.session_id"}
END""",
    "session_copy_message_delete": f"""CREATE TRIGGER session_copy_message_delete AFTER DELETE ON messages BEGIN
    {_TICK}
    DELETE FROM session_copy_rows WHERE row_id = old.id;
    {_STAMP_SESSION % "old.session_id"}
END""",
    "session_copy_session_insert": f"""CREATE TRIGGER session_copy_session_insert AFTER INSERT ON sessions BEGIN
    {_TICK}
    {_STAMP_SESSION % "new.id"}
END""",
    "session_copy_session_update": f"""CREATE TRIGGER session_copy_session_update AFTER UPDATE ON sessions BEGIN
    {_TICK}
    {_STAMP_SESSION % "new.id"}
END""",
    "session_copy_usage_insert": f"""CREATE TRIGGER session_copy_usage_insert AFTER INSERT ON session_model_usage BEGIN
    {_TICK}
    {_STAMP_SESSION % "new.session_id"}
END""",
    "session_copy_usage_update": f"""CREATE TRIGGER session_copy_usage_update AFTER UPDATE ON session_model_usage BEGIN
    {_TICK}
    {_STAMP_SESSION % "old.session_id"}
    {_STAMP_SESSION % "new.session_id"}
END""",
    "session_copy_usage_delete": f"""CREATE TRIGGER session_copy_usage_delete AFTER DELETE ON session_model_usage BEGIN
    {_TICK}
    {_STAMP_SESSION % "old.session_id"}
END""",
}


def _digest(triggers: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(triggers.items())).encode()).hexdigest()


def _found(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'trigger' AND name GLOB 'session_copy_*'"))


def _intact(conn: sqlite3.Connection) -> bool:
    """Whether the triggers are the ones ``prepare`` put in, of this ``_FORMAT``: every write since then is stamped."""
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'session_copy_format'").fetchone():
        return False
    put_in = conn.execute("SELECT format, triggers FROM session_copy_format").fetchone()
    return put_in is not None and tuple(put_in) == (_FORMAT, _digest(_found(conn)))


def prepared(conn: sqlite3.Connection) -> bool:
    """Whether every trigger is in place as written here: with one missing, a change may have gone unstamped."""
    return _found(conn) == _TRIGGERS and _intact(conn)


def _refuse_unprepared(conn: sqlite3.Connection, db_path: Any) -> None:
    """Raise for a store that is not ``prepared``: ``SessionCopyUnprepared`` only when nothing of the session copy
    is in it. One that was prepared and lost a trigger (an interrupted rebuild of a table) may hold unstamped rows."""
    if prepared(conn):
        return
    line = f"{db_path} is not prepared for the session copy"
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'session_copy_*'").fetchone() is None:
        raise SessionCopyUnprepared(line)
    raise SessionCopyIncomplete(f"{line}: its triggers are not the ones that were put in")


def _drop_triggers(conn: sqlite3.Connection) -> None:
    for name in _found(conn):       # of whichever release
        conn.execute('DROP TRIGGER "{}"'.format(name.replace('"', '""')))


TABLE_NAMES = tuple(f"session_copy_{table}" for table in ("format", "clock", "rows", "sessions", "marks"))


def drop(conn: sqlite3.Connection) -> None:
    """Take out what ``prepare`` put in."""
    _drop_triggers(conn)
    for table in TABLE_NAMES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def prepare(conn: sqlite3.Connection) -> bool:
    """Start stamping, inside the caller's write transaction. False when the store already stamps every write. The
    triggers of another release are replaced and the stamps go on. A store whose triggers are not all there starts over
    with new marks, so each session is copied whole again."""
    if prepared(conn):
        return False
    if _intact(conn):
        _drop_triggers(conn)
        _put_triggers(conn)
        return True
    had_clock = conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'session_copy_clock'").fetchone()
    last = conn.execute("SELECT MAX(version) FROM session_copy_clock").fetchone()[0] if had_clock else None
    drop(conn)
    for statement in _TABLES.split(";"):
        if statement.strip():
            conn.execute(statement)
    base = max(time.time_ns() // 1_000_000, last or 0)
    start = base + 1 + (conn.execute("SELECT MAX(id) FROM messages").fetchone()[0] or 0)
    start += -start % _EVERY        # the first mark is one of those kept for good
    conn.execute("INSERT INTO session_copy_clock VALUES (1, ?, ?, ?)", (base, start, start))
    conn.execute("INSERT INTO session_copy_marks VALUES (?, random())", (start,))
    _put_triggers(conn)
    return True


def _put_triggers(conn: sqlite3.Connection) -> None:
    for sql in _TRIGGERS.values():
        conn.execute(sql)
    conn.execute("DELETE FROM session_copy_format")
    conn.execute("INSERT INTO session_copy_format VALUES (?, ?)", (_FORMAT, _digest(_found(conn))))


def _size(row: dict[str, Any]) -> int:
    return sum(len(value.encode() if isinstance(value, str) else value) for value in row.values()
               if isinstance(value, (str, bytes)))


class SQLiteSessionCopyReader:
    """``SessionCopyReader`` over one read-only holder."""

    def __init__(self, holder: StoreHolder, marks: SessionCopyMarks) -> None:
        self._holder, self.marks = holder, marks
        self._file = _file(holder)
        holder._read_retrying_ioerr(lambda conn: _refuse_unprepared(conn, holder.db_path))

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        """One read of the store, after a check in the same snapshot that it is the store of the reads before, and that
        no write to it can have gone unstamped."""
        if _file(self._holder) != self._file:       # let go of the old one: its gateway does not start while it is held
            raise StoreReplaced(f"{self._holder.db_path} was replaced")
        with translated(), self._holder._read_ctx() as conn:
            conn.execute("BEGIN")
            try:
                _refuse_unprepared(conn, self._holder.db_path)
                self._look(conn)
                yield conn
            finally:
                conn.rollback()

    def _look(self, conn: sqlite3.Connection) -> None:
        shared = tuple(seen for seen in self.marks if conn.execute(
            "SELECT 1 FROM session_copy_marks WHERE version = ? AND mark = ?", seen).fetchone())
        if self.marks and self.marks[0] not in shared:
            raise SessionCopyWentBack(f"{self._holder.db_path} is not at a later state of what was read before", shared)
        now = conn.execute("SELECT version FROM session_copy_clock").fetchone()[0]
        self.marks = tuple((version, mark) for version, mark in conn.execute(
            "SELECT version, mark FROM session_copy_marks WHERE version IN (?, ?) ORDER BY version DESC",
            (now, now - now % _EVERY)))

    def session_versions(self, after: Optional[int] = None) -> dict[str, int]:
        with self._snapshot() as conn:
            if after is None:
                rows = conn.execute(
                    "SELECT s.id, COALESCE(c.version, (SELECT start FROM session_copy_clock)) FROM sessions s "
                    "LEFT JOIN session_copy_sessions c ON c.session_id = s.id").fetchall()
            else:
                rows = conn.execute("SELECT session_id, version FROM session_copy_sessions WHERE version > ? "
                                    "ORDER BY version", (after,)).fetchall()
        return {row[0]: row[1] for row in rows}

    def answer_row(self, session_id: str) -> Optional[int]:
        with self._snapshot() as conn:
            row = conn.execute("SELECT id, role, tool_calls FROM messages WHERE session_id = ? AND active = 1 "
                               "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        return row[0] if row is not None and row[1] == "assistant" and (row[2] or "[]") == "[]" else None

    def session_delta(self, session_id: str, *, after: int, max_bytes: Optional[int] = None) -> Optional[SessionCopyDelta]:
        with self._snapshot() as conn:
            session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if session is None:
                return None
            base, start = conn.execute("SELECT base, start FROM session_copy_clock").fetchone()
            stamped = conn.execute("SELECT version FROM session_copy_sessions WHERE session_id = ?",
                                   (session_id,)).fetchone()
            version = stamped[0] if stamped else start
            pending = _pending(conn, session_id, after, base, start)
            total = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]
            held = total - sum(1 for _, created, _ in pending if created > after)
            read, size = [], 0
            for row_id, _, _ in pending:
                row = dict(conn.execute("SELECT * FROM messages WHERE id = ?", (row_id,)).fetchone())
                size += _size(row)
                if read and max_bytes is not None and size > max_bytes:
                    break
                read.append(row)
            complete = len(read) == len(pending)
            through = version if complete else _place(after, *pending[len(read) - 1][1:])
            # A row written again beyond the cut goes at the version it came in with, and once more when the reader
            # gets to its last write: so a reader at version V holds every row created up to V, wherever it was cut.
            rows = [(row_id, at if at <= through else created, row)
                    for (row_id, created, at), row in zip(pending, read)]
            new = sum(1 for _, created, _ in pending[:len(read)] if created > after)

            def text(prompt_hash: Optional[str]) -> Optional[str]:
                row = conn.execute("SELECT prompt FROM system_prompts WHERE hash = ?", (prompt_hash,)).fetchone()
                return row[0] if row else None
            usage = [dict(row) for row in conn.execute(
                "SELECT * FROM session_model_usage WHERE session_id = ?", (session_id,))]
            return SessionCopyDelta(
                version=version, through=through, held=held, new=new, rows=rows,
                complete=complete, session=dict(session), system_prompt=text(session["system_prompt_hash"]),
                tool_pin=text(session["tool_names"]), usage=usage)


def _file(holder: StoreHolder) -> Optional[tuple[int, int]]:
    try:
        found = os.stat(holder.db_path)
    except FileNotFoundError:
        return None
    return found.st_dev, found.st_ino


def _place(after: int, created: int, version: int) -> int:
    """Where a row stands in what a reader at version *after* is sent: at its creation when it lacks the row, else at
    the row's last write."""
    return created if created > after else version


def _pending(conn: sqlite3.Connection, session_id: str, after: int, base: int, start: int) -> list[tuple[int, int, int]]:
    """``(row id, created, version)`` of the session's rows written after version *after*, in the order of their
    ``_place``: the rows not stamped yet, whose versions are all below the clock's start, and the stamped ones."""
    unstamped = [(row[0], base + row[0], base + row[0]) for row in conn.execute(
        "SELECT id FROM messages m WHERE session_id = ? AND id > ? "
        "AND NOT EXISTS (SELECT 1 FROM session_copy_rows c WHERE c.row_id = m.id) ORDER BY id",
        (session_id, after - base))] if after < start else []
    stamped = [tuple(row) for row in conn.execute(
        "SELECT row_id, created, version FROM session_copy_rows WHERE session_id = ? AND version > ?",
        (session_id, after))]
    return sorted(unstamped + stamped, key=lambda row: _place(after, *row[1:]))
