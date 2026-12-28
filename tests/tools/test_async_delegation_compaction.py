"""Registry hot path (Phase 2): cached reads, and records whose delivered bodies older code dropped.

The fixture mirrors the live registry's shape (147 records, ~150 delivered outbox events whose
payload carries the full batch ``results`` with tool traces, a duplicate archive in
``terminal.result``, 2 pending events) with synthetic text only.
"""
from __future__ import annotations

import json
import queue
import random
import time

import pytest

from tests.tools._delegation_rows import put_record, rows_db, stored
from tests.tools import test_async_delegation_terminal_receipts as helpers
from agent.subagents import background as ad
from tools import async_delegation_store as store
from agent.completion_notices.rendering import format_process_notification
from tests._delegation_ledger import ledger_transaction

N_RECORDS = 147
DAY = 24 * 60 * 60


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _clear_cache()
    ad._reset_for_tests()
    monkeypatch.setattr(helpers.process_registry, "completion_queue", queue.Queue())
    yield
    ad._reset_for_tests()
    _clear_cache()


def _clear_cache() -> None:
    store.units._CACHE.clear()


def _compacted(payload) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("payload_sha256"), str)


def _text(rng: random.Random, size: int) -> str:
    words = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel")
    out, n = [], 0
    while n < size:
        w = rng.choice(words)
        out.append(w)
        n += len(w) + 1
    return " ".join(out)[:size]


