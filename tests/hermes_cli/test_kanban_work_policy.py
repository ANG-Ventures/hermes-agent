"""Unit policy follows the persisted card through board moves (D3-22)."""
import os
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_transfer
from hermes_cli import kanban_records_schema as schema
from tests.hermes_cli.test_kanban_delegation_runner_board import BOARD, OTHER

pytest_plugins = ["tests.hermes_cli.test_kanban_delegation_runner_board"]


def legacy_insert(conn, tid):
    # The parent writer supplies no card_kind column.
    conn.execute("INSERT INTO tasks(id,title,assignee,status,created_at) VALUES (?,?,'worker','ready',1)",
                 (tid, tid))


def test_rename_alias_does_not_select_runner(home):
    kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    kb.board_aliases_path().write_text('{"delegations":"moved"}')
    with kb.connect_closing(board="moved") as conn:
        tid = kb.create_task(conn, title="Fix docs", body="Update the README", assignee="worker")
        assert kb.get_task(conn, tid).card_kind == "card"
        unit = kb.create_task(conn, title="unit", board=BOARD, assignee="worker")
        assert kb.get_task(conn, unit).card_kind == "delegation_unit"


def test_decomposition_does_not_use_legacy_default(home):
    from hermes_cli.kanban_db_graph import decompose_triage_task

    kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    with kb.connect_closing(board="moved") as conn:
        root = kb.create_task(conn, title="root", triage=True)
        child, = decompose_triage_task(conn, root, root_assignee="worker",
                                       children=[{"title": "child", "assignee": "worker"}])
        assert kb.get_task(conn, child).card_kind == "card"


@pytest.mark.parametrize("dry_run", [False, True])
def test_same_tick_profile_capacity(home, all_assignees_spawnable, dry_run):
    with kb.connect_closing(board=OTHER) as conn:
        conn.execute("INSERT INTO tasks(id,title,assignee,status,created_at,card_kind,priority) "
                     "VALUES ('t_unit','unit','worker','ready',1,'delegation_unit',10)")
        ordinary = kb.create_task(conn, title="ordinary", assignee="worker")
        res = dispatch.dispatch_once(conn, board=OTHER, spawn_fn=lambda *a, **kw: os.getpid(),
                                     dry_run=dry_run, max_in_progress_per_profile=1)
        assert [row[0] for row in res.spawned] == ["t_unit", ordinary]


def test_legacy_archive_canonical_restore(home):
    with kb.connect_closing(board=BOARD) as conn:
        conn.execute("DROP TRIGGER trg_tasks_unit_insert")
        legacy_insert(conn, "t_legacy")
    archive = str(home / "legacy.tar.gz")
    kanban_transfer.export_board(BOARD, archive)
    kb.board_dir(BOARD).rename(kb.board_dir("saved"))
    kb._INITIALIZED_PATHS.clear()
    kanban_transfer.import_board(archive, slug=BOARD)
    with kb.connect_closing(board=BOARD) as conn:
        assert kb.get_task(conn, "t_legacy").card_kind == "delegation_unit"


@pytest.mark.parametrize("source,target", [(BOARD, "moved"), (OTHER, BOARD)])
def test_legacy_archive_uses_source_identity(home, source, target):
    with kb.connect_closing(board=source) as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_tasks_unit_insert")
        legacy_insert(conn, "t_old")
    archive = str(home / "old.tar.gz")
    kanban_transfer.export_board(source, archive)
    if target == BOARD:
        kb.board_dir(BOARD).rename(kb.board_dir("saved"))
        kb._INITIALIZED_PATHS.clear()
    kanban_transfer.import_board(archive, slug=target)
    with kb.connect_closing(board=target) as conn:
        assert kb.get_task(conn, "t_old").card_kind == ("delegation_unit" if source == BOARD else "card")


@pytest.mark.parametrize("move", ["import", "legacy_rename"])
def test_explicit_launch_after_move(home, all_assignees_spawnable, move):
    if move == "import":
        archive = str(home / "units.tar.gz")
        kanban_transfer.export_board(BOARD, archive)
        kanban_transfer.import_board(archive, slug="moved")
        kb.board_dir(BOARD).rename(kb.board_dir("saved"))
    else:
        with kb.connect_closing(board=BOARD) as conn:
            conn.execute("DROP TRIGGER trg_tasks_unit_insert")
            legacy_insert(conn, "t_before")
        kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    kb.board_aliases_path().write_text('{"delegations":"moved"}')
    kb._INITIALIZED_PATHS.clear()
    kb.init_db(board=BOARD)
    with kb.connect_closing(board=BOARD) as conn:
        if move == "legacy_rename":
            legacy_insert(conn, "t_after")
            for tid in ("t_before", "t_after"):
                assert kb.get_task(conn, tid).card_kind == "delegation_unit"
        unit = kb.create_task(conn, title="unit", board=BOARD, assignee="worker")
        assert dispatch.spawn_now(conn, unit, board=BOARD, spawn_fn=lambda *a, **kw: os.getpid()) == os.getpid()
        plain = kb.create_task(conn, title="docs", board="moved", assignee="worker")
        assert kb.get_task(conn, plain).card_kind == "card"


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
