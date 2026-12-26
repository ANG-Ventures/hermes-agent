"""A migration that rebuilds a table the session copy stamps must put the copy's triggers back.

``DROP TABLE`` takes a table's triggers with it, and ``session_copy.prepare`` runs once, when an operator asks: after
such a migration writes go unstamped, and the sync loop refuses the store until somebody prepares it again. A store of
the first release with the session copy (``session_copy_store_v36.sql``), prepared, is opened by the code of today,
which runs every migration since. A migration restores the triggers with ``session_copy.prepare`` in its transaction,
when the store was prepared before it.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from persistence.sqlite import _schema
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.admin import session_copy

STORE = Path(__file__).with_name("session_copy_store_v36.sql")
ROWS = """
INSERT INTO sessions (id, source, started_at) VALUES ('s1', 'cli', 1.0);
INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s1', 'user', 'hello', 1.0);
INSERT INTO session_model_usage (session_id, model) VALUES ('s1', 'm');
"""


def _stamped_after_todays_open(path: Path) -> bool:
    """Whether a prepared store of schema 36 at *path* still stamps every write once today's code has opened it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(STORE.read_text(encoding="utf-8") + ROWS)
        assert session_copy.prepare(conn) is True and session_copy.prepared(conn)
        conn.commit()
    StoreHolder(path).close()
    with closing(sqlite3.connect(path)) as conn:
        assert [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("sessions", "messages", "session_model_usage")] == [1, 1, 1]
        return session_copy.prepared(conn)


def test_no_migration_leaves_a_prepared_store_unstamped(tmp_path):
    assert _stamped_after_todays_open(tmp_path / "state.db")


@pytest.mark.parametrize("table", ["sessions", "messages", "session_model_usage"])
@pytest.mark.parametrize("restores", [False, True], ids=["triggers lost", "triggers restored"])
def test_the_check_fails_for_a_migration_that_rebuilds_a_table_and_loses_its_triggers(
        tmp_path, monkeypatch, table, restores):
    """The check above on a tree with such a migration, written as the store's own are, with ``_rebuild_table``."""
    migrate = _schema._run_data_migrations

    def with_a_rebuild(holder, cursor, current_version, *args, **kwargs):
        migrate(holder, cursor, current_version, *args, **kwargs)
        ddl = cursor.execute("SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("PRAGMA legacy_alter_table=ON")          # the other tables' references stay on the new table
        _schema._rebuild_table(cursor, table, f"{table}_old", ddl, f"INSERT INTO {table} SELECT * FROM {table}_old")
        if restores:
            session_copy.prepare(cursor.connection)

    monkeypatch.setattr(_schema, "_run_data_migrations", with_a_rebuild)
    assert _stamped_after_todays_open(tmp_path / "state.db") is restores