def _child(rng: random.Random, index: int, size: int) -> dict:
    return {
        "task_index": index, "status": "completed", "model": "test-model", "exit_reason": "completed",
        "summary": _text(rng, int(size * 0.4)),
        "tool_trace": [{"tool": "terminal", "args": _text(rng, 200), "result": _text(rng, 600)}
                       for _ in range(max(1, int(size * 0.6) // 860))],
        "duration_seconds": 12.5, "api_calls": 4,
    }


def _record(rng: random.Random, i: int, now: float, *, state: str, age: float, pending: bool,
            payload_kb: int) -> dict:
    delegation_id = f"deleg_{i:08x}"
    attempt_id = f"{delegation_id}:g0:abcd1234"
    goal = f"synthetic goal {i} " + _text(rng, 1500)
    children = [_child(rng, 0, payload_kb * 1024)]
    updated = now - age
    record = {
        "delegation_id": delegation_id, "state": state, "created_at": updated - 300,
        "updated_at": updated, "profile": "default",
        "source": {"kind": "single", "tasks": [{"goal": goal, "role": "leaf"}],
                   "shared_context": _text(rng, 2000)},
        "execution": {"model": "test-model", "provider": "test-provider",
                      "toolsets": ["terminal", "file", "web"]},
        "route": {"session_key": f"sk-{i}", "parent_session_id": f"parent-{i}", "platform": "telegram"},
        "attempt": {"attempt_id": attempt_id, "generation": 0, "redispatch_count": 0,
                    "owner_boot_id": "100:1.0", "started_at": updated - 300, "submitted_at": updated - 299,
                    "last_interrupted_at": None, "last_error": None},
        "terminal": None, "outbox": [],
        "lifecycle": [{"event": "spawned", "ts": updated - 300}],
    }
    if state == "running":
        if pending:  # a restart notice still owed to the parent
            record["outbox"].append({
                "event_id": f"{delegation_id}:restarted:g0", "type": "async_delegation_restarted",
                "state": "pending", "queued_boot_id": None, "created_at": now - 60,
                "delivered_at": None, "drop_reason": None,
                "payload": {"type": "async_delegation_restarted", "delegation_id": delegation_id,
                            "attempt_id": attempt_id, "attempt_generation": 0, "redispatch_count": 0,
                            "event_id": f"{delegation_id}:restarted:g0", "goal": goal, "goals": [goal],
                            "profile": "default"}})
        return record
    status = "completed" if state == "done" else "error"
    event_id = f"{delegation_id}:terminal:g0"
    payload = {
        "type": "async_delegation", "delegation_id": delegation_id, "attempt_id": attempt_id,
        "attempt_generation": 0, "redispatch_count": 0, "died_before_start": False,
        "session_key": f"sk-{i}", "parent_session_id": f"parent-{i}", "platform": "telegram",
        "profile": "default", "goal": goal, "goals": [goal], "context": record["source"]["shared_context"],
        "toolsets": ["terminal", "file", "web"], "role": "leaf", "model": "test-model",
        "status": status, "summary": None, "error": None, "api_calls": 4, "duration_seconds": 12.5,
        "dispatched_at": updated - 300, "completed_at": updated, "exit_reason": None,
        "is_batch": True, "results": children, "total_duration_seconds": 12.5, "event_id": event_id,
    }
    record["terminal"] = {"status": status, "completed_at": updated, "error": None,
                          "result": {"results": json.loads(json.dumps(children)),
                                     "total_duration_seconds": 12.5, "live_transcripts": []}}
    record["outbox"].append({
        "event_id": event_id, "type": "async_delegation",
        "state": "pending" if pending else "delivered", "queued_boot_id": "100:1.0",
        "created_at": updated, "delivered_at": None if pending else updated + 5,
        "drop_reason": None, "payload": payload})
    return record


def _build_registry(now: float) -> dict:
    """147 records: 142 done/failed (+ restart notices), 3 running, 2 pending events."""
    rng = random.Random(1234)
    records = {}
    for i in range(N_RECORDS):
        if i < 3:
            rec = _record(rng, i, now, state="running", age=120, pending=(i == 0), payload_kb=0)
        elif i == 3:  # a fresh completion not yet delivered
            rec = _record(rng, i, now, state="done", age=30, pending=True, payload_kb=60)
        else:
            age = 3600 if i < 20 else 2 * DAY + i * 600  # most are past the 24 h compaction age
            rec = _record(rng, i, now, state="failed" if i % 40 == 0 else "done", age=age,
                          pending=False, payload_kb=20 + (i * 37) % 141)
            if i % 16 == 0:  # delivered restart notices like the live file's
                rec["outbox"].insert(0, {
                    "event_id": f"{rec['delegation_id']}:restarted:g0", "type": "async_delegation_restarted",
                    "state": "delivered", "queued_boot_id": "100:1.0", "created_at": rec["created_at"],
                    "delivered_at": rec["created_at"] + 1, "drop_reason": None,
                    "payload": {"type": "async_delegation_restarted", "delegation_id": rec["delegation_id"],
                                "attempt_id": rec["attempt"]["attempt_id"], "attempt_generation": 0,
                                "event_id": f"{rec['delegation_id']}:restarted:g0",
                                "goal": rec["source"]["tasks"][0]["goal"],
                                "goals": [rec["source"]["tasks"][0]["goal"]], "profile": "default"}})
        records[rec["delegation_id"]] = rec
    return {"schema_version": store.SCHEMA_VERSION, "updated_at": now, "records": records}


def _seed(now: float) -> None:
    store.write_for_tests(_build_registry(now))
    _clear_cache()  # as if a fresh process started on this registry


def _compact_as_before(identifier: str) -> dict:
    """What code from before D3-20 left of a delivered payload, as an imported record has it; returns the payload."""
    with store.locked_registry() as registry:
        payload = registry["records"][identifier]["outbox"][0]["payload"]
        for key in ("results", "summary", "goals", "goal", "context", "toolsets"):
            payload.pop(key, None)
        payload["payload_sha256"] = "0" * 64
        return json.loads(json.dumps(payload))


def test_unchanged_registry_parses_and_checksums_once(monkeypatch):
    _seed(time.time())
    assert rows_db().stat().st_size > 8_000_000
    loads, checksums = [], []
    real_loads, real_checksum = json.loads, store._record_checksum
    monkeypatch.setattr(json, "loads", lambda *a, **k: loads.append(1) or real_loads(*a, **k))
    monkeypatch.setattr(store, "_record_checksum",
                        lambda r: checksums.append(1) or real_checksum(r))
    first = None
    for _ in range(100):
        with store.locked_registry(write=False) as registry:
            assert len(registry["records"]) == N_RECORDS
            if first is not None:
                assert registry is not first and registry == first  # private copies of one parse
            first = registry
    assert len(loads) == N_RECORDS + 1  # each row once, and the registry's own fields
    assert len(checksums) == N_RECORDS  # exactly one checksum pass


def test_writer_gets_private_copy_never_the_cache():
    _seed(time.time())
    with store.locked_registry(write=False) as cached:
        pass
    with store.locked_registry() as writable:
        assert writable is not cached
        writable["records"]["deleg_00000000"]["state"] = "mutated-in-flight"
        assert cached["records"]["deleg_00000000"]["state"] == "running"
        writable["records"]["deleg_00000000"]["state"] = "running"


def test_own_write_refreshes_cache():
    _seed(time.time())
    with store.locked_registry(write=False) as before:
        assert before["records"]["deleg_00000001"]["attempt"]["last_error"] is None
    with store.locked_registry() as registry:
        registry["records"]["deleg_00000001"]["attempt"]["last_error"] = "own-write"
    with store.locked_registry(write=False) as after:
        assert after["records"]["deleg_00000001"]["attempt"]["last_error"] == "own-write"
        assert "_invalid_record_ids" not in after


def test_another_process_write_is_read_and_only_its_row_is_parsed(monkeypatch):
    _seed(time.time())
    with store.locked_registry(write=False):
        pass
    other = stored()["records"]["deleg_00000002"]
    other["attempt"]["last_error"] = "other-process"
    other["integrity"] = store._record_checksum(other)
    put_record("deleg_00000002", other)
    loads = []
    real_loads = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **k: loads.append(1) or real_loads(*a, **k))
    with store.locked_registry(write=False) as registry:
        assert registry["records"]["deleg_00000002"]["attempt"]["last_error"] == "other-process"
    assert len(loads) == 2  # the row, and the registry's own fields


def test_a_changed_record_is_quarantined_after_cache_hit():
    _seed(time.time())
    with store.locked_registry(write=False) as registry:
        assert "_invalid_record_ids" not in registry
    record = stored()["records"]["deleg_00000007"]
    record["source"]["tasks"][0]["goal"] = "Z" + record["source"]["tasks"][0]["goal"][1:]
    put_record("deleg_00000007", record)
    with store.locked_registry(write=False) as registry:
        assert registry["_invalid_record_ids"] == ["deleg_00000007"]
    with pytest.raises(store.RegistryError, match="deleg_00000007 failed integrity"):
        store.read_registry()
    # The quarantined record is carried through a write untouched, still quarantined.
    with store.locked_registry() as registry:
        pass
    _clear_cache()
    with store.locked_registry(write=False) as registry:
        assert registry["_invalid_record_ids"] == ["deleg_00000007"]
    assert stored()["records"]["deleg_00000007"] == record


def test_completion_delivered_then_compacted_still_renders_result(monkeypatch):
    identifier, worker, result = helpers.dispatch(monkeypatch)
    worker()
    event = helpers.process_registry.completion_queue.get_nowait()
    claim = ad.claim_event_delivery(event, "renderer")
    assert claim
    ad.complete_event_delivery(event, claim)

    _compact_as_before(identifier)
    canonical = helpers.registry_record(identifier)
    assert canonical["outbox"][0]["state"] == "delivered"
    assert "summary" not in canonical["outbox"][0]["payload"]
    assert canonical["terminal"]["result"]["summary"] == "receipt-nonce"

    # Restart path: recovery re-syncs the SQLite mirror from the (now compacted) canonical record.
    _clear_cache()
    ad.recover_abandoned_delegations()
    assert ad.claim_completion_delivery(identifier, "late-claim", event=event) is False  # settled
    mirror = helpers.row(identifier)
    assert mirror["delivery_state"] == "delivered"
    mirror_event = json.loads(mirror["event_json"])
    assert mirror_event["summary"] == "receipt-nonce", "the mirror keeps the full envelope"
    assert "receipt-nonce" in format_process_notification(mirror_event)
    assert ad.get_durable_delegation(identifier)["result"] == result


def test_compacted_resync_onto_empty_mirror_row_never_reopens_delivery(monkeypatch):
    """A compacted canonical envelope resynced onto a mirror row whose event_json is gone must leave
    the row settled (``delivered``), never ``pending`` with a body-less replay source."""
    identifier, worker, result = helpers.dispatch(monkeypatch)
    worker()
    event = helpers.process_registry.completion_queue.get_nowait()
    claim = ad.claim_event_delivery(event, "renderer")
    ad.complete_event_delivery(event, claim)
    _compact_as_before(identifier)
    with ledger_transaction() as conn:
        conn.execute("UPDATE async_delegations SET event_json=NULL WHERE delegation_id=?", (identifier,))
    _clear_cache()
    ad.recover_abandoned_delegations()
    assert ad.claim_completion_delivery(identifier, "late", event=event) is False
    assert helpers.row(identifier)["delivery_state"] == "delivered"
    q = queue.Queue()
    ad.restore_undelivered_completions(q)
    assert q.empty(), "a delivered completion is never replayed"
    assert ad.get_durable_delegation(identifier)["result"] == result


def test_caller_mutating_a_shared_read_never_corrupts_later_reads():
    """Prism 81679117ed4f: the cached registry is shared, so a reader that mutates what it was
    handed (or tries to) must not change what the next cache-hit reader in this process sees."""
    import contextlib

    _seed(time.time())
    reads = (store.read_registry, lambda: store.locked_registry(write=False).__enter__())
    for read in reads:
        shared = read()
        record = shared["records"]["deleg_00000000"]
        for mutate in (
            lambda: record.__setitem__("state", "corrupted"),
            lambda: record["attempt"].__setitem__("last_error", "corrupted"),
            lambda: record.setdefault("injected", 1),
            lambda: record.setdefault("outbox", []).append({"state": "corrupted"}),
            lambda: shared["records"].pop("deleg_00000001"),
            lambda: shared.update({"schema_version": -1}),
        ):
            with contextlib.suppress(TypeError):
                mutate()
        assert store.units._CACHE  # the next read is a cache HIT, not a re-parse
        with store.locked_registry(write=False) as again:
            fresh = again["records"]["deleg_00000000"]
            assert fresh["state"] == "running"
            assert fresh["attempt"]["last_error"] is None
            assert "injected" not in fresh
            assert all(e.get("state") != "corrupted" for e in fresh.get("outbox", []))
            assert "deleg_00000001" in again["records"]
            assert again["schema_version"] == store.SCHEMA_VERSION
        with store.locked_registry() as writable:  # the write path's private copy is clean and mutable
            writable["records"]["deleg_00000000"]["attempt"]["last_error"] = None
            assert writable["records"]["deleg_00000000"]["state"] == "running"
            assert "deleg_00000001" in writable["records"]


def test_shared_read_still_copies_as_plain_mutable_json():
    import copy as _copy

    _seed(time.time())
    record = store.read_registry()["records"]["deleg_00000000"]
    assert isinstance(record, dict) and isinstance(record.get("outbox", []), list)
    for clone in (json.loads(json.dumps(record)), _copy.deepcopy(record), {**record}, dict(record)):
        clone["state"] = "mine"
    deep = _copy.deepcopy(record)
    deep["attempt"]["last_error"] = "mine"
    deep.setdefault("outbox", []).append({"x": 1})
    assert store.read_registry()["records"]["deleg_00000000"]["state"] == "running"
    assert store.read_registry()["records"]["deleg_00000000"]["attempt"]["last_error"] is None


def _sync_mirror(payload, result, disposition=None) -> None:
    with ad._DB_LOCK, ad._ledger() as ledger:
        ledger.delegation_mirror.sync_completion(ad._canonical_completion(payload, result, disposition))


def test_compacted_canonical_never_reopens_a_mirror_row_with_a_stub(monkeypatch):
    """Prism 565b0259b9ff: ``sync_completion`` with a delivered, compacted canonical payload onto a
    mirror row whose event_json is NULL must not make the row pending with the identity-only stub."""
    identifier, worker, _result = helpers.dispatch(monkeypatch)
    worker()
    event = helpers.process_registry.completion_queue.get_nowait()
    claim = ad.claim_event_delivery(event, "renderer")
    ad.complete_event_delivery(event, claim)
    stub = _compact_as_before(identifier)
    assert _compacted(stub) and "summary" not in stub and "results" not in stub
    with ledger_transaction() as conn:
        conn.execute("UPDATE async_delegations SET event_json=NULL WHERE delegation_id=?", (identifier,))
    _sync_mirror(stub, None)
    row = helpers.row(identifier)
    assert row["delivery_state"] != "pending", "a compacted stub must never become a pending replay source"
    replay = json.loads(row["event_json"] or "null")
    assert replay is None or not _compacted(replay), "the mirror's replay source was replaced by the stub"


def test_compacted_other_attempt_writes_its_result_without_reopening(monkeypatch):
    """Prism 781de1176bcd: a compacted completion for attempt B onto a mirror row holding attempt A's
    event_json and result must store B's result, settle the row, and never reopen it to pending."""
    identifier, worker, _result = helpers.dispatch(monkeypatch)
    worker()
    event = helpers.process_registry.completion_queue.get_nowait()
    claim = ad.claim_event_delivery(event, "renderer")
    ad.complete_event_delivery(event, claim)
    stub = _compact_as_before(identifier)
    attempt_a = {**event, "event_id": "evt-attempt-a"}
    with ledger_transaction() as conn:
        conn.execute(
            "UPDATE async_delegations SET event_json=?, result_json=?, state='running' WHERE delegation_id=?",
            (json.dumps(attempt_a), json.dumps({"summary": "old"}), identifier))
    _sync_mirror(stub, {"summary": "new"}, "delivered")
    row = helpers.row(identifier)
    assert json.loads(row["result_json"]) == {"summary": "new"}, "the previous attempt's result survived"
    assert row["state"] == stub.get("status", "completed")
    assert row["delivery_state"] != "pending"
    replay = json.loads(row["event_json"] or "null")
    assert replay is None or not _compacted(replay)

    # No supplied result: the mismatched previous-attempt result is cleared, not kept.
    with ledger_transaction() as conn:
        conn.execute("UPDATE async_delegations SET event_json=?, result_json=? WHERE delegation_id=?",
                     (json.dumps(attempt_a), json.dumps({"summary": "old"}), identifier))
    _sync_mirror(stub, None, "delivered")
    assert helpers.row(identifier)["result_json"] is None
