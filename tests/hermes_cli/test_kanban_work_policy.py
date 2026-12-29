"""Unit policy follows the persisted card through board moves (D3-22)."""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_transfer
from hermes_cli import kanban_records_schema as schema
from tests.hermes_cli.test_kanban_delegation_runner_board import BOARD, OTHER
from tools.async_delegation_kanban import card_body
from hermes_cli.kanban import run_slash

pytest_plugins = ["tests.hermes_cli.test_kanban_delegation_runner_board"]


def legacy_insert(conn, tid):
    # The parent writer supplies no card_kind column.
    conn.execute("INSERT INTO tasks(id,title,assignee,status,created_at) VALUES (?,?,'worker','ready',1)",
                 (tid, tid))


def legacy_unit(conn, tid):
    """The row that delegate_task's launcher wrote before ``card_kind``."""
    attempt = f"deleg_{tid}:g0|deleg_{tid}:g0:1"
    conn.execute("INSERT INTO tasks(id,title,body,idempotency_key,assignee,status,created_at) "
                 "VALUES (?,?,?,?,'worker','ready',1)",
                 (tid, f"deleg {tid}: do it", "origin: cli\n\n" + card_body(f"deleg_{tid}", attempt, Path("/h")), attempt))


def legacy_quote(conn, tid):
    """An ordinary card whose text quotes a unit's body, with an idempotency key of its own."""
    legacy_insert(conn, tid)
    conn.execute("UPDATE tasks SET body=?, idempotency_key='nightly' WHERE id=?",
                 ("Why did this unit stop?\n" + card_body("deleg_x", "deleg_x:g0:1", Path("/h")), tid))


def legacy_cut(conn):
    """Ordinary cards that quote the record of their own key, but not whole: no unit runner can read them."""
    whole = card_body("deleg_x", "nightly", Path("/h"))
    cuts = {"t_cut_quote": whole[:whole.index("deleg_x")], "t_cut_end": whole[:-1],
            "t_cut_home": whole[:whole.index(', "profile_home"')] + "}"}
    for tid, line in cuts.items():
        legacy_insert(conn, tid)
        conn.execute("UPDATE tasks SET body=?, idempotency_key='nightly' WHERE id=?", (f"Why?\n{line}\nEnd", tid))
    return dict.fromkeys(cuts)


def kinds(board):
    with kb.connect_closing(board=board) as conn:
        return dict(conn.execute("SELECT id, card_kind FROM tasks").fetchall())


def as_before_identity(board):
    """The file as an export from before PR 1295 and D3-22 has it."""
    db = sqlite3.connect(kb.kanban_db_path(board=board))
    db.executescript("DROP TABLE board_identity; DROP TRIGGER IF EXISTS trg_tasks_unit_insert; "
                     "DROP TRIGGER trg_tasks_kind_fixed;")
    db.close()


@pytest.mark.parametrize("identity", [False, True])
@pytest.mark.parametrize("source,name", [
    (BOARD, BOARD), ("moved", BOARD), ("alias", BOARD), ("alias", "copy"), (OTHER, BOARD)])
def test_archive_not_migrated(home, source, name, identity):
    """Neither name of an archive makes a unit; "alias" is a renamed board exported by its retired name."""
    board = source if source == OTHER else BOARD
    with kb.connect_closing(board=board) as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_tasks_unit_insert")
        legacy_insert(conn, "t_plain")
        legacy_quote(conn, "t_quote")
        cut = legacy_cut(conn)
        legacy_unit(conn, "t_unit")
    if not identity:
        as_before_identity(board)
    if source in ("moved", "alias"):
        kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    if source == "alias":
        kb.board_aliases_path().write_text('{"delegations":"moved"}')
    archive = str(home / "old.tar.gz")
    kanban_transfer.export_board(BOARD if source == "alias" else source, archive)
    kb.board_aliases_path().unlink(missing_ok=True)
    if source in (BOARD, OTHER):
        kb.board_dir(BOARD).rename(kb.board_dir("saved"))
    kb._INITIALIZED_PATHS.clear()
    kanban_transfer.import_board(archive, slug=name)
    assert kinds(name) == {"t_plain": "card", "t_quote": "card", "t_unit": "delegation_unit",
                           **dict.fromkeys(cut, "card")}


