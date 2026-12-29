"""Unit policy follows the persisted card through board moves (D3-22)."""
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_transfer
from hermes_cli import kanban_records_schema as schema
from tests.hermes_cli.test_kanban_delegation_runner_board import BOARD, OTHER, home, capture_spawn


def legacy_insert(conn, tid):
    # The parent writer supplies no card_kind column.
    conn.execute("INSERT INTO tasks(id,title,assignee,status,created_at) VALUES (?,?,'worker','ready',1)",
                 (tid, tid))


def test_old_writer_and_transfer(home):
    with kb.connect_closing(board=BOARD) as conn:
        legacy_insert(conn, "t_legacy")
        assert conn.execute("SELECT card_kind FROM tasks").fetchone()[0] == "delegation_unit"
    archive = str(home / "export.tar.gz")
    kanban_transfer.export_board(BOARD, archive)
    kanban_transfer.import_board(archive, slug="moved")
    with kb.connect_closing(board="moved") as conn:
        assert kb.get_task(conn, "t_legacy").card_kind == "delegation_unit"
        legacy_insert(conn, "t_plain")
        assert kb.get_task(conn, "t_plain").card_kind is None
        with pytest.raises(ValueError):
            dispatch.spawn_now(conn, "t_plain", board="moved")


def test_rename_old_connection_and_backfill(home):
    with kb.connect_closing(board=BOARD) as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_tasks_unit_insert")
        legacy_insert(conn, "t_before")
        with kb.write_txn(conn):
            schema.migrate(conn)
    kb.board_dir(BOARD).rename(kb.board_dir(BOARD).with_name("renamed"))
    with kb.connect_closing(board="renamed") as conn:
        legacy_insert(conn, "t_after")
        assert [r[0] for r in conn.execute("SELECT card_kind FROM tasks")] == ["delegation_unit"] * 2


@pytest.mark.parametrize("sweep", [dispatch.detect_crashed_workers, dispatch._reclaim_dead_workers])
def test_mixed_board_crash_and_capacity(home, monkeypatch, sweep):
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kb.connect_closing(board=OTHER) as conn:
        conn.execute("INSERT INTO tasks(id,title,assignee,status,created_at,card_kind) "
                     "VALUES ('t_unit','unit','worker','ready',1,'delegation_unit')")
        ordinary = kb.create_task(conn, title="ordinary", assignee="worker")
        for pid, tid in enumerate(("t_unit", ordinary), 99999801):
            kb.claim_task(conn, tid)
            dispatch._set_worker_pid(conn, tid, pid)
        assert dispatch.count_running_tasks(conn) == 1
        assert kb.count_running_tasks_host() == 1
        assert kb.count_running_by_placement(kb.list_boards())[OTHER][0] == 1
        sweep(conn, board=OTHER)
        kb.recompute_ready(conn)
        assert kb.get_task(conn, "t_unit").status == "blocked"
        assert kb.get_task(conn, ordinary).status == "ready"


@pytest.mark.parametrize("board,kind,other", [(BOARD, "delegation_unit", "card"), (OTHER, "card", "delegation_unit")])
def test_immutable_kind(home, board, kind, other):
    with kb.connect_closing(board=board) as conn:
        tid = kb.create_task(conn, title="fixed", assignee="worker")
        for value in (other, None):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE tasks SET card_kind=? WHERE id=?", (value, tid))
        assert kb.get_task(conn, tid).card_kind == kind


def test_runner_ignores_board(capture_spawn):
    assert capture_spawn(OTHER, card_kind="delegation_unit")[0][-1] == "delegation-unit"
    assert "chat" in capture_spawn(BOARD, card_kind=None)[0]
