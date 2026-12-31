"""Admission-owned transactions and the profile's turn facts."""

import re

import pytest

from persistence import SessionId
from persistence.authority.admissions import claim_order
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


def test_stop_running_names_turns_by_execution_and_keeps_the_first_cause(backend, scope_a):
    facts = backend.open(scope_a).turn_facts
    stopped, cut, ended = (_begin(backend.open(scope_a), generation) for generation in (1, 2, 3))
    assert facts.stop_running(turns=[("s", 1)], cause="user_stop") == 1
    assert facts.finish(turn_id=ended, user_row=None, reply_row=None)
    turns = [("s", 1), ("s", 2), ("s", 3), ("s", 4), ("other", 2)]
    assert facts.stop_running(turns=turns, cause="restart", restart_id="boot") == 1
    assert [(row.stop_cause, row.restart_id) for row in map(facts.get, (stopped, cut, ended))] == [
        ("user_stop", None), ("restart", "boot"), (None, None)]
    assert facts.stop_running(turns=[], cause="restart") == 0


def test_stop_running_stores_every_cause_or_none(backend, scope_a):
    facts = backend.open(scope_a).turn_facts
    first, second = (_begin(backend.open(scope_a), generation) for generation in (1, 2))
    with pytest.raises(PersistenceError):
        facts.stop_running(turns=[("s", 1), ("s", 2)], cause="no such cause")
    assert [facts.get(turn).stop_cause for turn in (first, second)] == [None, None]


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


def _session(store, sid="s"):
    store.sessions.create(NewSession(session_id=SessionId(sid), source="telegram"))
    return store.runtime.begin_epoch(instance_id="owner")


def _admit(store, epoch, request, facts=None, **extra):
    from persistence.authority.admissions import AdmissionFacts
    return store.admissions.admit(epoch=epoch, principal_id="p", session_id="s", request_id=request, payload={"text": request},
                                  facts=facts and AdmissionFacts(facts), **extra)[0]


def _say(store, role, text, **fields):
    from persistence.conversation.messages import NewMessage
    return int(store.messages.append(SessionId("s"), NewMessage(role=role, content=text, **fields)))


def _settle(store, epoch, claim, outcome="completed", **extra):
    return store.admissions.settle(epoch=epoch, admission_id=claim.admission_id, generation=claim.generation,
                                   outcome=outcome, result={}, **extra)


