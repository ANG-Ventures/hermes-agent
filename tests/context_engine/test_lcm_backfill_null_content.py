"""search_content backfill: NULL-content rows leave the pending set; real decrypt failures stop warning (t_c9a3fed9).

Live 2026-11-29/30: "search_content backfill: 1 row(s) undecryptable, leaving NULL" at every engine start (755
lines by 10:07). The row was a session_meta row with NULL content: nothing to index, yet it stayed NULL and was
re-selected forever, so the O(1) "nothing pending" return never applied again.
"""
from __future__ import annotations

import logging
from pathlib import Path

import plugins.context_engine.lcm.store as store_mod
from plugins.context_engine.lcm.storage_security import AEAD_PREFIX
from plugins.context_engine.lcm.store import MessageStore


def _pending(conn) -> list[int]:
    return [r[0] for r in conn.execute("SELECT store_id FROM messages WHERE search_content IS NULL ORDER BY store_id")]


def test_null_content_row_gets_empty_search_content_and_undecryptable_row_stops_warning(tmp_path, caplog,
                                                                                        monkeypatch):
    monkeypatch.setattr(store_mod, "_UNDECRYPTABLE_LOGGED", False, raising=False)
    db = str(tmp_path / "lcm.db")
    st = MessageStore(db_path=db)
    conn = st._conn
    assert conn is not None and not st._cipher.enabled  # no key: an AEAD row raises RuntimeError on decrypt
    conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s', 'session_meta', NULL, 1.0)")
    null_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s', 'user', ?, 2.0)",
                 (AEAD_PREFIX + "AAAAAAAAAAAAAAAAAAAA",))
    bad_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("UPDATE messages SET search_content = NULL")
    conn.commit()
    st.close()

    with caplog.at_level(logging.INFO, logger=store_mod.logger.name):
        first = MessageStore(db_path=db)
    assert first._conn.execute("SELECT search_content FROM messages WHERE store_id = ?",
                               (null_id,)).fetchone()[0] == ""
    assert _pending(first._conn) == [bad_id]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "backfill" in r.getMessage()]
    first.close()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=store_mod.logger.name):
        second = MessageStore(db_path=db)
    assert _pending(second._conn) == [bad_id]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not [r for r in caplog.records if "undecryptable" in r.getMessage()]  # once per process, not per start
    second.close()
