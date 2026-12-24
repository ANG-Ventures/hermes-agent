"""``DelegationMirrorRepository`` on SQLite: the fork registry's delivery mirror in ``async_delegations``."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Optional

from persistence import DelegationId, JsonValue
from persistence.authority import coordination as coordination_spec
from persistence.authority.delegation_mirror import (
    _SETTLED_DISPOSITIONS, DELIVERY_PARKED, CanonicalCompletion, DelegationReceipt, UndeliverableTerminal,
    same_completion_event,
)

from .._backend import SQLiteStore, register_repository, translated
from ..gateway._delivery_ledger import LEDGER_PATIENCE_S
from .coordination import _claim_pending_delivery

__all__ = ["SQLiteDelegationMirror"]

_delegation_logger = logging.getLogger("agent.subagents.background")


def _sync(conn, completion: CanonicalCompletion, now: float) -> None:
    event = completion.event
    delegation_id = event["delegation_id"]
    row = conn.execute("SELECT event_json, result_json FROM async_delegations WHERE delegation_id=?",
                       (delegation_id,)).fetchone()
    if row is None:
        return
    same_event = same_completion_event(json.loads(row[0] or "null"), event)
    if completion.result is not None:
        result_json = json.dumps(completion.result)
    else:
        result_json = row[1] if same_event and not completion.result_supplied else None
    status, completed_at = event.get("status", "completed"), event.get("completed_at", now)
    if completion.compacted and not (same_event and row[0]):
        # No full body to keep: record the terminal state, but never reset the row to pending or store the stub as
        # its replay source, or a later replay lacks summary and results.
        conn.execute("UPDATE async_delegations SET state=?, completed_at=?, updated_at=?, result_json=? "
                     "WHERE delegation_id=?", (status, completed_at, now, result_json, delegation_id))
    else:
        if completion.compacted:
            event = json.loads(row[0])  # the mirror's event is the replay source: keep its full body
            status, completed_at = event.get("status", "completed"), event.get("completed_at", now)
        if not same_event:
            conn.execute("""UPDATE async_delegations SET delivery_state='pending', delivery_attempts=0,
                   delivered_at=NULL, delivery_claim=NULL, delivery_claimed_at=NULL
                   WHERE delegation_id=?""", (delegation_id,))
        conn.execute("""UPDATE async_delegations SET state=?, completed_at=?, updated_at=?,
               event_json=?, result_json=? WHERE delegation_id=?""",
            (status, completed_at, now, json.dumps(event), result_json, delegation_id))
    if completion.disposition in _SETTLED_DISPOSITIONS:
        conn.execute("""UPDATE async_delegations SET delivery_state=?, delivery_claim=NULL, delivery_claimed_at=NULL
               WHERE delegation_id=? AND delivery_state='pending'""", (completion.disposition, delegation_id))


class SQLiteDelegationMirror:
    """The mirror verbs of the bound profile's ``state.db``, on the ledgers' lock wait."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    def _write(self, fn):
        with translated():
            return self._store.holder()._execute_write(fn, patience_s=LEDGER_PATIENCE_S)

    def _read(self, read):
        with translated(), self._store.holder()._read_ctx_with_timeout(LEDGER_PATIENCE_S) as conn:
            return read(conn)

    def list_delegation_ids(self) -> frozenset[DelegationId]:
        rows = self._read(lambda conn: conn.execute("SELECT delegation_id FROM async_delegations").fetchall())
        return frozenset(DelegationId(row[0]) for row in rows)

    def get_delegation_receipt(self, *, delegation_id: DelegationId) -> Optional[DelegationReceipt]:
        row = self._read(lambda conn: conn.execute(
            "SELECT delivery_state, event_json FROM async_delegations WHERE delegation_id=?",
            (delegation_id,)).fetchone())
        return None if row is None else DelegationReceipt(delivery_state=row[0], event=json.loads(row[1] or "null"))

    def sync_completion(self, completion: CanonicalCompletion) -> None:
        self._write(lambda conn: _sync(conn, completion, time.time()))

    def sync_terminals(self, *, completions: Sequence[CanonicalCompletion],
                       undeliverable: Sequence[UndeliverableTerminal]) -> None:
        def _do(conn):
            now = time.time()
            for completion in completions:
                _sync(conn, completion, now)
            for item in undeliverable:
                conn.execute("""UPDATE async_delegations SET state=?, completed_at=?, updated_at=?,
                       result_json=COALESCE(result_json, ?),
                       delivery_state=CASE delivery_state WHEN 'pending' THEN 'dropped' ELSE delivery_state END
                       WHERE delegation_id=? AND event_json IS NULL AND delivery_claim IS NULL""",
                    (item.status, item.completed_at, now,
                     json.dumps(item.result) if item.result is not None else None, item.delegation_id))
        self._write(_do)

    def claim_completion(self, *, delegation_id: DelegationId, claim_id: str, event: Optional[Mapping[str, JsonValue]],
                         canonical: Optional[CanonicalCompletion]) -> bool:
        def _do(conn):
            now = time.time()
            if canonical is not None:
                _sync(conn, canonical, now)
            row = conn.execute("SELECT event_json, delivery_attempts FROM async_delegations WHERE delegation_id=?",
                               (delegation_id,)).fetchone()
            if row is None:
                return True  # legacy event created before durable dispatch
            if event is not None and row[0] is not None and not same_completion_event(json.loads(row[0]), event):
                return False
            if not _claim_pending_delivery(conn, delegation_id, claim_id, row[1], now):
                return False
            if event is not None and row[0] is None:
                # The registry's event can be claimed before the terminal mirror write. Bind the claim now so the
                # later synchronization recognizes its receipt.
                conn.execute("UPDATE async_delegations SET event_json=? WHERE delegation_id=?",
                             (json.dumps(event), delegation_id))
            return True
        return self._write(_do)

    def note_delivery_attempt(self, *, delegation_id: DelegationId) -> None:
        self._write(lambda conn: conn.execute(
            "UPDATE async_delegations SET delivery_attempts=delivery_attempts+1, updated_at=? "
            "WHERE delegation_id=? AND delivery_state='pending'", (time.time(), delegation_id)))

    def reset_event_delivery(self, *, delegation_id: DelegationId, event_id: str) -> bool:
        return self._write(lambda conn: conn.execute(
            """UPDATE async_delegations SET delivery_state='pending', delivered_at=NULL,
                  delivery_claim=NULL, delivery_claimed_at=NULL, updated_at=?
               WHERE delegation_id=? AND delivery_state IN ('delivered', 'pending')
                 AND json_extract(event_json, '$.event_id') = ?""",
            (time.time(), delegation_id, event_id)).rowcount == 1)

    def park_exhausted_completions(self, *, exclude_ids: Collection[DelegationId] = ()) -> int:
        excluded = list(exclude_ids)

        def _do(conn):
            now = time.time()
            cap = coordination_spec.DELEGATION_MAX_DELIVERY_ATTEMPTS
            rows = conn.execute(f"""SELECT delegation_id FROM async_delegations
                   WHERE state!='running' AND delivery_state='pending' AND event_json IS NOT NULL
                     AND delivery_attempts>=? AND (delivery_claim IS NULL OR delivery_claimed_at < ?)
                     AND delegation_id NOT IN ({','.join('?' * len(excluded))})""",
                (cap, now - coordination_spec.DELEGATION_CLAIM_STALE_SECONDS, *excluded)).fetchall()
            for (delegation_id,) in rows:
                conn.execute("UPDATE async_delegations SET delivery_state=?, delivery_claim=NULL, "
                             "delivery_claimed_at=NULL, updated_at=? WHERE delegation_id=?",
                             (DELIVERY_PARKED, now, delegation_id))
                _delegation_logger.warning("Async delegation %s spent its %d delivery attempts without an owner; "
                                           "parking it (result remains queryable).", delegation_id, cap)
            return len(rows)
        return self._write(_do)


register_repository("delegation_mirror", SQLiteDelegationMirror)
