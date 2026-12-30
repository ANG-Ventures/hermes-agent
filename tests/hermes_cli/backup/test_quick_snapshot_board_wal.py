"""A quick snapshot of a kanban board that is written while the snapshot is taken."""

import sqlite3
from pathlib import Path

import hermes_cli.backup as bk


def test_board_written_during_the_snapshot_passes_the_integrity_check(tmp_path, monkeypatch):
    """The board's live ``-wal`` was copied raw beside its consistent copy, and SQLite replayed it over that copy on
    the next open: "database disk image is malformed" for a healthy board."""
    home = tmp_path / ".hermes"
    board = home / "kanban" / "boards" / "work"
    board.mkdir(parents=True)
    writer = sqlite3.connect(str(board / "kanban.db"), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, data TEXT)")
    writer.execute("CREATE INDEX by_data ON tasks(data)")

    def write(start):
        writer.executemany("INSERT INTO tasks VALUES (?, ?)",
                           [(n, f"{n * 7919 % 1000:04}" * 100) for n in range(start, start + 200)])

    write(0)
    real_copy, real_rglob = bk._safe_copy_db, Path.rglob

    def copy_then_write(src, dst):
        done = real_copy(src, dst)
        write(200)
        writer.execute("PRAGMA wal_checkpoint(RESTART)")  # the pages above leave the WAL...
        write(400)                                        # ...which starts over with only these
        return done

    monkeypatch.setattr(bk, "_safe_copy_db", copy_then_write)
    # Directory order is the filesystem's; APFS lists kanban.db before kanban.db-wal.
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: iter(sorted(real_rglob(self, pattern))))
    snap_id = bk.create_quick_snapshot(hermes_home=home)
    writer.close()

    conn = sqlite3.connect(str(home / "state-snapshots" / snap_id / "kanban" / "boards" / "work" / "kanban.db"))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone() == (200,)
    finally:
        conn.close()
