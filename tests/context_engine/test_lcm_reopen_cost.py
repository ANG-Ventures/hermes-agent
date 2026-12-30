"""t_65ab534b: a fresh session opens the three stores of lcm.db again; for an unchanged file that must stay cheap, and
every change it has to react to must still be seen."""
import contextvars
import sqlite3
from contextlib import closing

import pytest

from plugins.context_engine.lcm import config as lcm_config
from plugins.context_engine.lcm import db_bootstrap, migrate_once
from plugins.context_engine.lcm.dag import SummaryDAG, build_nodes_fts_spec
from plugins.context_engine.lcm.lifecycle_state import LifecycleStateStore
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec
from tests.lock_releases import count_lock_releases

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate_once, "_MIGRATED", {})
    monkeypatch.setattr(migrate_once, "_OPENED", {}, raising=False)
    path = tmp_path / "home" / "lcm.db"
    for _ in range(3):  # the first makes the tables, the next find nothing to do
        _open_all(path)
        db_bootstrap.join_background_integrity_scans(timeout=30)
    return path


def _open_all(path) -> None:
    for store in (MessageStore, SummaryDAG, LifecycleStateStore):
        store(path).close()


def _other(path, *statements) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def _triggers(path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}


def test_opening_an_unchanged_store_again_is_cheap(db):
    assert count_lock_releases(lambda: _open_all(db)) < 100  # 285 when every opening worked through the schema


def test_a_trigger_another_process_dropped_is_put_back(db):
    before = _triggers(db)
    _other(db, "DROP TRIGGER msg_fts_insert")
    MessageStore(db).close()
    assert _triggers(db) == before


def test_an_index_that_lost_a_part_is_repaired(db):
    _other(db, "DROP TABLE nodes_fts_docsize")
    SummaryDAG(db).close()
    with closing(sqlite3.connect(db)) as conn:
        assert not db_bootstrap._fts_needs_rebuild_structural(conn, build_nodes_fts_spec())


def test_an_index_that_no_longer_loads_is_looked_at(db):
    """Damage inside a table leaves the schema as it was."""
    _other(db, "DELETE FROM messages_fts_config")
    with closing(sqlite3.connect(db)) as conn:
        assert migrate_once.index_wants_a_look(conn, build_message_fts_spec())


def test_rows_without_search_text_are_still_filled(db):
    _other(db, "DROP TRIGGER IF EXISTS msg_search_content_default")
    _open_all(db), _open_all(db)
    # Only the store's own openings are under test: keep the row NULL past the insert.
    _other(db, "INSERT INTO messages(session_id, role, content, timestamp) VALUES('s', 'user', 'a pelican', 1.0)",
           "UPDATE messages SET search_content = NULL")
    MessageStore(db).close()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT search_content FROM messages").fetchall() == [("a pelican",)]


def test_a_timed_check_that_is_due_still_runs(db, monkeypatch):
    asked = []
    monkeypatch.setattr(db_bootstrap, "_dispatch_background_integrity_scan",
                        lambda _conn, spec, **kwargs: asked.append((spec.table_name, kwargs["parity"])) or True)
    _open_all(db)
    assert asked == []
    _other(db, "UPDATE metadata SET value = '1.0' WHERE key LIKE 'fts_parity_checked_at:%'")
    _open_all(db)
    assert asked == [("messages_fts", True), ("nodes_fts", True)]


def test_an_unfinished_rebuild_is_never_taken_for_a_settled_store(db, monkeypatch):
    monkeypatch.setattr(migrate_once, "_OPENED", {})
    monkeypatch.setattr(migrate_once, "rebuild_left_something", lambda _conn, _spec: True)
    _open_all(db), _open_all(db)
    assert {store for store, _path in migrate_once._OPENED} == {"lifecycle"}


def test_a_store_a_newer_build_stamped_is_still_refused(db):
    _other(db, "UPDATE metadata SET value = '999' WHERE key = 'schema_version'")
    for store in (MessageStore, SummaryDAG, LifecycleStateStore):
        with pytest.raises(db_bootstrap.SchemaVersionTooNewError):
            store(db)


def test_a_store_in_place_of_a_deleted_one_gets_its_tables(db):
    for path in db.parent.glob("lcm.db*"):
        path.unlink()
    _open_all(db)
    assert "msg_fts_insert" in _triggers(db)


def test_one_engine_build_reads_the_config_once_and_the_next_sees_an_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    config.write_text("lcm: {context_threshold: 0.4}\n", encoding="utf-8")
    reads = []
    real = lcm_config._read_config_yaml
    monkeypatch.setattr(lcm_config, "_read_config_yaml", lambda: reads.append(1) or real())
    with lcm_config.one_config_read():
        assert lcm_config.LCMConfig.from_env().context_threshold == 0.4
        started_meanwhile = contextvars.copy_context()  # what a thread started by the build keeps
    assert len(reads) == 1
    config.write_text("lcm: {context_threshold: 0.6}\n", encoding="utf-8")
    assert lcm_config.LCMConfig.from_env().context_threshold == 0.6
    assert started_meanwhile.run(lcm_config._hermes_lcm_value, "context_threshold") == 0.6
