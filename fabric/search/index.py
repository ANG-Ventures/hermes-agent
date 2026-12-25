"""The central store's own full-text index: the tables a computer's store has, over the rows the pushes brought.

``messages`` and ``sessions`` carry the names and columns the store's search code reads, so
``open_persistence_reader`` on the central store file answers a query with the code, the routes and the filters a
computer's own store answers it with. ``messages`` is a view of the conversation rows (no text is stored twice).
``sessions`` is a small table: a session's export is too long to be parsed for every hit.

Triggers on the receiver's tables keep the index in the transaction of the push, so the receiver needs no change and
a store that holds the index keeps it current under a plain ``python -m fabric.receiver serve`` too. Tails are not in
the index: they are not part of a conversation (``door`` reads their few rows).

A row's ``id`` here is the row's place in the central store, not the source store's row id. ``display_order`` names
another row by the source's id, so the view translates it.
"""
from __future__ import annotations

import sqlite3

from persistence.conversation.search import FTS_TOOL_CONTENT_PREFIX_CHARS

#: The columns the store's search SQL reads of a message, beside the ones the view names itself.
_COLUMNS = ("role", "content", "tool_calls", "tool_name", "timestamp", "active", "compacted", "_compressed_summary",
            "display_kind", "display_metadata")
#: The columns of ``sessions``, by their name in the session's export.
_SESSION = ("source", "model", "started_at", "user_id", "chat_id", "chat_type")


def _row(name: str, row: str) -> str:
    return f"json_extract({row}.row, '$.{name}')"


def _indexed(row: str) -> str:
    """The word index's three values for *row*: a tool row's content counts up to the store's own prefix."""
    content = _row("content", row)
    return (f"CASE WHEN {_row('role', row)} = 'tool' THEN substr(COALESCE({content}, ''), 1, "
            f"{FTS_TOOL_CONTENT_PREFIX_CHARS}) ELSE {content} END, {_row('tool_name', row)}, {_row('tool_calls', row)}")


def _in_trigram(row: str) -> str:
    """Whether *row* is in the substring index: not a tool row, and its session is one the store indexes."""
    return (f"{_row('role', row)} <> 'tool' AND "
            f"EXISTS (SELECT 1 FROM sessions WHERE id = {row}.session_id AND substring_indexed)")


def _add(row: str) -> str:
    return f"""
    INSERT INTO messages_fts(rowid, content, tool_name, tool_calls) VALUES ({row}.rowid, {_indexed(row)});
    INSERT INTO messages_fts_trigram(rowid, content, tool_name)
        SELECT {row}.rowid, {_row('content', row)}, {_row('tool_name', row)} WHERE {_in_trigram(row)};"""


def _drop(row: str) -> str:
    return f"""
    INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls)
        VALUES ('delete', {row}.rowid, {_indexed(row)});
    INSERT INTO messages_fts_trigram(messages_fts_trigram, rowid, content, tool_name)
        SELECT 'delete', {row}.rowid, {_row('content', row)}, {_row('tool_name', row)} WHERE {_in_trigram(row)};"""


_TEXT_CHANGED = " OR ".join(f"{_row(name, 'old')} IS NOT {_row(name, 'new')}"
                            for name in ("content", "tool_name", "tool_calls", "role"))


def _put_session(row: str, source: str = "") -> str:
    """Write the ``sessions`` row of the copy_sessions row *row* (*source*: the FROM clause that names it).

    The store leaves scheduled sessions and delegate children out of its substring index. Here that is decided once,
    when a session first arrives: a row may only be taken out of an index it was put into."""
    config = f"json_extract({row}.export, '$.session.model_config')"
    values = ", ".join(f"json_extract({row}.export, '$.session.{name}')" for name in _SESSION)
    return f"""
    INSERT INTO sessions (id, {', '.join(_SESSION)}, substring_indexed)
        SELECT {row}.session_id, {values},
               COALESCE(json_extract({row}.export, '$.session.source'), '') NOT IN ('cron', 'subagent')
               AND json_extract(CASE WHEN json_valid({config}) THEN {config} ELSE '{{}}' END, '$._delegate_from') IS NULL
        {source} WHERE 1
        ON CONFLICT (id) DO UPDATE SET {', '.join(f'{name} = excluded.{name}' for name in _SESSION)};"""