def test_rename_before_upgrade_backfills_units_only(home):
    with kb.connect_closing(board=BOARD) as conn:
        conn.execute("DROP TRIGGER trg_tasks_unit_insert")
        legacy_unit(conn, "t_unit")
    kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    db = sqlite3.connect(kb.kanban_db_path(board="moved"))  # old code: no migration on open
    legacy_insert(db, "t_plain")
    legacy_quote(db, "t_quote")
    cut = legacy_cut(db)
    db.commit()
    db.close()
    kb._INITIALIZED_PATHS.clear()
    kb.init_db(board="moved")
    want = {"t_unit": "delegation_unit", "t_plain": None, "t_quote": None, **cut}
    assert kinds("moved") == want
    with kb.connect_closing(board="moved") as conn:  # old code goes on writing after the upgrade
        legacy_unit(conn, "t_unit2")
        legacy_insert(conn, "t_plain2")
    want.update(t_unit2="delegation_unit", t_plain2=None)
    assert kinds("moved") == want
    # An export of it, also under the retired name, does not turn the ordinary cards into units.
    kb.board_aliases_path().write_text('{"delegations":"moved"}')
    archive = str(home / "moved.tar.gz")
    kanban_transfer.export_board(BOARD, archive)
    kanban_transfer.import_board(archive, slug="copy")
    assert kinds("copy") == {tid: kind or "card" for tid, kind in want.items()}


@pytest.mark.parametrize("moved", [False, True])
def test_kanban_create_never_makes_a_unit(home, moved):
    from tools import kanban_tools

    if moved:
        kb.board_dir(BOARD).rename(kb.board_dir("moved"))
        kb.board_aliases_path().write_text('{"delegations":"moved"}')
        kb._INITIALIZED_PATHS.clear()
    said = json.loads(kanban_tools._handle_create(
        {"title": "Fix docs", "assignee": "worker", "board": BOARD, "unhomed": True}))
    assert "only delegate_task" in said["error"]
    assert "only delegate_task" in run_slash(f"--board {BOARD} create Docs --assignee worker --unhomed")
    assert kinds("moved" if moved else BOARD) == {}


def test_tick_does_not_count_running_units(home, all_assignees_spawnable):
    """RD-7: ``delegation.max_concurrent_children`` is the only limit on units."""
    for cap in ("max_spawn", "max_in_progress", "max_in_progress_per_profile"):
        with kb.connect_closing(board=BOARD) as conn:
            running, ready = (kb.create_task(conn, title=f"{cap} {i}", assignee="worker") for i in range(2))
            kb.claim_task(conn, running)
            dispatch._set_worker_pid(conn, running, os.getpid())
            res = dispatch.dispatch_once(conn, board=BOARD, spawn_fn=lambda *a, **kw: os.getpid(), **{cap: 1})
            assert [row[0] for row in res.spawned] == [ready], cap


def test_rename_alias_does_not_select_runner(home):
    kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    kb.board_aliases_path().write_text('{"delegations":"moved"}')
    with kb.connect_closing(board="moved") as conn:
        tid = kb.create_task(conn, title="Fix docs", body="Update the README", assignee="worker")
        assert kb.get_task(conn, tid).card_kind == "card"
        named = kb.create_task(conn, title="Fix docs too", board=BOARD, assignee="worker")
        assert kb.get_task(conn, named).card_kind == "card"
        unit = kb.create_task(conn, title="unit", board=BOARD, assignee="worker", delegation_unit=True)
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
        legacy_unit(conn, "t_legacy")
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
        (legacy_unit if source == BOARD else legacy_insert)(conn, "t_old")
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
            legacy_unit(conn, "t_before")
        kb.board_dir(BOARD).rename(kb.board_dir("moved"))
    kb.board_aliases_path().write_text('{"delegations":"moved"}')
    kb._INITIALIZED_PATHS.clear()
    kb.init_db(board=BOARD)
    with kb.connect_closing(board=BOARD) as conn:
        if move == "legacy_rename":
            legacy_unit(conn, "t_after")
            for tid in ("t_before", "t_after"):
                assert kb.get_task(conn, tid).card_kind == "delegation_unit"
        unit = kb.create_task(conn, title="unit", board=BOARD, assignee="worker", delegation_unit=True)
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
