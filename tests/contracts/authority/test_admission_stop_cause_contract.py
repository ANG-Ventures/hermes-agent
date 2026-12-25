"""Contract cases for the recorded cause of a claim's Stop: it outlives the owner that sent the Stop, ends with the
claim, and names the interrupted result of a turn resolved after its owner exited."""

from __future__ import annotations

import pytest

from persistence import AuthorityRefusal, FenceStale
from persistence.conversation.sessions import NewSession

SESSION = "sess-cause"


def _claimed(store, *requests):
    store.sessions.create(NewSession(session_id=SESSION, source="contract"))
    epoch = store.runtime.begin_epoch(instance_id="instance-cause")
    rows = [store.admissions.admit(epoch=epoch, principal_id="p", session_id=SESSION, request_id=request,
                                   payload={"text": request})[0] for request in requests or ("r1",)]
    return epoch, store.admissions.claim(epoch=epoch, session_id=SESSION, head=rows[0].admission_id,
                                         batch=tuple(row.admission_id for row in rows[1:]))


def _record(store, owner_epoch, row, **changed):
    store.admissions.record_stop_cause(**{"epoch": owner_epoch, "admission_id": row.admission_id,
                                          "generation": row.generation, "cause": "client_gone", **changed})


def _cause(store, row):
    return store.admissions.stop_cause(admission_id=row.admission_id)


def test_only_the_current_claim_records_a_cause(backend, scope_a):
    store = backend.open(scope_a)
    epoch, row = _claimed(store)
    for changed in ({"epoch": epoch + 1}, {"generation": row.generation + 1}):
        with pytest.raises(FenceStale):
            _record(store, epoch, row, **changed)
    with pytest.raises(AuthorityRefusal) as refused:
        _record(store, epoch, row, cause="")
    assert refused.value.reason == "invalid_params" and _cause(store, row) is None
    _record(store, epoch, row)
    assert _cause(store, row) == "client_gone"


@pytest.mark.parametrize("end", ["settle", "return"])
def test_the_cause_ends_with_its_claim(backend, scope_a, end):
    store = backend.open(scope_a)
    epoch, row = _claimed(store)
    _record(store, epoch, row)
    # CONTRACT: clearing the claim's wait leaves its Stop cause alone.
    store.admissions.record_wait(epoch=epoch, admission_id=row.admission_id, generation=row.generation,
                                 first_observed_at=1.0, deadline_at=2.0)
    assert store.admissions.clear_wait(epoch=epoch, admission_id=row.admission_id, generation=row.generation)
    assert _cause(store, row) == "client_gone"
    if end == "settle":
        store.admissions.settle(epoch=epoch, admission_id=row.admission_id, generation=row.generation, outcome="completed")
    else:
        # CONTRACT: a returned claim's generation is reused, and the new claim was never stopped.
        store.admissions.return_claim(epoch=epoch, admission_id=row.admission_id, generation=row.generation,
                                      queued_owner_epoch=row.queued_owner_epoch)
        assert store.admissions.claim(epoch=epoch, session_id=SESSION).generation == row.generation
    assert _cause(store, row) is None


@pytest.mark.parametrize("recorded", [True, False])
def test_an_unknown_turn_is_resolved_with_the_cause_of_its_stop(backend, scope_a, recorded):
    store = backend.open(scope_a)
    epoch, row = _claimed(store, "r1", "r2")
    if recorded:
        _record(store, epoch, row)
    fresh = store.runtime.begin_epoch(instance_id="instance-cause-2")
    store.admissions.recover(epoch=fresh)
    # CONTRACT: every member of a grouped execution carries the cause.
    members = (row, *row.batch)
    assert len(members) == 2 and {_cause(store, member) for member in members} == {"client_gone" if recorded else None}
    store.admissions.resolve_unknown(epoch=fresh, admission_id=row.admission_id, generation=row.generation)
    for member in members:
        assert store.admissions.get(admission_id=member.admission_id).outcome == "interrupted"
        saved = store.admissions.settled_result(admission_id=member.admission_id)
        if recorded:
            assert (saved.result["result"]["interrupted"], saved.result["result"]["interrupt_message"]) == (True, "client_gone")
        else:
            assert saved is None
        assert _cause(store, member) is None


@pytest.mark.parametrize("stored", [
    b"secret{", b"\xff\xfesecret", b"null", b'["secret"]', b'{"cause": "secret"}', b'{"generation": 1}',
    b'{"cause": ["secret"], "generation": 1}', b'{"cause": "", "generation": 1}',
], ids=["not json", "not utf-8", "null", "list", "no generation", "no cause", "cause not text", "empty cause"])
def test_an_unreadable_cause_never_blocks_the_resolution(backend, scope_a, caplog, stored):
    store = backend.open(scope_a)
    epoch, row = _claimed(store)
    assert row.generation == 1
    _record(store, epoch, row)
    store.admissions.seed_stop_cause(row.admission_id, stored)
    fresh = store.runtime.begin_epoch(instance_id="instance-cause-2")
    store.admissions.recover(epoch=fresh)
    caplog.clear()
    # CONTRACT: a value no owner wrote is no cause: the turn is discarded as one whose Stop recorded none.
    store.admissions.resolve_unknown(epoch=fresh, admission_id=row.admission_id, generation=row.generation)
    warned = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warned) == 1 and row.admission_id in warned[0] and "secret" not in caplog.text
    assert store.admissions.get(admission_id=row.admission_id).outcome == "interrupted"
    assert store.admissions.settled_result(admission_id=row.admission_id) is None and _cause(store, row) is None
    assert store.admissions.claim(epoch=fresh, session_id=SESSION) is None
