"""The message-id blocks of a home's session files (``session_id_blocks``).

A session's own file takes one block when it is made and numbers its ``messages`` from the block's first id, so a
message id names one row in the whole home, and the block an id lies in names its session.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from persistence.core.admin import SESSION_ID_BLOCK


def take(conn: sqlite3.Connection, session_id: str) -> int:
    """Hand the next block to ``session_id`` inside the caller's write transaction; its first id. The block lies above
    every id this file's ``messages`` has given out, deleted rows included, and above every block taken before."""
    given = conn.execute(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM messages), 0), "
        "COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'messages'), 0))").fetchone()[0]
    first_id = (given // SESSION_ID_BLOCK + 1) * SESSION_ID_BLOCK
    last_block = conn.execute("SELECT MAX(first_id) FROM session_id_blocks").fetchone()[0]
    if last_block is not None:
        first_id = max(first_id, last_block + SESSION_ID_BLOCK)
    conn.execute("INSERT INTO session_id_blocks (first_id, session_id) VALUES (?, ?)", (first_id, session_id))
    return first_id


def session_for(conn: sqlite3.Connection, message_id: int) -> Optional[str]:
    """The session whose block holds ``message_id``, or None."""
    row = conn.execute(
        "SELECT first_id, session_id FROM session_id_blocks WHERE first_id <= ? ORDER BY first_id DESC LIMIT 1",
        (message_id,)).fetchone()
    return row[1] if row is not None and message_id < row[0] + SESSION_ID_BLOCK else None
