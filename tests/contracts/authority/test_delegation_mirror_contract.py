"""Contract of the delegation mirror (fork): the ledger follows the JSON registry's events, on every backend."""

import pytest

from persistence import DelegationId
from persistence.authority.coordination import DELEGATION_MAX_DELIVERY_ATTEMPTS, OwnerStamp
from persistence.authority.delegation_mirror import CanonicalCompletion, UndeliverableTerminal

DID = DelegationId("deleg_mirror")


@pytest.fixture()
def store(backend, scope_a):
    handle = backend.open(scope_a)
    handle.coordination.record_delegation_dispatch(
        delegation_id=DID, origin_session="s", origin_ui_session_id="", parent_session_id=None, dispatched_at=1.0,
        owner=OwnerStamp(pid=1, started_at=1), task={"goal": "g"}, origin_session_id="")
    return handle


def _event(event_id="e1", generation=1, **extra):
    return {"type": "async_delegation", "delegation_id": str(DID), "event_id": event_id, "status": "completed",
            "attempt_generation": generation, "completed_at": 5.0, **extra}


def _completion(event, result=None, **kwargs):
    return CanonicalCompletion(event=event, result=result, result_supplied=result is not None, **kwargs)


def _state(store):
    return store.delegation_mirror.get_delegation_receipt(delegation_id=DID).delivery_state


def test_a_new_event_restarts_delivery_and_an_old_one_cannot_be_claimed(store):
    mirror = store.delegation_mirror
    mirror.sync_completion(_completion(_event(), {"summary": "one"}))
    assert mirror.claim_completion(delegation_id=DID, claim_id="c", event=_event(), canonical=None)
    assert store.coordination.complete_delivery(delegation_id=DID, claim_id="c")
    mirror.sync_completion(_completion(_event()))
    assert _state(store) == "delivered"  # the same event keeps its receipt, and its result
    assert store.coordination.get_delegation(delegation_id=DID).result == {"summary": "one"}
    mirror.sync_completion(_completion(_event("e2", 2)))
    assert _state(store) == "pending"
    assert not mirror.claim_completion(delegation_id=DID, claim_id="c", event=_event(), canonical=None)


def test_a_compacted_event_never_replaces_the_full_body(store):
    mirror = store.delegation_mirror
    mirror.sync_completion(_completion(_event(summary="full")))
    mirror.sync_completion(_completion(_event(), compacted=True, disposition="delivered"))
    receipt = mirror.get_delegation_receipt(delegation_id=DID)
    assert (receipt.event["summary"], receipt.delivery_state) == ("full", "delivered")


def test_an_undeliverable_outcome_releases_its_report_promise_only_without_an_event(store):
    mirror = store.delegation_mirror
    item = UndeliverableTerminal(delegation_id=DID, status="cancelled", completed_at=4.0, result={"error": "x"})
    mirror.sync_terminals(completions=(), undeliverable=(item,))
    assert (_state(store), store.coordination.get_delegation(delegation_id=DID).state) == ("dropped", "cancelled")
    mirror.sync_completion(_completion(_event()))
    mirror.reset_event_delivery(delegation_id=DID, event_id="e1")
    mirror.sync_terminals(completions=(), undeliverable=(item,))
    assert store.coordination.get_delegation(delegation_id=DID).state == "completed"


def test_reset_is_bound_to_the_event(store):
    mirror = store.delegation_mirror
    mirror.sync_completion(_completion(_event(), disposition="delivered"))
    assert not mirror.reset_event_delivery(delegation_id=DID, event_id="other")
    assert _state(store) == "delivered"
    assert mirror.reset_event_delivery(delegation_id=DID, event_id="e1")
    assert _state(store) == "pending"


def test_a_spent_unowned_completion_is_parked_unless_excluded(store):
    mirror = store.delegation_mirror
    mirror.sync_completion(_completion(_event()))
    for _ in range(DELEGATION_MAX_DELIVERY_ATTEMPTS):
        mirror.note_delivery_attempt(delegation_id=DID)
    assert mirror.park_exhausted_completions(exclude_ids={DID}) == 0
    assert mirror.park_exhausted_completions() == 1
    assert _state(store) == "parked"
    assert not mirror.claim_completion(delegation_id=DID, claim_id="c", event=_event(), canonical=None)
