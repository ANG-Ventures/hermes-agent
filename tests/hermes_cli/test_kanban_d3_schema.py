"""D3 records (slice D3-00): the tables of run workers, workspaces, owed wakes and board identity."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def test_a_legacy_board_opened_once_has_every_pinned_table_and_column(home):
    db = kb.init_db()
    rec.make_legacy(db)
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D3_TABLES, rec.D3_COLUMNS) == {}


def test_a_wake_is_owed_once_per_event_and_recipient(home):
    kb.init_db()
    owe = ("INSERT OR IGNORE INTO owed_wakes (id, task_id, cause_event_id, recipient, trigger, state, created_at, "
           "updated_at) VALUES (?, 't_1', 5, ?, 'completed', 'owed', 1, 1)")
    with kb.connect_closing() as conn:
        assert [conn.execute(owe, row).rowcount for row in (("ow_1", "a"), ("ow_2", "a"), ("ow_3", "b"))] == [1, 0, 1]


def test_each_board_keeps_one_id_of_its_own(home):
    def identity(board):
        with kb.connect_closing(board=board) as conn:
            return [tuple(r) for r in conn.execute("SELECT board_id, slug FROM board_identity")]
    kb.init_db()
    kb.create_board("side")
    first = {b: identity(b) for b in ("default", "side")}
    kb._INITIALIZED_PATHS.clear()
    kb.init_db(board="side")
    assert identity("side") == first["side"] and [r[1] for rows in first.values() for r in rows] == ["default", "side"]
    assert first["default"][0][0] != first["side"][0][0]


def test_a_file_no_board_owns_gets_no_id(home, tmp_path):
    kb.init_db(tmp_path / "copy.db")
    assert sqlite3.connect(tmp_path / "copy.db").execute("SELECT COUNT(*) FROM board_identity").fetchone()[0] == 0


def test_a_file_named_by_a_path_pin_gets_no_id(home, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — the sandbox ignores the pin under test; home and pin are in tmp_path
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "pinned.db"))
    with kb.connect_closing() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM board_identity")] == []
