"""D2 records (slice S01): the wait, attribute and link-release tables; and boards shared with code that predates them."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def test_a_new_and_an_upgraded_board_have_the_pinned_tables_and_columns(home):
    db = kb.init_db()
    for upgraded in (False, True):
        if upgraded:
            rec.make_legacy(db)
            kb._INITIALIZED_PATHS.discard(str(db.resolve()))
        with kb.connect_closing() as conn:
            assert rec.missing(conn, rec.D2_TABLES, rec.D2_COLUMNS) == {}


# --- code that knows nothing of the records ------------------------------------------------------

def _older_code_opens_and_writes(db):
    """What a process started before the deploy does to a board: its own schema script and triggers, then its writes,
    in its own shapes (``kanban_continuation`` inserts a link by position, obligations are read as ``cls(**row)``)."""
    from hermes_cli import kanban_lifecycle_guards as guards
    from hermes_cli import kanban_records_schema as krs
    from hermes_cli.kanban_work_obligations import Obligation

    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    old_schema = kb.SCHEMA_SQL.replace(krs.TABLES_SQL, "")
    assert "task_waits" not in old_schema
    conn.executescript(old_schema)
    guards.install(conn)
    conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_old', 'old', 'ready', 1)")
    conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_old', 'ace', 'b', 1)")
    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_old', 'commented', 1)")
    conn.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES ('t_old', 'running', 1)")
    conn.execute("INSERT INTO kanban_notify_subs (task_id, platform, chat_id, created_at) VALUES ('t_old', 'x', '1', 1)")
    conn.execute("INSERT OR IGNORE INTO task_links VALUES(?,?,'derived-from')", ("t_old", "t_child"))
    conn.execute("INSERT INTO obligations (id, task_id, source_key, class, holder_kind, state, state_since, created_at, "
                 "updated_at) VALUES ('ob', 't_old', 'blocked:1', 'decision', 'operator', 'open_unclaimed', 1, 1, 1)")
    assert Obligation.from_row(conn.execute("SELECT * FROM obligations").fetchone()).task_id == "t_old"
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = 't_old'")
    conn.execute("UPDATE kanban_initialization SET signature = 'older code'")
    conn.close()
    kbc._INITIALIZED_PATHS.discard(str(db.resolve()))


def test_older_code_keeps_working_on_a_migrated_board(home):
    db = kb.init_db()
    _older_code_opens_and_writes(db)
    with kb.connect_closing() as conn:   # current code again: nothing lost, nothing to repair
        for tables, added in ((rec.D1_TABLES, {}), (rec.D2_TABLES, rec.D2_COLUMNS), (rec.D3_TABLES, rec.D3_COLUMNS)):
            assert rec.missing(conn, tables, added) == {}
        assert kb.get_task(conn, "t_old").status == "blocked"
        assert kb.unblock_task(conn, "t_old") and len(kb.list_comments(conn, "t_old")) == 1


def test_tables_older_code_uses_by_position_are_not_widened(home):
    from dataclasses import fields

    from hermes_cli.kanban_work_obligations import Obligation

    kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.columns(conn, "task_links") == ["parent_id", "child_id", "kind"]
        assert {"class" if f.name == "cls" else f.name for f in fields(Obligation)} == set(rec.columns(conn, "obligations"))
