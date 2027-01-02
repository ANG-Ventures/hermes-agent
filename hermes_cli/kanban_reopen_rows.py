"""A reopened card gets its moved history back on the board (t_5686e5b5).

The fleet retention job (hermes-home ``scripts/kanban-events-retention.py``, rule R8) moves the comments, runs and events of
a closed card to ``kanban-archive.db`` 2 days after the close. Many readers look at the live tables only, so a card must
not be open without them. The property:

    A card that is not done or archived has on the live board every comment, run and event that ``kanban-archive.db``
    held for it. Events that rule R4 deleted more than 7 days after a close are not brought back.

R4's events are in ``kanban-events-archive.db``, which is not opened here: reading one card there can hold the board's
write lock for more than half a second. Heartbeats and dispatcher noise that retention deleted stay deleted too.
"""
from __future__ import annotations

import json
import sqlite3

from hermes_cli.kanban_archive_read import ARCHIVE_NAME, _archive_path, exact_rows, known
from hermes_cli.kanban_comment_archive import CommentsNotMoved, _archive, _write_back, bring_back

_TABLES = ("task_comments", "task_runs", "task_events")


def bring_back_rows(conn: sqlite3.Connection, card: str) -> None:
    """Write every moved row of ``card`` back, inside the write transaction that reopens it and before its status changes:
    a reopen looks on the board for the run it has to void. A row that is on the board already is the newer and stays.

    ``ValueError`` when the archive cannot be read, or an id is taken by another card. Everything that can refuse comes
    before the first write, because ``reopen_task`` answers a refusal and commits."""
    moved = _moved_rows(conn, card)
    bring_back(conn, [card])   # those that the runtime moved are checked against its record first
    _write_back(conn, moved["task_comments"])
    for table in ("task_runs", "task_events"):
        columns = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        for row in moved[table]:
            _insert(conn, table, {k: v for k, v in known(row).items() if k in columns})


def _moved_rows(conn: sqlite3.Connection, card: str) -> dict[str, list[dict]]:
    """The card's rows in the archive that are not on the board, by table. No archive file: nothing was ever moved."""
    moved: dict[str, list[dict]] = {table: [] for table in _TABLES}
    path = _archive_path(conn)
    if path is None or not path.exists():
        return moved
    try:
        with _archive(path) as arch:
            for table in _TABLES:
                if arch.execute(f"PRAGMA table_info({table})").fetchone():
                    moved[table] = exact_rows(arch, f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (card,))
    except (CommentsNotMoved, sqlite3.Error) as exc:
        raise CommentsNotMoved(f"the history of {card} may be in {path}, which cannot be read ({exc}): try again, or put "
                               "that file back from a backup") from exc
    for table, rows in moved.items():
        here = dict(conn.execute(f"SELECT id, task_id FROM main.{table} WHERE id IN (SELECT value FROM json_each(?))",
                                 (json.dumps([r["id"] for r in rows]),)).fetchall())
        if any(owner != card for owner in here.values()):
            raise CommentsNotMoved(f"a row of {card} in {ARCHIVE_NAME} has the id of another card's row in {table}")
        moved[table] = [r for r in rows if r["id"] not in here]
    return moved


def _insert(conn: sqlite3.Connection, table: str, cells: dict) -> None:
    # A new ``review_requested`` event can open a review cycle (kanban_lifecycle_guards, trigger kanban_review_cycle_entry).
    # This one is old: its payload, which the trigger reads, follows in a second statement.
    later = cells.pop("payload", None) if cells.get("kind") == "review_requested" else None
    conn.execute(f"INSERT INTO main.{table} ({', '.join(cells)}) VALUES ({', '.join('?' * len(cells))})",
                 tuple(cells.values()))
    if later is not None:
        conn.execute("UPDATE main.task_events SET payload = ? WHERE id = ?", (later, cells["id"]))
