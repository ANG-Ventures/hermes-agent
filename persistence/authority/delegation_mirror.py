"""The delegation ledger as the delivery mirror of the fork's JSON delegation registry.

``tools.async_delegation_store`` holds the restart-durable record of a background unit: its attempts, its terminal
result and an outbox event with an ``event_id`` and an ``attempt_generation``. The ``async_delegations`` table mirrors it
and stays the atomic delivery gate. These verbs keep the two together; every other ledger operation is
:class:`persistence.authority.coordination.CoordinationRepository`'s. The caller resolves the registry's evidence (its
file lock is always taken before a store write) and passes it in: no verb reads the registry.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from ..core.identity import DelegationId, JsonValue

__all__ = [
    "DELIVERY_PARKED",
    "CanonicalCompletion",
    "DelegationMirrorRepository",
    "DelegationReceipt",
    "UndeliverableTerminal",
    "same_completion_event",
]

#: Terminal delivery state of a completion whose delivery budget was spent without any consumer owning it. Unlike
#: ``delivered`` and ``dropped`` it is no proof of acceptance, so it never settles the registry's outbox.
DELIVERY_PARKED = "parked"
_SETTLED_DISPOSITIONS = frozenset({"delivered", "dropped", DELIVERY_PARKED})


@dataclass(frozen=True, slots=True)
class CanonicalCompletion:
    """The registry's terminal evidence for one delegation, redacted by the caller.

    ``result`` is the exact JSON archive of the execution result, or None. ``result_supplied`` tells "the registry has a
    result JSON cannot hold" (True: the mirror stores none) from "the registry has no result to give" (False: the mirror
    keeps the one it has for this event). ``compacted``: the event body was stripped after delivery, so it must never
    replace a full one. ``disposition`` is the outbox state; a settled one settles a pending row.
    """

    event: Mapping[str, JsonValue]
    result: Optional[JsonValue]
    result_supplied: bool
    compacted: bool = False
    disposition: Optional[str] = None


@dataclass(frozen=True, slots=True)
class UndeliverableTerminal:
    """A finished delegation the registry holds no outbox event for (a cancelled unit): state facts only."""

    delegation_id: DelegationId
    status: str
    completed_at: float
    result: Optional[JsonValue]


@dataclass(frozen=True, slots=True)
class DelegationReceipt:
    """One row's delivery state and stored event (None when it has none)."""

    delivery_state: str
    event: Optional[JsonValue]


def same_completion_event(persisted: Optional[Mapping[str, Any]], event: Mapping[str, Any]) -> bool:
    """Receipts belong to an event, not to every result of a delegation."""
    previous = persisted or {}
    if previous.get("event_id") or event.get("event_id"):
        return (
            bool(previous.get("event_id"))
            and (
                (type(previous.get("attempt_generation")) is int
                 and type(event.get("attempt_generation")) is int)
                or ("attempt_generation" not in previous
                    and "attempt_generation" not in event)
            )
            and all(previous.get(key) == event.get(key) for key in (
                "event_id", "attempt_generation", "delegation_id", "type",
            ))
        )
    # Pre-outbox dispatches had no identity until terminal persistence. Keep
    # their historical receipt behavior, but distinguish recorded legacy
    # owner-loss notices from later results. Ignore replay-only annotations.
    return persisted is None or all(previous.get(key) == event.get(key) for key in (
        "delegation_id", "type", "status", "completed_at",
    ))


@runtime_checkable
class DelegationMirrorRepository(Protocol):
    """The mirror verbs, each one transaction of the ledger."""

    def list_delegation_ids(self) -> frozenset[DelegationId]:
        """One read: the id of every ledger row."""
        ...

    def get_delegation_receipt(self, *, delegation_id: DelegationId) -> Optional[DelegationReceipt]:
        """One read: the row's delivery state and event, or None without a row."""
        ...

    def sync_completion(self, completion: CanonicalCompletion) -> None:
        """Store the state, event and result of ``completion`` on its row, if there is one. Another event than the
        stored one is a new result: its delivery starts over as ``pending``. A settled disposition settles a pending
        row."""
        ...

    def sync_terminals(self, *, completions: Sequence[CanonicalCompletion],
                       undeliverable: Sequence[UndeliverableTerminal]) -> None:
        """One write: every completion as in :meth:`sync_completion`, then each undeliverable outcome on a row with no
        event and no claim. Nothing will ever be delivered for those, so a pending one becomes ``dropped``: a
        ``pending`` row is a report promise that holds a dispatch slot."""
        ...

    def claim_completion(self, *, delegation_id: DelegationId, claim_id: str, event: Optional[Mapping[str, JsonValue]],
                         canonical: Optional[CanonicalCompletion]) -> bool:
        """``CoordinationRepository.claim_delivery`` for one event: ``canonical`` is synced first, and a row holding
        another event refuses. A row without an event is bound to the claimed one. A missing row is True."""
        ...

    def note_delivery_attempt(self, *, delegation_id: DelegationId) -> None:
        """Spend one attempt of a pending row without a claim."""
        ...

    def reset_event_delivery(self, *, delegation_id: DelegationId, event_id: str) -> bool:
        """A delivered or claimed row goes back to unclaimed ``pending`` while it still holds ``event_id``."""
        ...

    def park_exhausted_completions(self, *, exclude_ids: Collection[DelegationId] = ()) -> int:
        """Park every pending completion whose delivery budget is spent and that no live claim holds."""
        ...
