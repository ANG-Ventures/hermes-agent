"""async-delegations.lock contention must not lose a dispatched child (t_86324a22).

2026-11-09 02:26 (Studio default gateway): a delegate_task background dispatch died in 9 s with
``submission telemetry failed: TimeoutError: timed out acquiring .../async-delegations.lock``
after the parent had already been told the child was running. The registry was 34.5 MB: settled
``done`` records of up to 6.16 MB (full terminal results + the inherited parent transcript in
``source.tasks[].materialized_prefill_messages``) that compaction never shrank, and every lock
holder loads -- and every writer rewrites + fsyncs -- the whole file.
"""
from __future__ import annotations

import fcntl
import hashlib
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from agent.subagents import background as ad
from tools import async_delegation_store as store
from utils import gil

from tests.tools._delegation_rows import rows_db
from tests.tools.test_async_delegation_persistence import (  # noqa: F401
    _isolated_registry,
    _load,
    _spec,
)

BIG_BYTES = 6_000_000


def _big_done_record(delegation_id: str, size: int = BIG_BYTES) -> dict:
    """A settled, delivered ``done`` record shaped like the live 6.16 MB one."""
    now = time.time()
    blob = "x" * (size // 3)
    return {
        "delegation_id": delegation_id, "state": "done", "created_at": now - 120, "updated_at": now - 60,
        "profile": "default",
        "source": {"kind": "single", "shared_context": None, "tasks": [{
            "goal": "summarize", "role": "leaf", "context": "ctx",
            "materialized_prefill_messages": [{"role": "user", "content": blob}],
        }]},
        "execution": {"model": "m"}, "route": {"session_key": "k"},
        "attempt": {"attempt_id": f"{delegation_id}:g0:abcd1234", "generation": 0, "redispatch_count": 0,
                    "owner_boot_id": "100:1.0", "started_at": now - 120, "submitted_at": now - 119,
                    "last_interrupted_at": None, "last_error": None},
        "terminal": {"status": "completed", "completed_at": now - 60, "error": None,
                     "result": {"summary": blob, "results": [{"task_index": 0, "status": "completed",
                                                             "summary": blob, "tool_trace": []}]}},
        "outbox": [{"event_id": f"{delegation_id}:terminal:g0", "type": "async_delegation",
                    "state": "delivered", "queued_boot_id": "100:1.0", "created_at": now - 60,
                    "delivered_at": now - 59, "drop_reason": None,
                    "payload": {"type": "async_delegation", "delegation_id": delegation_id,
                                "event_id": f"{delegation_id}:terminal:g0",
                                "attempt_id": f"{delegation_id}:g0:abcd1234", "attempt_generation": 0,
                                "profile": "default", "status": "completed", "completed_at": now - 60,
                                "summary": "short"}}],
    }


def _seed(records: dict) -> None:
    ad._write_registry_for_tests({"schema_version": 1, "updated_at": time.time(), "records": records})


def _hold_lock(seconds: float) -> threading.Thread:
    """Another holder (a sibling gateway) keeps the registry lock for ``seconds``."""
    lpath = store.registry_path().with_suffix(".lock")
    started = threading.Event()

    def run():
        with lpath.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            started.set()
            time.sleep(seconds)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert started.wait(5)
    return thread


def test_dispatch_survives_a_sibling_holding_the_lock_past_one_timeout(monkeypatch):
    """Red before the fix: mark_submitted gave up after one 5 s wait and the child never ran,
    though the parent had already been told it was running."""
    ran = threading.Event()
    done = threading.Event()
    holders: list[threading.Thread] = []
    hold_s = getattr(store, "LOCK_TIMEOUT_SECONDS", 5.0) + 1.5

    def runner():
        ran.set()
        return {"status": "completed", "summary": "done"}

    class SiblingHoldsLockExecutor:
        """A sibling gateway takes the lock right before this worker's submission write."""

        def submit(self, fn):
            holders.append(_hold_lock(hold_s))
            threading.Thread(target=lambda: (fn(), done.set()), daemon=True).start()
            return None

    monkeypatch.setattr(ad, "_get_executor", lambda workers: SiblingHoldsLockExecutor())
    result = ad.dispatch_async_delegation_batch(
        goals=["continue the report"], context=None, toolsets=None, role="leaf",
        model="test-model", session_key="agent:main:telegram:dm:123", parent_session_id="parent-1",
        runner=runner, durable_spec=_spec(), current_boot_id="100:1.0",
    )
    assert result["status"] == "dispatched", result
    assert done.wait(40), "worker never finished"
    for holder in holders:
        holder.join(10)
    record = _load()["records"][result["delegation_id"]]
    assert ran.is_set(), f"child never ran: {record.get('terminal')}"
    assert record["attempt"]["submitted_at"] is not None
    assert record["state"] == "done"


def test_mark_submitted_gives_up_after_its_budget(monkeypatch):
    rec, _ = store.persist_dispatch(delegation_id="d", durable_spec=_spec(), boot_id="100:1.0",
                                    dispatched_at=time.time())
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    holder = _hold_lock(2.0)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        store.mark_submitted("d", rec["attempt"]["attempt_id"], budget_seconds=0.7)
    elapsed = time.monotonic() - t0
    holder.join(5)
    assert 0.6 <= elapsed < 1.9, elapsed
    assert store.mark_submitted("d", rec["attempt"]["attempt_id"]) is True


def test_lock_acquisition_logs_wait_hold_and_registry_bytes(caplog, monkeypatch):
    monkeypatch.setattr(store, "LOCK_SLOW_LOG_MS", 0.0)
    _seed({})
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        with store.locked_registry():
            pass
    lines = [r.getMessage() for r in caplog.records if "async_delegation_registry_lock" in r.getMessage()]
    assert lines, "no lock timing line"
    assert all(k in lines[-1] for k in ("wait_ms=", "hold_ms=", "registry_bytes=", "acquired=True"))


def test_admission_is_not_refused_while_a_finished_result_is_redacted(monkeypatch):
    """append_terminal redacted the result while holding the registry lock (t_f27172df): in a busy gateway
    that held it for 20 s, so delegate_task was refused with registry_error. An admission check made at
    any point of the redaction, on a 9 MB registry, must get the lock."""
    from agent.subagents import redaction

    padding = {}
    for i in range(200):
        settled = _big_done_record(f"done{i}", size=3_000)
        settled["source"].update(shared_context="x" * 40_000, pad=[0] * 2_000)
        padding[f"done{i}"] = settled
    _seed(padding)
    assert rows_db().stat().st_size > 8_500_000
    record, why = store.persist_dispatch(
        delegation_id="unit", durable_spec=_spec(), boot_id="100:1.0", dispatched_at=time.time())
    assert why is None
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    admissions = []
    real = redaction.redact_for_egress

    def redact_while_admitting(text, **kwargs):
        if len(admissions) < 8:
            admissions.append(store.admission_refusal())
        return real(text, **kwargs)

    monkeypatch.setattr(redaction, "redact_for_egress", redact_while_admitting)
    payload = store.append_terminal(
        "unit", record["attempt"]["attempt_id"], {"status": "completed", "summary": "answer"}, "completed")

    assert payload["summary"] == "answer"
    assert store.read_registry()["records"]["unit"]["terminal"]["result"]["summary"] == "answer"
    assert admissions and set(admissions) == {None}


def test_record_checksums_never_release_the_gil_under_the_lock(monkeypatch):
    """hashlib releases the GIL from 2048 bytes up. One release per record, each waiting behind the
    gateway's busy threads, held the registry lock for 10 s and more (t_f27172df)."""
    record = _big_done_record("done", size=30_000)
    expected = hashlib.sha256(store._canonical_record_bytes(record)).hexdigest()
    real, sizes = hashlib.sha256, []

    class Recording:
        def __init__(self, data=b""):
            self._digest = real()
            self.update(data)

        def update(self, data):
            sizes.append(len(data))
            self._digest.update(data)

        def hexdigest(self):
            return self._digest.hexdigest()

    monkeypatch.setattr(hashlib, "sha256", Recording)
    assert store._record_checksum(record) == expected
    assert max(sizes) < 2048
    # The write path hashes every record too, and its row.
    sizes.clear()
    _seed({f"done{i}": _big_done_record(f"done{i}", size=30_000) for i in range(20)})
    assert len(sizes) > 20 and max(sizes) < 2048


def test_a_registry_read_never_copies_two_records_in_one_call(monkeypatch):
    """t_281d31ff: a marshal call keeps the GIL until it returns, so one call over the whole registry
    stopped every thread of the gateway. Threads get their turn between records."""
    _seed({f"d{i}": _big_done_record(f"d{i}", size=30_000) for i in range(12)})
    before = store.read_registry()
    real, copied = gil.marshal.dumps, []

    def dumps(value):
        data = real(value)
        copied.append(sum(f"d{i}:terminal:g0".encode() in data for i in range(12)))
        return data

    monkeypatch.setattr(gil, "marshal", SimpleNamespace(dumps=dumps, loads=gil.marshal.loads))
    after = store.read_registry()
    assert after == before and list(after) == list(before) and list(after["records"]) == list(before["records"])
    assert sum(copied) == 12 and max(copied) == 1
    after["records"]["d1"]["terminal"]["result"]["summary"] = "changed by a caller"
    after["records"].pop("d2")
    assert store.read_registry() == before


def test_the_periodic_readers_copy_no_registry_and_change_none(monkeypatch):
    """The admitted-completion sweep and the mirror recovery read the whole registry every few seconds."""
    records = {f"d{i}": _big_done_record(f"d{i}", size=3000) for i in range(3)}
    records["d1"]["outbox"][0].update(state="admitted", admitted_at=time.time())
    _seed(records)
    for delegation_id in records:  # the mirror rows the recovery compares with the registry
        ad._persist_dispatch({"delegation_id": delegation_id, "session_key": "k", "dispatched_at": time.time()})
    before = store.read_registry()
    with monkeypatch.context() as patch:
        patch.setattr(store, "_copy_registry", lambda _r: pytest.fail("copied the whole registry"))
        (event,) = store.admitted_events()
        event["payload"]["summary"] = "changed by a caller"
        assert ad._sync_canonical_terminals(set()) == set(records)
    assert store.read_registry() == before
    # A writer never gets the cached object, whatever it asks for.
    with pytest.raises(RuntimeError), store.locked_registry(shared=True) as registry:
        registry["records"].clear()
        raise RuntimeError
    assert store.read_registry() == before


def test_a_shared_read_gives_the_periodic_readers_what_a_copy_gave(monkeypatch):
    """t_e4afdfa2: same admitted events and same mirror evidence, in the same order, with and without the copy."""
    records = {f"d{i}": _big_done_record(f"d{i}", size=3000) for i in range(6)}
    records["d1"]["outbox"][0].update(state="admitted", admitted_at=1.0)
    records["d4"]["outbox"][0].update(state="admitted", admitted_at=2.0)
    records["d2"].update(state="running")
    records["d3"]["outbox"][0]["payload"]["attempt_id"] = "another attempt"  # invalid evidence
    records["d5"].update(outbox=[])
    _seed(records)
    ids = [*records, "absent"]

    def read():
        invalid = set()
        with store.locked_registry(write=False, shared=True) as registry:
            pass
        return registry, store.admitted_events(), ad._canonical_evidence(registry, ids, invalid), invalid

    shared = read()
    load = store._load
    monkeypatch.setattr(store, "_load", lambda *a, **k: load(*a, **{**k, "shared": False}))
    copied = read()
    assert shared[0] is not copied[0] and shared == copied
    assert len(shared[1]) == 2 and shared[3] == {"d3"}
