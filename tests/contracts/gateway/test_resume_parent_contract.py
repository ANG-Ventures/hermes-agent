"""A restart resume links only to a lost turn in the same conversation."""

import pytest

from persistence.core.errors import AuthorityRefusal
from tests.contracts.gateway.test_turn_facts_contract import _admit, _session, _settle


@pytest.mark.parametrize("case", ["missing", "other", "user_stop", "user_reset", "completed", "reply", "cut", "restart"])
def test_resume_parent(backend, scope_a, case):
    store = backend.open(scope_a)
    epoch = _session(store)
    _admit(store, epoch, "original")
    parent = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    if case in ("user_stop", "user_reset", "restart"):
        assert store.turn_facts.stop(turn_id=parent.turn_id, cause=case)
    if case == "reply":
        assert store.turn_facts.finish(turn_id=parent.turn_id, user_row=1, reply_row=2)
    if case == "completed":
        _settle(store, epoch, parent)
    epoch = store.runtime.begin_epoch(instance_id="next")
    store.admissions.recover(epoch=epoch)
    if case != "completed":
        store.admissions.resolve_unknown(epoch=epoch, admission_id=parent.admission_id, generation=parent.generation)
    target = "other" if case == "other" else "s"
    if target == "other":
        epoch = _session(store, target)
    queued, _ = store.admissions.admit(epoch=epoch, principal_id="p", session_id=target,
                                       request_id="resume", payload={"text": "continue"})
    args = dict(epoch=epoch, session_id=target, turn_cause="resume",
                resume_of="missing" if case == "missing" else parent.turn_id)
    if case in ("cut", "restart"):
        child = store.admissions.claim(**args)
        facts = store.turn_facts.get(child.turn_id)
        assert (facts.resume_of, facts.attempt) == (parent.turn_id, 2)
    else:
        with pytest.raises(AuthorityRefusal, match="invalid_params"):
            store.admissions.claim(**args)
        assert store.admissions.get(admission_id=queued.admission_id).status == "queued"
