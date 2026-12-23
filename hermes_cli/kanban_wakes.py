"""One row per wake a conversation is owed: ``owed_wakes`` (ontology D3; ``records.owed_wakes``).

Unique on card, cause event and recipient: a second path that sees the same event finds the row. Every state change
is a compare-and-set on ``gen``; False means another path moved it first. Store only; no caller yet (slice D3-11).
A failed read raises ``RecordsUnreadable``: the caller keeps its cursor and the wake.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

from hermes_cli.kanban_records_schema import query, read

OPEN_STATES = ("owed", "deferred", "claimed")
SETTLED_STATES = ("delivered", "handled", "dropped", "dead")


@dataclass(frozen=True)
class OwedWake:
    id: str
    task_id: str
    cause_event_id: int
    recipient: str
    trigger: str
    state: str
    reason: Optional[str]
    not_before: Optional[int]
    attempts: int
    holder: Optional[str]
    holder_boot_id: Optional[str]
    claim_expires: Optional[int]
    delegation_id: Optional[str]
    outcome: Optional[str]
    detail: Optional[str]
    gen: int
    created_at: int
    updated_at: int


def _json(detail: Any) -> Optional[str]:
    return None if detail is None else json.dumps(detail, ensure_ascii=False)


def owe(conn: sqlite3.Connection, *, task_id: str, cause_event_id: int, recipient: str, trigger: str,
        detail: Any = None) -> tuple[str, bool]:
    """``(id, created)``; ``created`` False: another path already owes it."""
    now = int(time.time())
    created = conn.execute(
        "INSERT INTO owed_wakes (id, task_id, cause_event_id, recipient, trigger, state, detail, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, 'owed', ?, ?, ?) "
        "ON CONFLICT (task_id, cause_event_id, recipient) DO NOTHING",
        ("ow_" + secrets.token_hex(6), task_id, cause_event_id, recipient, trigger, _json(detail), now, now),
    ).rowcount == 1
    row = conn.execute("SELECT id FROM owed_wakes WHERE task_id = ? AND cause_event_id = ? AND recipient = ?",
                       (task_id, cause_event_id, recipient)).fetchone()
    return row[0], created


def _cas(conn: sqlite3.Connection, wake_id: str, expected_gen: int, sets: str, args: tuple, where: str,
         where_args: tuple = ()) -> bool:
    return conn.execute(f"UPDATE owed_wakes SET {sets}, gen = gen + 1, updated_at = ? WHERE id = ? AND gen = ? "
                        f"AND {where}", (*args, int(time.time()), wake_id, expected_gen, *where_args)).rowcount == 1


def claim(conn: sqlite3.Connection, wake_id: str, *, holder: str, boot_id: str, expected_gen: int,
          lease_s: int) -> bool:
    """Take an owed wake, a deferred one that is due, or a claim whose lease ran out. Each claim is one attempt."""
    now = int(time.time())
    return _cas(conn, wake_id, expected_gen,
                "state = 'claimed', holder = ?, holder_boot_id = ?, claim_expires = ?, attempts = attempts + 1",
                (holder, boot_id, now + int(lease_s)),
                "(state = 'owed' OR (state = 'deferred' AND COALESCE(not_before, 0) <= ?) "
                "OR (state = 'claimed' AND claim_expires <= ?))", (now, now))


def defer(conn: sqlite3.Connection, wake_id: str, *, expected_gen: int, not_before: int, reason: str) -> bool:
    return _cas(conn, wake_id, expected_gen, "state = 'deferred', not_before = ?, reason = ?, holder = NULL, "
                "holder_boot_id = NULL, claim_expires = NULL", (int(not_before), reason),
                "state IN ('owed','deferred','claimed')")


def settle(conn: sqlite3.Connection, wake_id: str, *, expected_gen: int, state: str, outcome: str,
           detail: Any = None) -> bool:
    """A delivered wake may still become ``handled``, ``dropped`` or ``dead``; those three are final."""
    if state not in SETTLED_STATES:
        raise ValueError(f"a wake settles as one of {', '.join(SETTLED_STATES)} (got {state!r})")
    return _cas(conn, wake_id, expected_gen, "state = ?, outcome = ?, detail = COALESCE(?, detail), "
                "claim_expires = NULL", (state, outcome, _json(detail)),
                "state NOT IN ('handled','dropped','dead')")


def open_for(conn: sqlite3.Connection, *, recipient: Optional[str] = None,
             task_id: Optional[str] = None) -> list[OwedWake]:
    """Oldest first."""
    given = {k: v for k, v in (("recipient", recipient), ("task_id", task_id)) if v is not None}
    return read(conn, OwedWake, "owed_wakes", "WHERE state IN ('owed','deferred','claimed')"
                + "".join(f" AND {k} = ?" for k in given) + " ORDER BY created_at, rowid", tuple(given.values()))


def attempts(conn: sqlite3.Connection, *, task_id: str, trigger: str) -> int:
    return int(query(conn, "SELECT COALESCE(SUM(attempts), 0) FROM owed_wakes WHERE task_id = ? AND trigger = ?",
                     (task_id, trigger))[0][0])
