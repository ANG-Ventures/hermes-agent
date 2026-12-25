"""What the receiver has acknowledged, per session: the loop's own small file, beside no store.

It is a record of answers, not a source of truth. A push whose answer never came leaves its session not ``sure``, and
the loop then asks the receiver where the copy stands before it sends again. So the process may be killed at any
point; each start asks once about every session. A lost file costs a question and one more copy of its summary tree per session, no message row.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional


class StateLocked(RuntimeError):
    """Another loop or seed uses this state file."""


@dataclass
class Sent:
    """The copy of one session as last acknowledged under ``epoch``. ``home``: the store it is copied from."""

    home: str
    epoch: int
    head: str = ""
    version: int = 0
    rows: int = 0
    #: export part -> digest of the value the copy holds
    parts: dict[str, str] = field(default_factory=dict)
    #: what the copy holds of the summary tree (``tree.next_piece``), and whether more of it is to be sent
    tree: Optional[dict[str, Any]] = None
    tree_due: bool = True
    sure: bool = True
    #: the preparation of the store that ``version`` belongs to (``SessionCopyReader.generation``)
    generation: int = 0
    #: the next whole-session batch replaces rows the copy holds, so it must be one batch
    replaces: bool = False
    #: another computer holds the session now: what is sent is filed beside the conversation
    tail: bool = False

    def start_over(self, head: str) -> None:
        self.head, self.version, self.rows = head, 0, 0
        self.parts, self.tree, self.tree_due, self.replaces = {}, None, True, True


class SyncState:
    """The state file at *path*, held by one process at a time."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            self._conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            self._conn.execute("BEGIN EXCLUSIVE")
            self._conn.execute("CREATE TABLE IF NOT EXISTS sent (session_id TEXT PRIMARY KEY, home TEXT NOT NULL, "
                               "generation INTEGER NOT NULL, version INTEGER NOT NULL, settled INTEGER NOT NULL, "
                               "value TEXT NOT NULL)")
            # The receiver may be another one now, or an older copy of itself: a new process asks about each session.
            self._conn.execute("UPDATE sent SET settled = 0, value = json_set(value, '$.sure', json('false'))")
            self._conn.execute("COMMIT")
        except sqlite3.OperationalError as error:
            self._conn.close()
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise StateLocked(f"{path} is in use by another process") from error

    def close(self) -> None:
        self._conn.close()

    def get(self, session_id: str) -> Optional[Sent]:
        row = self._conn.execute("SELECT value FROM sent WHERE session_id = ?", (session_id,)).fetchone()
        return Sent(**json.loads(row[0])) if row else None

    def put(self, session_id: str, sent: Sent) -> None:
        self._conn.execute("INSERT OR REPLACE INTO sent VALUES (?, ?, ?, ?, ?, ?)", (
            session_id, sent.home, sent.generation, sent.version, sent.sure and not sent.tree_due, json.dumps(asdict(sent))))

    def settled(self, home: str, generation: int) -> dict[str, int]:
        """Session id -> the version its copy is at, for each session of *home*, as prepared at *generation*,
        with nothing in doubt."""
        return dict(self._conn.execute("SELECT session_id, version FROM sent WHERE home = ? AND generation = ? "
                                       "AND settled", (home, generation)))
