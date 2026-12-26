"""What the receiver has acknowledged, per session: the loop's own small file, beside no store.

It is a record of answers, not a source of truth. A push whose answer never came leaves its session not ``sure``, and
the loop then asks the receiver where the copy stands before it sends again. So the process may be killed at any
point; each start asks once about every session. A lost file costs a question and one more copy of its summary tree per
session, no message row.

It also holds the marks of each store as last read (``SessionCopyReader.marks``), written before anything read then is
sent. So a store that was put back from a backup is noticed whenever that was done. Only when this file is lost as well
is it not.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from persistence.core.admin import SessionCopyMarks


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
    #: the version of the store at which what the copy holds was read: past ``version`` while a batch cut short is
    #: all it got, since its rows go as they are by then
    reach: int = 0
    #: export part -> digest of the value the copy holds
    parts: dict[str, str] = field(default_factory=dict)
    #: what the copy holds of the summary tree (``tree.next_piece``), and whether more of it is to be sent
    tree: Optional[dict[str, Any]] = None
    tree_due: bool = True
    sure: bool = True
    #: the push without an answer: the head, ``reach`` and ``moved_tree`` of the copy if it did arrive
    doubt: tuple[str, int, bool] = ("", 0, False)
    #: the copy was made from a state of the store that is no more, so it is compared with nothing and replaced
    void: bool = False
    #: the next whole-session batch replaces rows the copy holds, so it must be one batch
    replaces: bool = False
    #: the store went back since a summary tree of it was last sent: when it has none now, the copy is told so
    old_tree: bool = False
    #: the tree the copy holds is of the store a profile repair took the session from, and may be the only one there is:
    #: it goes when this store has one of its own, and for no other reason
    moved_tree: bool = False
    #: another computer holds the session now: what is sent is filed beside the conversation
    tail: bool = False
    #: the epoch and version of the copy this epoch's history was built on (a pull); 0 for one that began here
    base_epoch: int = 0
    base_version: int = 0

    def start_over(self, head: str) -> None:
        self.head, self.version, self.rows, self.reach = head, 0, 0, 0
        self.parts, self.tree, self.tree_due, self.replaces, self.void = {}, None, True, True, False


class SyncState:
    """The state file at *path*, held by one process at a time."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            self._conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            self._conn.execute("BEGIN EXCLUSIVE")
            self._conn.execute("CREATE TABLE IF NOT EXISTS sent (session_id TEXT PRIMARY KEY, home TEXT NOT NULL, "
                               "version INTEGER NOT NULL, settled INTEGER NOT NULL, value TEXT NOT NULL)")
            self._conn.execute("CREATE TABLE IF NOT EXISTS stores (home TEXT PRIMARY KEY, marks TEXT NOT NULL)")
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

    @contextmanager
    def _write(self, home: str, marks: SessionCopyMarks) -> Iterator[None]:
        """One transaction that also notes the marks of *home*'s store."""
        self._conn.execute("BEGIN")
        try:
            self._conn.execute("INSERT OR REPLACE INTO stores VALUES (?, ?)", (home, json.dumps(marks)))
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def put(self, session_id: str, sent: Sent, marks: SessionCopyMarks) -> None:
        """*marks*: of the store when what *sent* tells of was read, or later."""
        with self._write(sent.home, marks):
            self._conn.execute("INSERT OR REPLACE INTO sent VALUES (?, ?, ?, ?, ?)", (
                session_id, sent.home, sent.version, sent.sure and not sent.tree_due and not sent.void,
                json.dumps(asdict(sent))))

    def marks(self, home: str) -> SessionCopyMarks:
        row = self._conn.execute("SELECT marks FROM stores WHERE home = ?", (home,)).fetchone()
        return tuple((version, mark) for version, mark in json.loads(row[0])) if row else ()

    def void_after(self, home: str, shared: SessionCopyMarks) -> int:
        """*home*'s store went back to a state that still has the marks *shared*: the copies of anything it had after
        them are void. How many that is."""
        with self._write(home, shared):
            return self._conn.execute(
                "UPDATE sent SET settled = 0, value = json_set(value, '$.void', json('true'), "
                "'$.old_tree', json('true')) WHERE home = ? "
                "AND max(json_extract(value, '$.reach'), json_extract(value, '$.doubt[1]')) > ?",
                (home, max((version for version, _ in shared), default=-1))).rowcount

    def settled(self, home: str) -> dict[str, int]:
        """Session id -> the version its copy is at, for each session of *home* with nothing in doubt."""
        return dict(self._conn.execute("SELECT session_id, version FROM sent WHERE home = ? AND settled", (home,)))
