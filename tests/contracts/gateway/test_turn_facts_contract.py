"""Admission-owned transactions and the profile's turn facts."""

import re

import pytest

from persistence import SessionId
from persistence.conversation.sessions import NewSession
from persistence.core.errors import PersistenceError


def _write(store, fn):
    if store.capabilities.physical_admin:
        from persistence.sqlite.gateway import turn_facts as ops
        return store.holder()._execute_write(lambda conn: fn(ops, conn))
    from tests.contracts._reference._authority import authority_state
    from tests.contracts._reference.gateway import turn_facts as ops
    with authority_state(store, store.scope).transaction() as staged:
        return fn(ops, staged)


def _begin(store, generation=1, resume_of=None):
    return _write(store, lambda ops, tx: ops.begin(
        tx, session_id="s", head_admission_id="a", owner_epoch=2, generation=generation,
        cause="person", resume_of=resume_of))


def test_return_claim_and_rollback(backend, scope_a):
    store = backend.open(scope_a)
    facts = store.turn_facts
    turn = _begin(store)
    assert re.fullmatch(r"trn_[0-9a-f]{16}", turn)
    assert facts.get(turn).head_admission_id == "a"

    def abort(ops, tx):
        assert ops.discard(tx, turn_id=turn)
        raise ValueError("rollback")

    with pytest.raises(ValueError, match="rollback"):
        _write(store, abort)
    assert facts.get(turn) is not None
    assert _write(store, lambda ops, tx: ops.discard(tx, turn_id=turn))
    assert facts.get(turn) is None
    assert facts.cut(before_epoch=3) == []
    assert _begin(store) != turn


def test_stop_finish_and_cut(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    facts = store.turn_facts
    turn = _begin(store)
    assert facts.stop(turn_id=turn, cause="client_gone")
    assert not facts.stop(turn_id=turn, cause="restart", restart_id="later")
    row = facts.get(turn)
    assert (row.stop_cause, row.restart_id) == ("client_gone", None)
    assert facts.cut(before_epoch=2) == []
    assert facts.cut(before_epoch=3) == [row]
    assert backend.open(scope_b).turn_facts.get(turn) is None
    assert facts.finish(turn_id=turn, user_row=4, reply_row=5)
    assert not facts.finish(turn_id=turn, user_row=None, reply_row=None)
    row = backend.open(scope_a).turn_facts.get(turn)
    assert (row.user_row, row.reply_row) == (4, 5) and row.ended_at is not None
    assert facts.cut(before_epoch=3) == []
    resumed = _begin(store, 2, turn)
    assert facts.get(resumed).attempt == 2
    assert facts.stop(turn_id=resumed, cause="restart", restart_id="boot")
    assert facts.get(resumed).restart_id == "boot"


def test_queue_order_and_scope(backend, scope_a):
    store = backend.open(scope_a)
    facts = store.turn_facts
    epoch = store.runtime.begin_epoch(instance_id="test")
    sid = SessionId("s")
    store.sessions.create(NewSession(session_id=sid, source="telegram"))
    ids = []
    for request in ("a", "b"):
        row, _ = store.admissions.admit(epoch=epoch, principal_id="p", session_id=sid,
                                        request_id=request, payload={"input": request})
        ids.append(row.admission_id)
        _write(store, lambda ops, tx: ops.note_admission(
            tx, admission_id=row.admission_id, author_kind="wake", coalesce_key="digest"))
    first, last = ids
    assert facts.queued_with_key(session_id="other", coalesce_key="digest") is None
    assert not facts.move(admission_id=last, before="missing")
    assert facts.move(admission_id=last, before=first)
    assert facts.queued_with_key(session_id=sid, coalesce_key="digest") == last
    assert facts.move(admission_id=last, before=None)
    assert facts.queued_with_key(session_id=sid, coalesce_key="digest") == first
    store.admissions.claim(epoch=epoch, session_id=sid)
    assert not facts.move(admission_id=first, before=None)
    assert facts.queued_with_key(session_id=sid, coalesce_key="digest") == last


def test_unreadable_is_not_absence(backend, scope_a):
    facts = backend.open(scope_a).turn_facts
    assert facts.get("missing") is None
    backend.close_store_under(scope_a)
    with pytest.raises(PersistenceError):
        facts.get("missing")
    with pytest.raises(PersistenceError):
        facts.cut(before_epoch=3)
    with pytest.raises(PersistenceError):
        facts.queued_with_key(session_id="s", coalesce_key="k")

def test_tombstone_sweep_preserves_open_turns(tmp_path):
    import json

    from persistence import ProfileScope
    from persistence.sqlite import SQLiteBackend
    from persistence.sqlite.conversation._store.terminal import ADMISSION_PREFIX
    from persistence.sqlite.gateway.turn_facts import note_admission
    from persistence.sqlite.housekeeping._retirement import prune_retired_tombstones

    scope = ProfileScope(tmp_path, "default")
    backend = SQLiteBackend({scope.hermes_home_key: tmp_path / "state.db"})
    try:
        store = backend.open(scope)
        ended = _begin(store)
        opened = _begin(store, 2)
        assert store.turn_facts.finish(turn_id=ended, user_row=None, reply_row=None)

        def sweep(conn):
            note_admission(conn, admission_id="a", author_kind="person")
            for key, retired_at in (("a", 1), ("recent", 10**12)):
                note_admission(conn, admission_id=key, author_kind="wake")
                tombstone = dict(admission_id=key, principal_id="p", target_session_id="s",
                                 request_id=key, retired_at=retired_at)
                conn.execute("INSERT INTO state_meta(key,value) VALUES (?,?)",
                             (ADMISSION_PREFIX + key, json.dumps(tombstone)))
            conn.execute("UPDATE admission_facts SET created_at=1")
            conn.execute("UPDATE turn_facts SET ended_at=1 WHERE ended_at IS NOT NULL")
            prune_retired_tombstones(conn)
            return {r[0] for r in conn.execute("SELECT admission_id FROM admission_facts")}

        remaining = store.holder()._execute_write(sweep)
        assert store.turn_facts.get(ended) is None
        assert store.turn_facts.cut(before_epoch=3) == [store.turn_facts.get(opened)]
        assert remaining == {"a", "recent"}
        assert store.turn_facts.finish(turn_id=opened, user_row=None, reply_row=None)

        def resweep(conn):
            prune_retired_tombstones(conn)
            return {r[0] for r in conn.execute("SELECT admission_id FROM admission_facts")}

        assert store.holder()._execute_write(resweep) == {"recent"}
    finally:
        backend.close()
