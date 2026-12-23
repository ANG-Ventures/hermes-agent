"""The reference delegation mirror: the ``delegation_mirror`` verbs over the scope store's ``async_delegations`` rows."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Optional

from persistence import DelegationId, JsonValue
from persistence.authority.coordination import DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_MAX_DELIVERY_ATTEMPTS
from persistence.authority.delegation_mirror import (
    _SETTLED_DISPOSITIONS, DELIVERY_PARKED, CanonicalCompletion, DelegationReceipt, UndeliverableTerminal,
    same_completion_event,
)

from ..backend import register_repository
from ..workers.delegations import _claim_pending_delivery


def _stored(value: Any) -> Any:
    return json.loads(json.dumps(value))


class InMemoryDelegationMirror:
    def __init__(self, store: Any) -> None:
        self._backend = store

    def _ledger(self) -> dict[str, dict[str, Any]]:
        return self._backend.scope_store(self._backend.scope).setdefault("async_delegations", {})

    def _sync(self, completion: CanonicalCompletion, now: float) -> None:
        event = _stored(completion.event)
        row = self._ledger().get(str(event["delegation_id"]))
        if row is None:
            return
        same = same_completion_event(row["event"], event)
        if completion.result is not None:
            result = _stored(completion.result)
        else:
            result = row["result"] if same and not completion.result_supplied else None
        keep_body = completion.compacted and same and row["event"] is not None
        if keep_body:
            event = row["event"]
        row.update(state=event.get("status", "completed"), completed_at=event.get("completed_at", now),
                   updated_at=now, result=result)
        if not completion.compacted or keep_body:
            if not same:
                row.update(delivery_state="pending", delivery_attempts=0, delivered_at=None, delivery_claim=None,
                           delivery_claimed_at=None)
            row["event"] = event
        if completion.disposition in _SETTLED_DISPOSITIONS and row["delivery_state"] == "pending":
            row.update(delivery_state=completion.disposition, delivery_claim=None, delivery_claimed_at=None)

    def list_delegation_ids(self) -> frozenset[DelegationId]:
        return frozenset(DelegationId(key) for key in self._ledger())

    def get_delegation_receipt(self, *, delegation_id: DelegationId) -> Optional[DelegationReceipt]:
        row = self._ledger().get(str(delegation_id))
        return None if row is None else DelegationReceipt(delivery_state=str(row["delivery_state"]),
                                                          event=copy.deepcopy(row["event"]))

    def sync_completion(self, completion: CanonicalCompletion) -> None:
        self._sync(completion, time.time())

    def sync_terminals(self, *, completions: Sequence[CanonicalCompletion],
                       undeliverable: Sequence[UndeliverableTerminal]) -> None:
        now = time.time()
        for completion in completions:
            self._sync(completion, now)
        for item in undeliverable:
            row = self._ledger().get(str(item.delegation_id))
            if row is None or row["event"] is not None or row["delivery_claim"] is not None:
                continue
            row.update(state=item.status, completed_at=item.completed_at, updated_at=now)
            if row["result"] is None:
                row["result"] = _stored(item.result)
            if row["delivery_state"] == "pending":
                row["delivery_state"] = "dropped"

    def claim_completion(self, *, delegation_id: DelegationId, claim_id: str, event: Optional[Mapping[str, JsonValue]],
                         canonical: Optional[CanonicalCompletion]) -> bool:
        now = time.time()
        if canonical is not None:
            self._sync(canonical, now)
        row = self._ledger().get(str(delegation_id))
        if row is None:
            return True
        if event is not None and row["event"] is not None and not same_completion_event(row["event"], event):
            return False
        if not _claim_pending_delivery(row, claim_id, now):
            return False
        if event is not None and row["event"] is None:
            row["event"] = _stored(event)
        return True

    def note_delivery_attempt(self, *, delegation_id: DelegationId) -> None:
        row = self._ledger().get(str(delegation_id))
        if row is not None and row["delivery_state"] == "pending":
            row.update(delivery_attempts=row["delivery_attempts"] + 1, updated_at=time.time())

    def reset_event_delivery(self, *, delegation_id: DelegationId, event_id: str) -> bool:
        row = self._ledger().get(str(delegation_id))
        if (row is None or row["delivery_state"] not in ("delivered", "pending")
                or (row["event"] or {}).get("event_id") != event_id):
            return False
        row.update(delivery_state="pending", delivered_at=None, delivery_claim=None, delivery_claimed_at=None,
                   updated_at=time.time())
        return True

    def park_exhausted_completions(self, *, exclude_ids: Collection[DelegationId] = ()) -> int:
        now, parked = time.time(), 0
        for key, row in self._ledger().items():
            claimed_at = row["delivery_claimed_at"]
            free = row["delivery_claim"] is None or (
                claimed_at is not None and claimed_at < now - DELEGATION_CLAIM_STALE_SECONDS)
            if (row["state"] == "running" or row["delivery_state"] != "pending" or row["event"] is None
                    or row["delivery_attempts"] < DELEGATION_MAX_DELIVERY_ATTEMPTS or not free or key in exclude_ids):
                continue
            row.update(delivery_state=DELIVERY_PARKED, delivery_claim=None, delivery_claimed_at=None, updated_at=now)
            parked += 1
        return parked


register_repository("delegation_mirror", InMemoryDelegationMirror)