def test_a_claim_begins_one_turn_and_its_return_takes_it_back(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _session(store)
    _admit(store, epoch, "first"), _admit(store, epoch, "second")
    rows = [row.admission_id for row in store.admissions.list(session_id="s")]
    claim = store.admissions.claim(epoch=epoch, session_id="s", head=rows[0], batch=(rows[1],), turn_cause="person")
    turn = store.turn_facts.get(claim.turn_id)
    assert (turn.head_admission_id, turn.cause, turn.owner_epoch, turn.generation, turn.ended_at) == (
        rows[0], "person", epoch, claim.generation, None)
    assert claim.batch[0].turn_id is None
    store.admissions.return_claim(epoch=epoch, admission_id=claim.admission_id, generation=claim.generation,
                                  queued_owner_epoch=claim.queued_owner_epoch,
                                  batch={rows[1]: claim.batch[0].queued_owner_epoch})
    assert store.turn_facts.get(claim.turn_id) is None
    again = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    assert again.turn_id != claim.turn_id and store.turn_facts.get(again.turn_id) is not None


def test_a_claim_without_a_cause_records_nothing_and_a_wrong_one_claims_nothing(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _session(store)
    _admit(store, epoch, "first")
    with pytest.raises(PersistenceError, match="invalid_params"):
        store.admissions.claim(epoch=epoch, session_id="s", turn_cause="nobody")
    claim = store.admissions.claim(epoch=epoch, session_id="s")
    assert claim.turn_id is None
    _settle(store, epoch, claim)
    assert store.turn_facts.cut(before_epoch=epoch + 1) == []


@pytest.mark.parametrize("outcome", ["completed", "failed", "interrupted"])
def test_settlement_ends_the_turn_with_its_question_and_reply(backend, scope_a, outcome):
    store = backend.open(scope_a)
    epoch = _session(store)
    _say(store, "user", "earlier"), _say(store, "assistant", "earlier reply")
    _admit(store, epoch, "ask")
    claim = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    _say(store, "user", "overheard", observed=True)
    asked = _say(store, "user", "ask")
    _say(store, "assistant", "", tool_calls=({"id": "c", "type": "function", "function": {"name": "t", "arguments": "{}"}},))
    _say(store, "tool", "done", tool_call_id="c")
    replied = _say(store, "assistant", "answer")
    _settle(store, epoch, claim, outcome)
    turn = store.turn_facts.get(claim.turn_id)
    assert (turn.user_row, turn.reply_row) == (asked, replied if outcome == "completed" else None)
    assert turn.ended_at is not None


def test_the_rows_a_caller_names_win_and_a_compacted_turn_names_none_itself(backend, scope_a):
    from persistence.authority.admissions import TurnRows
    store = backend.open(scope_a)
    epoch = _session(store)
    for request, known, expected in (("a", TurnRows(901, 902), (901, 902)), ("b", None, (None, None))):
        _admit(store, epoch, request)
        claim = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
        _say(store, "user", "summary of before", compressed_summary=True)
        _say(store, "user", request), _say(store, "assistant", "answer")
        _settle(store, epoch, claim, **({"turn_rows": known} if known else {}))
        turn = store.turn_facts.get(claim.turn_id)
        assert (turn.user_row, turn.reply_row) == expected and turn.ended_at is not None


def test_a_discarded_lost_turn_ends_too(backend, scope_a):
    store = backend.open(scope_a)
    epoch = _session(store)
    _admit(store, epoch, "lost")
    claim = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    asked = _say(store, "user", "lost")
    after = store.runtime.begin_epoch(instance_id="next")
    store.admissions.recover(epoch=after)
    assert [turn.turn_id for turn in store.turn_facts.cut(before_epoch=after)] == [claim.turn_id]
    store.admissions.resolve_unknown(epoch=after, admission_id=claim.admission_id, generation=claim.generation)
    turn = store.turn_facts.get(claim.turn_id)
    assert (turn.user_row, turn.reply_row) == (asked, None) and turn.ended_at is not None
    assert store.turn_facts.cut(before_epoch=after) == []


def test_a_completion_still_folds_when_a_person_wrote_after_it(backend, scope_a):
    from persistence.authority.admissions import QueuedFold
    store = backend.open(scope_a)
    epoch = _session(store)
    done = _admit(store, epoch, "done-1", "wake")
    _admit(store, epoch, "hello", "person")
    batch = _admit(store, epoch, "done-1+2", "wake", fold=QueuedFold(done.admission_id, frozenset()))
    assert store.admissions.get(admission_id=done.admission_id).outcome == "cancelled"
    _admit(store, epoch, "later wake", "wake")
    with pytest.raises(PersistenceError, match="stale_generation"):
        _admit(store, epoch, "done-1+2+3", "wake", fold=QueuedFold(batch.admission_id, frozenset()))
    ran = []
    while claim := store.admissions.claim(epoch=epoch, session_id="s"):
        ran.append(claim.request_id)
        _settle(store, epoch, claim)
    assert ran == ["hello", "done-1+2", "later wake"]


def test_a_returned_wake_beside_a_newer_one_waits_and_the_next_admit_replaces_both(backend, scope_a):
    """A return undoes its claim exactly, so two rows of one key can wait. Both were accepted and neither ran, so
    neither may vanish while an owner is stopping; the next wake for the key replaces the two."""
    from persistence.authority.admissions import AdmissionFacts, AdmissionHold
    store = backend.open(scope_a)
    epoch = _session(store)

    def wake(request):
        decision = AdmissionHold()
        row = store.admissions.admit(epoch=epoch, principal_id="p", session_id="s", request_id=request, payload={"text": request},
                                     facts=AdmissionFacts("wake", "kanban", "card:t_1"), hold_result=decision)[0]
        return row.admission_id, decision.coalesced
    first, _ = wake("first")
    claim = store.admissions.claim(epoch=epoch, session_id="s")
    second, replaced = wake("second")
    assert replaced == ()
    store.admissions.return_claim(epoch=epoch, admission_id=first, generation=claim.generation,
                                  queued_owner_epoch=claim.queued_owner_epoch)
    assert {row.admission_id for row in store.admissions.list(session_id="s")} == {first, second}
    third, replaced = wake("third")
    assert set(replaced) == {first, second}
    assert [row.admission_id for row in store.admissions.list(session_id="s")] == [third]


def test_a_record_that_cannot_be_written_loses_only_itself(backend, scope_a):
    store = backend.open(scope_a)
    if not store.capabilities.physical_admin:
        pytest.skip("a statement fails only in a real database")
    epoch = _session(store)

    def refuse(verb, table):
        store.holder()._execute_write(lambda conn: conn.execute(
            f"CREATE TRIGGER no_{table} BEFORE {verb} ON {table} BEGIN SELECT RAISE(ABORT, 'refused'); END"))
    refuse("INSERT", "admission_facts")
    _admit(store, epoch, "kept", "person")
    assert [row.author_kind for row in store.admissions.list(session_id="s")] == [None]
    claim = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    refuse("UPDATE", "turn_facts")
    assert _settle(store, epoch, claim).status == "terminal"
    assert store.turn_facts.get(claim.turn_id).ended_at is None


def test_an_unreadable_record_table_costs_the_record_not_the_turn(backend, scope_a):
    store = backend.open(scope_a)
    if not store.capabilities.physical_admin:
        pytest.skip("a table is lost only in a real database")
    from persistence.sqlite.gateway import turn_facts as ops
    epoch, before = _session(store), ops.write_failures
    _admit(store, epoch, "first")
    store.holder()._execute_write(lambda conn: conn.execute("DROP TABLE turn_facts"))
    claim = store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person")
    assert (claim.request_id, claim.status, claim.turn_id) == ("first", "started", None)
    assert ops.write_failures == before + 1
    assert _settle(store, epoch, claim).status == "terminal"


@pytest.mark.parametrize("damage", ["DROP TABLE admission_facts", "ALTER TABLE admission_facts DROP COLUMN rank",
                                    "ALTER TABLE admission_facts RENAME COLUMN coalesce_key TO gone"],
                         ids=["lost", "no-rank", "no-key"])
def test_an_unreadable_author_table_costs_the_order_not_the_queue(backend, scope_a, damage):
    """Without who wrote what, the queue runs in admission order."""
    store = backend.open(scope_a)
    if not store.capabilities.physical_admin:
        pytest.skip("a table is damaged only in a real database")
    from persistence.sqlite.gateway import turn_facts as ops
    epoch, before = _session(store), ops.read_failures
    for name, author in (("wake", "wake"), ("hello", "person")):
        _admit(store, epoch, name, author)
    assert [row.author_kind for row in store.admissions.list(session_id="s")] == ["wake", "person"]

    store.holder()._execute_write(lambda conn: conn.execute(damage))
    assert [row.author_kind for row in store.admissions.list(session_id="s")] == [None, None]
    _admit(store, epoch, "later", "person")
    # The head and the batch are checked in separate reads: unless they agree on the order, a batch is refused forever.
    rows = sorted(store.admissions.list(session_id="s"), key=lambda row: claim_order(
        intent=row.intent, author_kind=row.author_kind, rank=row.rank, seq=row.seq))
    claim = store.admissions.claim(epoch=epoch, session_id="s", head=rows[0].admission_id, batch=(rows[1].admission_id,))
    assert claim and [claim.request_id, claim.batch[0].request_id] == ["wake", "hello"]
    store.admissions.return_claim(epoch=epoch, admission_id=claim.admission_id, generation=claim.generation,
                                  queued_owner_epoch=claim.queued_owner_epoch,
                                  batch={row.admission_id: row.queued_owner_epoch for row in claim.batch})
    ran = []
    while claim := store.admissions.claim(epoch=epoch, session_id="s", turn_cause="person"):
        ran.append(claim.request_id)
        _settle(store, epoch, claim)
    assert ran == ["wake", "hello", "later"] and ops.read_failures > before


@pytest.mark.parametrize("code", ["SQLITE_BUSY", "SQLITE_CORRUPT"])
def test_only_a_lost_table_is_read_around(code):
    """A busy store is retried and a damaged file halts the store's writes, as for every other table."""
    import sqlite3

    from persistence.sqlite.gateway import turn_facts as ops
    asked = []

    def fail(facts):
        asked.append(facts)
        exc = sqlite3.OperationalError(code)
        exc.sqlite_errorcode = getattr(sqlite3, code)
        raise exc
    with pytest.raises(sqlite3.OperationalError):
        ops.with_facts(fail)
    assert len(asked) == 1
