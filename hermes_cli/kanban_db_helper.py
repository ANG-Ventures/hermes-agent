"""The grant and the one answer of a card-event helper, as rows of its card (``hermes_cli.kanban_helper_record`` is the one
caller, and says what they mean). On the computer that holds the board."""
from __future__ import annotations

import hmac
import json
import sqlite3
import time
from typing import Optional

from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc


def _grant_refusal(conn: sqlite3.Connection, task_id: str, event_id: int, grant_kind: str, kind: str,
                   digest: str) -> Optional[str]:
    """Why ``digest`` opens nothing for the wake on ``event_id`` now, or None. Only the newest grant of an event counts."""
    newest: dict[str, dict] = {}
    for row in conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, ?) ORDER BY id",
                            (task_id, grant_kind, kind)):
        payload = json.loads(row["payload"] or "{}")
        if payload.get("claim_event_id") == event_id:
            newest[row["kind"]] = payload
    grant = newest.get(grant_kind)
    if grant is None or not hmac.compare_digest(str(grant["sha256"]), digest):
        return "no grant for this card and event"
    if kind in newest:
        return "its grant is spent: the event has its one answer"
    return "its grant's time is over" if time.time() > grant["expires_at"] else None


def mint_helper_grant(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, seconds: float, *,
                      board: Optional[str] = None) -> None:
    """Record the grant of the helper for the wake on ``event_id``. An event the card does not have, or one that has
    its answer (``kind``), gets none."""
    with _kbc.connect_closing(board=board) as conn, _kb.write_txn(conn):
        if conn.execute("SELECT 1 FROM task_events WHERE id = ? AND task_id = ?", (event_id, task_id)).fetchone() is None:
            raise ValueError(f"event {event_id} is not one of {task_id}")
        for row in conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (task_id, kind)):
            if json.loads(row["payload"] or "{}").get("claim_event_id") == event_id:
                raise ValueError(f"event {event_id} has its helper's answer already")
        _kb._append_event(conn, task_id, grant_kind, {"claim_event_id": event_id, "sha256": digest,
                                                      "expires_at": time.time() + seconds})


def helper_grant_refusal(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, *,
                         board: Optional[str] = None) -> Optional[str]:
    """:func:`_grant_refusal` on a read of its own."""
    with _kbc.connect_closing(board=board, readonly=True) as conn:
        return _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest)


def write_helper_answer(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, record: dict, *,
                        board: Optional[str] = None) -> bool:
    """Append the one ``kind`` event that answers the wake on ``event_id``, which spends the grant ``digest`` names.
    False, and nothing written, when that grant opens nothing: the event has its answer, or it is another's."""
    with _kbc.connect_closing(board=board) as conn, _kb.write_txn(conn):
        if _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest):
            return False
        _kb._append_event(conn, task_id, kind, record)
    return True
