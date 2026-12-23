"""One row per workspace directory on one host: ``workspaces`` (ontology D3; ``records.workspaces``).

Store only; no caller yet (slice D3-05). A row says where files should be; only a probe proves they are there. A
failed read raises ``RecordsUnreadable``.
"""
from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

from hermes_cli.kanban_records_schema import query, read

_HERE = "state NOT IN ('moved','gone')"


@dataclass(frozen=True)
class Workspace:
    id: str
    owner_task_id: str
    host: str
    path: str
    kind: str
    state: str
    holder_run_id: Optional[int]
    source_id: Optional[str]
    created_at: int
    updated_at: int


def _insert(conn: sqlite3.Connection, **row) -> str:
    now = int(time.time())
    row = {"id": "ws_" + secrets.token_hex(6), **row, "created_at": now, "updated_at": now}
    conn.execute(f"INSERT INTO workspaces ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    return row["id"]


def place(conn: sqlite3.Connection, *, task_id: str, host: str, path: str, kind: str,
          run_id: Optional[int] = None) -> str:
    """The id of the directory at ``host:path``. A second card placed in a shared directory gets the same row; the
    owner stays the first card. ``run_id`` makes it live and names the holder."""
    row = conn.execute(f"SELECT id FROM workspaces WHERE host = ? AND path = ? AND {_HERE}", (host, path)).fetchone()
    if row is None:
        return _insert(conn, owner_task_id=task_id, host=host, path=path, kind=kind,
                       state="placeholder" if run_id is None else "live", holder_run_id=run_id)
    if run_id is not None:
        set_state(conn, row[0], "live", holder_run_id=run_id)
    return row[0]


def move(conn: sqlite3.Connection, workspace_id: str, *, host: str, path: str) -> str:
    """The files are now at ``host:path``: a new row, and the old one becomes ``moved``. Raises ``LookupError`` when
    ``workspace_id`` is not a present workspace, ``sqlite3.IntegrityError`` when another one is already there."""
    old = conn.execute(f"SELECT owner_task_id, kind, holder_run_id FROM workspaces WHERE id = ? AND {_HERE}",
                       (workspace_id,)).fetchone()
    if old is None:
        raise LookupError(f"no present workspace {workspace_id}")
    from hermes_cli.kanban_db_connect import write_txn

    with write_txn(conn, allow_nested=True):
        set_state(conn, workspace_id, "moved")
        return _insert(conn, owner_task_id=old[0], host=host, path=path, kind=old[1], state="live",
                       holder_run_id=old[2], source_id=workspace_id)


def set_state(conn: sqlite3.Connection, workspace_id: str, state: str, *,
              holder_run_id: Optional[int] = None) -> bool:
    """``holder_run_id`` is stored as given: a state change without one clears the holder."""
    return conn.execute("UPDATE workspaces SET state = ?, holder_run_id = ?, updated_at = ? WHERE id = ?",
                        (state, holder_run_id, int(time.time()), workspace_id)).rowcount == 1


def current(conn: sqlite3.Connection, task_id: str) -> Optional[Workspace]:
    """The directory the card works in; follows ``tasks.workspace_of`` to the card that owns it."""
    seen: set = set()
    while task_id not in seen:
        seen.add(task_id)
        rows = query(conn, "SELECT workspace_of FROM tasks WHERE id = ?", (task_id,))
        if not rows or not rows[0][0]:
            break
        task_id = rows[0][0]
    found = read(conn, Workspace, "workspaces", f"WHERE owner_task_id = ? AND {_HERE} ORDER BY rowid DESC LIMIT 1",
                 (task_id,))
    return found[0] if found else None
