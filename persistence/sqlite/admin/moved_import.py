"""``ProfileRepairAdmin.import_moved_session``: a session of another store put into this one, in short writes.

Indexing one message costs 1.5 to 5 ms, so a chat of 4,000 in one write kept every other writer out for 20 s and more, and
for longer when it took the place of an older copy. The messages go in first, a step at a time, under an id no session has
and the mark of rows set aside (``deleted_rows``): no list, search or read finds them. The last step gives them to the
session, which only rewrites their ``session_id``, sets the messages it had aside, and writes its row. So the session here is
the old one or the new one, never a mixture, and its own id is not taken meanwhile: when the process is killed the next call
starts over. What a killed one wrote goes like a deleted chat's messages once its claim (``COPY_CLAIM_PREFIX``) has run out.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Literal, Mapping, Optional

from persistence import Conflict, StoreContention
from persistence.sqlite._schema import _index_healed_rows_for_trigram
from persistence.sqlite._schema_ddl import (
    COPY_CLAIM_PREFIX, DELETED_ROWS_PREFIX, SET_ASIDE_PREFIX, fts_trigram_session_sql,
)

from .._holder import StoreHolder
from ..conversation._store.core import _delete_unreferenced_system_prompts
from ..conversation._store.deleted_rows import (
    FILES_SETTLED, STEP_S, drop_rows_set_aside, set_rows_aside, trigram_needs_session,
)
from ..conversation._store.stepped_create import CLAIM_S
from .moved_session import _MESSAGE_MOVE_SKIP, _put_moved_row, _stamp, _table_columns

__all__ = ["import_session"]

logger = logging.getLogger("hermes_state")

Outcome = Literal["present", "imported", "replaced"]


def _state(conn, session_id: str) -> tuple:
    """All that a replacement overwrites: the messages (by ``_stamp``), the session's row and its usage. Empty: no such session."""
    if not (stamp := _stamp(conn, session_id)):
        return ()
    row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    usage = conn.execute("SELECT * FROM session_model_usage WHERE session_id=? ORDER BY rowid", (session_id,)).fetchall()
    return stamp, tuple(row), tuple(map(tuple, usage))


class _Import:
    """One session on its way in: how many of its messages are written, and how the session here looked at the start."""

    def __init__(self, holder: StoreHolder, payload: Mapping[str, Any], profile_name: str, replace: bool) -> None:
        self.holder, self.payload, self.profile_name, self.replace = holder, payload, profile_name, replace
        self.session_id: str = payload["session"]["id"]
        self.messages: list[Mapping[str, Any]] = list(payload.get("messages") or [])
        self.aside = SET_ASIDE_PREFIX + uuid.uuid4().hex
        self.written = 0
        self.before: Optional[tuple] = None

    def step(self, conn) -> tuple[int, tuple, Optional[Outcome]]:
        """Write messages for ``STEP_S`` seconds, and the session after the last one -> what the commit makes true."""
        deadline = time.monotonic() + STEP_S
        here = _state(conn, self.session_id)
        if here and not self.replace:
            return self.written, here, "present"
        if self.before is not None and here != self.before:
            # Written to since: in one write that writer would have come after the import, and kept what it wrote.
            raise Conflict("session", self.session_id)
        at = self._insert(conn, deadline)
        if at == len(self.messages):
            return at, here, self._publish(conn, present=bool(here))
        conn.executemany("INSERT OR REPLACE INTO state_meta(key,value) VALUES(?,?)", [
            (DELETED_ROWS_PREFIX + self.aside, f"{len(self.messages)}{FILES_SETTLED}"),
            (COPY_CLAIM_PREFIX + self.aside, f"{time.time() + CLAIM_S} ")])
        return at, here, None

    def _insert(self, conn, deadline: float) -> int:
        at = self.written
        if at == len(self.messages):
            return at
        by_hand = trigram_needs_session(conn, "insert") and conn.execute(
            f"SELECT {fts_trigram_session_sql('s')} FROM (SELECT ? AS source, ? AS model_config) s",
            (self.payload["session"].get("source"), self.payload["session"].get("model_config"))).fetchone()[0]
        stored = [c for c in _table_columns(conn, "messages") if c not in _MESSAGE_MOVE_SKIP]
        while at < len(self.messages):
            message = {**self.messages[at], "session_id": self.aside}
            columns = [c for c in stored if c in message]
            row_id = conn.execute(f"INSERT INTO messages ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                                  [message[c] for c in columns]).lastrowid
            if by_hand:
                conn.execute("INSERT INTO messages_fts_trigram(rowid, content, tool_name) "
                             "SELECT id, content, tool_name FROM messages WHERE id=? AND role <> 'tool'", (row_id,))
            at += 1
            if time.monotonic() >= deadline:
                break
        return at

    def _publish(self, conn, *, present: bool) -> Outcome:
        """The write runs without SQLite's own check of references; ``_put_moved_row`` names no row that is not here."""
        if present:
            set_rows_aside(conn, self.session_id, copied=True)
        _put_moved_row(conn, self.payload, self.profile_name, present=present)
        if self.messages:
            if conn.execute("UPDATE messages SET session_id=? WHERE session_id=?",
                            (self.session_id, self.aside)).rowcount != len(self.messages):
                raise StoreContention(f"the messages of {self.session_id} were taken out while they were written")
            conn.execute("DELETE FROM state_meta WHERE key IN (?,?)", (DELETED_ROWS_PREFIX + self.aside, COPY_CLAIM_PREFIX + self.aside))
        if self.written:  # an index rebuilt between two steps has left the rows out: they had no session
            _index_healed_rows_for_trigram(self.holder, conn.cursor(), [self.session_id])
        if present:
            _delete_unreferenced_system_prompts(conn)
            return "replaced"
        return "imported"

    def give_up(self) -> None:
        """Leave the rows to the cleanup now, not when the claim runs out. Fails nothing: the claim does run out."""
        try:
            self.holder._execute_write(lambda conn: conn.execute("DELETE FROM state_meta WHERE key=?", (COPY_CLAIM_PREFIX + self.aside,)))
        except Exception as exc:  # health: allow BLE001 -- the error that stopped the import is the one to raise
            logger.debug("the claim on the rows of %s stays until it runs out: %s", self.session_id, exc)


def import_session(holder: StoreHolder, payload: Mapping[str, Any], *, profile_name: str, replace: bool) -> Outcome:
    """See ``SQLiteProfileRepairAdmin.import_moved_session``."""
    run, outcome = _Import(holder, payload, profile_name, replace), None
    try:
        while outcome is None:
            took: dict[str, float] = {}
            run.written, run.before, outcome = holder._execute_write(run.step, foreign_keys=False, timings=took)
            if outcome is None:
                time.sleep(took["exec_s"] + took["commit_s"])  # off the write lock for as long as it was held
    finally:
        if run.written and outcome in (None, "present"):
            run.give_up()
        if run.written or outcome == "replaced":
            drop_rows_set_aside(holder)
    return outcome
