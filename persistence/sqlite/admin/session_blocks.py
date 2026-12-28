"""The message-id blocks of a home's session files (``session_id_blocks``).

A session's own file takes one block when it is made and numbers its ``messages`` from the block's first id, so a
message id names one row in the whole home, and the block an id lies in names its session.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from persistence.core.admin import SESSION_ID_BLOCK
from persistence.core.errors import SessionFileRefused

from .._schema_ddl import has_session_file_home, has_session_file_tables


def require_home(conn: sqlite3.Connection, *, guards: bool = False) -> None:
    """Refuse a store without the home-file pieces of session files: only ``hermes sessions prepare`` and the open
    of a ``sqlite-sessions`` profile add them, and no other call does it for them. With ``guards`` (a heat) the
    triggers that keep a heated session's rows out of the store are among them."""
    if not (has_session_file_home(conn) if guards else has_session_file_tables(conn)):
        raise SessionFileRefused("unprepared", "this store has no session-file tables: run `hermes sessions prepare`"
                                 if not guards else "this store lacks a session-file table or guard trigger: run "
                                                    "`hermes sessions prepare`")


def take(conn: sqlite3.Connection, session_id: str, heat: Optional[int] = None) -> int:
    """Hand the next block to ``session_id`` inside the caller's write transaction; its first id. ``heat`` is the
    number of the heat that takes it (``session_file.heat_of``). The block lies above
    every id this file's ``messages`` has given out, deleted rows included, and above every block taken before. The
    file's own id counter moves to the block's last id, so the next row this file numbers lies above the block."""
    require_home(conn)
    given = conn.execute(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM messages), 0), "
        "COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'messages'), 0))").fetchone()[0]
    first_id = (given // SESSION_ID_BLOCK + 1) * SESSION_ID_BLOCK
    last_block = conn.execute("SELECT MAX(first_id) FROM session_id_blocks").fetchone()[0]
    if last_block is not None:
        first_id = max(first_id, last_block + SESSION_ID_BLOCK)
    conn.execute("INSERT INTO session_id_blocks (first_id, session_id, heat) VALUES (?, ?, ?)",
                 (first_id, session_id, heat))
    _raise_counter(conn, first_id + SESSION_ID_BLOCK - 1)
    return first_id


def record(conn: sqlite3.Connection, session_id: str, first_id: int, heat: Optional[int]) -> None:
    """Record a block a file already has, and the heat that made the file (``session_move._adopt``: this file was
    put back from before the heat that took it), inside the caller's write transaction, and move the id counter
    past every block."""
    conn.execute("INSERT INTO session_id_blocks (first_id, session_id, heat) VALUES (?, ?, ?)",
                 (first_id, session_id, heat))
    _raise_counter(conn, conn.execute("SELECT MAX(first_id) FROM session_id_blocks").fetchone()[0] + SESSION_ID_BLOCK - 1)


def knows(conn: sqlite3.Connection, session_id: str, first_id: int, heat: Optional[int]) -> bool:
    """Whether this file has a record of the heat ``heat`` of ``session_id`` with the block from ``first_id``: it
    made that heat, or took a file of it back (``record``). False in a store without the record's columns."""
    if "heat" not in {row[1] for row in conn.execute("PRAGMA table_info('session_id_blocks')")}:
        return False
    return conn.execute("SELECT 1 FROM session_id_blocks WHERE first_id = ? AND session_id = ? AND heat IS ?",
                        (first_id, session_id, heat)).fetchone() is not None


def _raise_counter(conn: sqlite3.Connection, last_id: int) -> None:
    # The counter has no row until the file numbers its first message.
    if not conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'messages'", (last_id,)).rowcount:
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('messages', ?)", (last_id,))


def keep_counter_above(conn: sqlite3.Connection) -> None:
    """Move the file's own id counter past every block it holds, inside the caller's write transaction: a store rebuilt
    by copying rows (``recover_session_database``) starts its counter at its highest message, which may lie below.
    The block of each file the registry still names is taken again first, from the registry's own record of it
    (``session_file_positions.generation``): a store that lost ``session_id_blocks`` would otherwise hand the block
    of a live file to the next heat, and two files would number their rows alike."""
    conn.execute("INSERT OR IGNORE INTO session_id_blocks (first_id, session_id, heat) SELECT generation, session_id, "
                 "heat FROM session_file_positions WHERE generation IS NOT NULL")
    last_block = conn.execute("SELECT MAX(first_id) FROM session_id_blocks").fetchone()[0]
    if last_block is not None:
        _raise_counter(conn, last_block + SESSION_ID_BLOCK - 1)


def session_for(conn: sqlite3.Connection, message_id: int) -> Optional[str]:
    """The session whose block holds ``message_id``, or None. A store that was never prepared for session files has
    no table and so no block."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_id_blocks'").fetchone() is None:
        return None
    row = conn.execute(
        "SELECT first_id, session_id FROM session_id_blocks WHERE first_id <= ? ORDER BY first_id DESC LIMIT 1",
        (message_id,)).fetchone()
    return row[1] if row is not None and message_id < row[0] + SESSION_ID_BLOCK else None
