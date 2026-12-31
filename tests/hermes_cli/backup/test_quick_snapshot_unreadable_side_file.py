"""A quick snapshot of a board folder that also holds an old database copy nobody can read (t_d821b0b8).

2026-12-30: one ``kanban.db.corrupt.<hash>.bak`` from September cost the whole snapshot and the nightly backup.
A copy with such a rollback name is now not opened at all once its board is in the snapshot (t_9ba04277); one under any
other name still is.
"""

import json
import sqlite3
from pathlib import Path

import pytest

import hermes_cli.backup as bk

BOARD = "kanban/boards/work/kanban.db"
SIDE = "kanban/boards/work/kanban-corrupt-6222b99ffc7b98de.old"


@pytest.fixture
def home(tmp_path):
    root = tmp_path / ".hermes"
    _database(root / BOARD)
    return root


def _database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, data TEXT)")
    conn.executemany("INSERT INTO tasks(data) VALUES (?)", [("x" * 900,)] * 200)
    conn.commit()
    conn.close()


def _unreadable(path: Path) -> None:
    """SQLite's header and nothing behind it: the backup API refuses to copy it."""
    path.write_bytes(b"SQLite format 3\0" + b"\xa5" * 8176)


def _damaged(path: Path) -> None:
    """Copied without an error; the copy then fails the integrity check a restore makes."""
    path.unlink(missing_ok=True)
    _database(path)
    data = bytearray(path.read_bytes())
    data[4096 * 5:4096 * 8] = b"\xa5" * 4096 * 3
    path.write_bytes(data)


def _snapshot(home: Path, **options) -> tuple[Path, dict]:
    snap = home / "state-snapshots" / str(bk.create_quick_snapshot(hermes_home=home, **options))
    return snap, json.loads((snap / "manifest.json").read_text())


@pytest.mark.parametrize("spoil", [_unreadable, _damaged])
def test_an_old_copy_beside_a_board_is_left_out_by_name_and_the_rest_is_a_recovery_point(home, capsys, spoil):
    spoil(home / SIDE)
    snap, manifest = _snapshot(home)

    assert manifest["left_out"] == [SIDE] and manifest["failed_dbs"] == []
    assert SIDE in capsys.readouterr().out
    assert list(manifest["files"]) == [BOARD] and not (snap / SIDE).exists()
    (home / BOARD).unlink()
    assert bk.restore_quick_snapshot(snap.name, hermes_home=home) is True
    assert bk.verify_sqlite_integrity(home / BOARD)["valid"]


@pytest.mark.parametrize("spoil", [_unreadable, _damaged])
def test_a_live_board_that_cannot_be_copied_is_still_a_failed_database(home, capsys, spoil):
    _database(home / "kanban/boards/other/kanban.db")
    spoil(home / BOARD)
    _, manifest = _snapshot(home)
    assert manifest["failed_dbs"] == [BOARD] and not manifest.get("left_out")
    assert f"CRITICAL: could not snapshot DB file(s): {BOARD}" in capsys.readouterr().out


def test_an_incomplete_snapshot_is_stored_beside_folders_that_are_no_snapshots(home):
    """Two folders a person put there sort after every date, and took both places kept for incomplete snapshots."""
    _database(home / "kanban/boards/other/kanban.db")
    _unreadable(home / BOARD)
    notes = [home / "state-snapshots" / name for name in ("phantoms-1", "subs-2", "zz-3")]
    for folder in notes:
        folder.mkdir(parents=True)
    snap, _ = _snapshot(home)
    assert snap.is_dir() and all(folder.is_dir() for folder in notes)


def test_a_new_incomplete_snapshot_outlives_renamed_ones(home):
    _database(home / "kanban/boards/other/kanban.db")
    _unreadable(home / BOARD)
    for name in ("keep-1", "keep-2"):
        snap, _ = _snapshot(home)
        snap.rename(snap.with_name(name))
    assert _snapshot(home)[0].is_dir()


def test_rollback_copies_beside_their_board_are_left_out_unopened_and_counted(home, capsys):
    """The account-health board had ten, each opened and copied into every snapshot."""
    work = home / "kanban/boards/work"
    for name in ("kanban.db.bak-before-sweep", "kanban.db.close-ac10.bak", "kanban.db.pre-migrate"):
        _database(work / name)
    _unreadable(work / "kanban.db.corrupt.6222b99ffc7b98de.bak")
    lone = "kanban/boards/gone/kanban.db.bak-1"  # its board is not there: this is the only copy
    _database(home / lone)
    snap, manifest = _snapshot(home)

    assert sorted(manifest["files"]) == [lone, BOARD]
    assert manifest["left_out"] == manifest["failed_dbs"] == []  # the unreadable one was never tried
    assert [p.name for p in (snap / BOARD).parent.iterdir()] == ["kanban.db"]
    assert "left out of kanban/boards: 4 " in capsys.readouterr().out


def _over_the_cap(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO tasks(data) VALUES (?)", ("x" * 2_000_000,))
    conn.close()


@pytest.mark.parametrize("spoil, fault", [
    (_unreadable, "failed_dbs"), (_damaged, "failed_dbs"), (_over_the_cap, "oversized_skipped")])
def test_a_rollback_copy_is_taken_when_its_board_is_not_captured(home, capsys, spoil, fault):
    """It is then the only good copy of that board the snapshot can have."""
    good, other = f"{BOARD}.bak-1", "kanban/boards/other/kanban.db"
    for rel in (good, other, f"{other}.bak-1"):
        _database(home / rel)
    spoil(home / BOARD)
    snap, manifest = _snapshot(home, max_file_size=1_000_000)

    assert manifest[fault] == [BOARD]  # the board's own fault is still named
    assert set(manifest["files"]) - {BOARD} == {good, other}
    assert bk.verify_sqlite_integrity(snap / good)["valid"]
    assert "left out of kanban/boards: 1 " in capsys.readouterr().out


def test_no_rollback_copies_no_line(home, capsys):
    _snapshot(home)
    assert "rollback copies" not in capsys.readouterr().out
