"""t_23b7c3c2: an engine opens three stores on one file; an unchanged schema is worked through once per process."""
import sqlite3
from contextlib import closing

import pytest

from plugins.context_engine.lcm import db_bootstrap, migrate_once


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate_once, "_MIGRATED", {})
    path = tmp_path / "lcm.db"
    _migrate(path)
    return path


def _migrate(path) -> list[str]:
    """The statements one pass on a new connection runs."""
    ran: list[str] = []
    with closing(sqlite3.connect(path)) as conn:
        conn.set_trace_callback(ran.append)
        migrate_once.migrate_once(conn)
        conn.commit()
    return ran


def _creates(statements) -> list[str]:
    return [s for s in statements if s.strip().upper().startswith(("CREATE", "ALTER"))]


def test_an_unchanged_schema_is_not_worked_through_again(db):
    assert _creates(_migrate(db))  # the pass after the one that changed things: proves nothing is left to do
    assert not _creates(_migrate(db))


def test_a_schema_another_connection_changed_is_migrated_again(db):
    _migrate(db), _migrate(db)
    with closing(sqlite3.connect(db)) as other:
        other.execute("DROP TABLE lcm_lifecycle_state")
        other.commit()
    _migrate(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='lcm_lifecycle_state'").fetchone()


def test_a_database_a_newer_build_stamped_is_still_refused(db):
    _migrate(db), _migrate(db)
    with closing(sqlite3.connect(db)) as other:
        other.execute("UPDATE metadata SET value='999' WHERE key='schema_version'")
        other.commit()
    with pytest.raises(db_bootstrap.SchemaVersionTooNewError):
        _migrate(db)


def test_a_replaced_file_is_migrated(db):
    _migrate(db), _migrate(db)
    db.unlink()
    assert _creates(_migrate(db))