_ORDER = _row("display_order", "r")
_SCHEMA = f"""
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT, model TEXT, started_at REAL, user_id TEXT, chat_id TEXT, chat_type TEXT,
    substring_indexed INTEGER NOT NULL
);
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX idx_messages_session_any_uid ON copy_rows (session_id, message_uid) WHERE tail_id = 0;
CREATE VIEW messages AS
    SELECT r.rowid AS id, r.session_id AS session_id, r.message_uid AS message_uid,
           {', '.join(f"{_row(name, 'r')} AS {name}" for name in _COLUMNS)},
           CASE WHEN {_ORDER} = r.row_id THEN r.rowid
                ELSE COALESCE((SELECT o.rowid FROM copy_rows o WHERE o.session_id = r.session_id AND o.tail_id = 0
                               AND o.row_id = {_ORDER}),
                              r.rowid + {_ORDER} - r.row_id) END AS display_order
    FROM copy_rows r WHERE r.tail_id = 0;
CREATE VIEW messages_fts_src AS
    SELECT id, CASE WHEN role = 'tool' THEN substr(COALESCE(content, ''), 1, {FTS_TOOL_CONTENT_PREFIX_CHARS})
                    ELSE content END AS content, tool_name, tool_calls FROM messages;
CREATE VIEW messages_fts_trigram_src AS
    SELECT m.id AS id, m.session_id AS session_id, m.content AS content, m.tool_name AS tool_name
    FROM messages m JOIN sessions s ON s.id = m.session_id WHERE m.role <> 'tool' AND s.substring_indexed;
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content, tool_name, tool_calls, content='messages_fts_src', content_rowid='id');
CREATE VIRTUAL TABLE messages_fts_trigram USING fts5(
    content, tool_name, content='messages_fts_trigram_src', content_rowid='id', tokenize='trigram');

CREATE TRIGGER search_row_arrives AFTER INSERT ON copy_rows WHEN new.tail_id = 0 BEGIN {_add('new')}
END;
CREATE TRIGGER search_row_leaves AFTER DELETE ON copy_rows WHEN old.tail_id = 0 BEGIN {_drop('old')}
END;
CREATE TRIGGER search_row_set_aside AFTER UPDATE ON copy_rows WHEN old.tail_id = 0 AND new.tail_id <> 0
BEGIN {_drop('old')}
END;
-- A compaction writes every row again to clear a flag; the text index is touched only when the text changed.
CREATE TRIGGER search_row_changes AFTER UPDATE ON copy_rows
WHEN old.tail_id = 0 AND new.tail_id = 0 AND ({_TEXT_CHANGED}) BEGIN {_drop('old')} {_add('new')}
END;
-- The receiver writes a session's first rows before its session row, so they join the substring index here.
CREATE TRIGGER search_session_arrives AFTER INSERT ON copy_sessions
WHEN NOT EXISTS (SELECT 1 FROM sessions WHERE id = new.session_id) BEGIN {_put_session('new')}
    INSERT INTO messages_fts_trigram(rowid, content, tool_name)
        SELECT id, content, tool_name FROM messages_fts_trigram_src WHERE session_id = new.session_id;
END;
CREATE TRIGGER search_session_changes AFTER INSERT ON copy_sessions
WHEN EXISTS (SELECT 1 FROM sessions WHERE id = new.session_id) BEGIN {_put_session('new')}
END;
"""


def ensure(conn: sqlite3.Connection) -> bool:
    """Give the central store on *conn*, its writer's connection, the index; True when it was built now. Rows that
    were there before are indexed in the same transaction, so a store holds a whole index or none."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'messages_fts_trigram'").fetchone():
        return False
    try:
        conn.executescript(f"""BEGIN IMMEDIATE; {_SCHEMA} {_put_session('held', 'FROM copy_sessions held')}
            INSERT INTO messages_fts(messages_fts) VALUES ('rebuild');
            INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES ('rebuild');
            COMMIT;""")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return True
