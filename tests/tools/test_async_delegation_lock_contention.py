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
from pathlib import Path

import pytest

from agent.subagents import background as ad
from tools import async_delegation_store as store
from tools.delegation_store import sidecars
from utils import gil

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
    store._REGISTRY_CACHE.clear()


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


def test_settled_oversized_record_is_offloaded_to_a_sidecar_with_backup():
    _seed({"big": _big_done_record("big")})
    assert store.registry_path().stat().st_size > BIG_BYTES * 0.9

    record, why = store.persist_dispatch(
        delegation_id="new", durable_spec=_spec(), boot_id="100:1.0", dispatched_at=time.time())
    assert why is None and record is not None

    path = store.registry_path()
    after = path.stat().st_size
    assert after < 64 * 1024, f"registry still {after} bytes after a dispatch"
    assert list(path.parent.glob(f"{path.name}.pre-compact-*")), "no backup before the migration"

    stub = _load()["records"]["big"]
    full = sidecars.read_offloaded_record(path, stub)
    assert full is not None, "sidecar missing or failed its hash"
    assert full["terminal"]["result"]["summary"] == "x" * (BIG_BYTES // 3)
    assert full["source"]["tasks"][0]["materialized_prefill_messages"]
    # The stub keeps identity, so canonical consumers still accept it. With the registry path the
    # full result comes back from the sidecar; without it, None (the SQLite mirror keeps its own
    # full result rather than being overwritten with the preview).
    registry = store.read_registry()
    assert store.canonical_terminal(registry, "big")["execution_result"] is None
    full_result = store.canonical_terminal(registry, "big", path=path)["execution_result"]
    assert full_result["summary"] == "x" * (BIG_BYTES // 3)
    assert stub["terminal"]["result"]["results"][0]["status"] == "completed"
    assert "materialized_prefill_messages" not in stub["source"]["tasks"][0]


def test_offload_is_idempotent_and_skips_pending_records():
    pending = _big_done_record("pending")
    pending["outbox"][0]["state"] = "pending"
    _seed({"big": _big_done_record("big"), "pending": pending})
    for i in range(2):
        store.persist_dispatch(delegation_id=f"n{i}", durable_spec=_spec(), boot_id="100:1.0",
                               dispatched_at=time.time())
    path = store.registry_path()
    assert sorted(p.name for p in sidecars.sidecar_dir(path).iterdir()) == ["big.json"]
    records = _load()["records"]
    assert "offloaded" not in records["pending"], "a pending delivery must keep its full body"
    marker = records["big"]["offloaded"]
    assert marker["sha256"] == hashlib.sha256((path.parent / marker["sidecar"]).read_bytes()).hexdigest()


def test_a_backlog_of_oversized_records_is_offloaded_a_few_per_write():
    """Every sidecar is fsynced under the registry lock, so one write must not drain a whole
    backlog (t_ea364620); the following writes finish it."""
    _seed({f"big{i}": _big_done_record(f"big{i}", size=45_000) for i in range(10)})
    path = store.registry_path()
    counts = []
    for _ in range(3):
        assert store.admission_refusal() is None
        counts.append(len(list(sidecars.sidecar_dir(path).glob("*.json"))))
    assert counts == [4, 8, 10]
    assert all("offloaded" in record for record in _load()["records"].values())


def test_records_waiting_for_offload_reach_their_sidecar_uncompacted():
    """Compaction strips a day-old record's tool traces and delivered payload body, so it must not
    touch a record that is still waiting for its sidecar (Prism 9504be3aaf04)."""
    old = time.time() - 48 * 3600
    records = {}
    for i in range(store.MAX_OFFLOADS_PER_WRITE + 1):
        record = _big_done_record(f"big{i}", size=45_000)
        record["updated_at"] = old
        record["terminal"]["result"]["results"][0]["tool_trace"] = [{"tool": "terminal"}]
        records[f"big{i}"] = record
    _seed(records)
    path = store.registry_path()
    for _ in range(2):
        assert store.admission_refusal() is None
    for delegation_id, stub in _load()["records"].items():
        full = sidecars.read_offloaded_record(path, stub)
        assert full is not None, delegation_id
        assert full["terminal"]["result"]["results"][0]["tool_trace"] == [{"tool": "terminal"}], delegation_id
        assert full["outbox"][0]["payload"]["summary"] == "short", delegation_id


def test_pruned_offloaded_record_removes_its_sidecar():
    _seed({"big": _big_done_record("big")})
    store.persist_dispatch(delegation_id="n0", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    path = store.registry_path()
    assert (sidecars.sidecar_dir(path) / "big.json").exists()
    store.persist_dispatch(delegation_id="n1", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time(), max_records=1)
    assert "big" not in _load()["records"]
    assert not (sidecars.sidecar_dir(path) / "big.json").exists()


def test_failed_registry_write_keeps_the_pruned_records_sidecar(monkeypatch):
    """Prism de9f5c835503: prune unlinked the sidecar before the registry write committed. A write
    that raises leaves the on-disk registry pointing at a sidecar that no longer exists."""
    _seed({"big": _big_done_record("big")})
    store.persist_dispatch(delegation_id="n0", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    path = store.registry_path()
    sidecar = sidecars.sidecar_dir(path) / "big.json"
    assert sidecar.exists()
    # Age the stub past retention so the next prune drops it.
    with store.locked_registry() as registry:
        registry["records"]["big"]["updated_at"] = time.time() - store.TERMINAL_RETENTION_SECONDS - 60

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    real_write = store._write
    monkeypatch.setattr(store, "_write", boom)
    _, why = store.persist_dispatch(delegation_id="n1", durable_spec=_spec(), boot_id="100:1.0",
                                    dispatched_at=time.time())
    assert why == "registry_error"
    monkeypatch.setattr(store, "_write", real_write)
    store._REGISTRY_CACHE.clear()
    assert sidecar.exists(), "sidecar deleted although the registry write failed"
    registry = store.read_registry()
    assert "big" in registry["records"]
    full = store.canonical_terminal(registry, "big", path=path)["execution_result"]
    assert full["summary"] == "x" * (BIG_BYTES // 3)


def test_pruned_sidecar_is_removed_once_the_write_commits():
    _seed({"big": _big_done_record("big")})
    store.persist_dispatch(delegation_id="n0", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    path = store.registry_path()
    with store.locked_registry() as registry:
        registry["records"]["big"]["updated_at"] = time.time() - store.TERMINAL_RETENTION_SECONDS - 60
    store.persist_dispatch(delegation_id="n1", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    assert "big" not in _load()["records"]
    assert not (sidecars.sidecar_dir(path) / "big.json").exists()


def test_same_id_replacement_keeps_its_sidecar_after_the_queued_unlink():
    """Prism c41dd8d3a75b: one transaction prunes an expired offloaded ``big`` and offloads a new
    ``big`` to the same ``big.json``; the queued unlink must not delete the committed sidecar."""
    _seed({"big": _big_done_record("big")})
    store.persist_dispatch(delegation_id="n0", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    path = store.registry_path()
    with store.locked_registry() as registry:
        registry["records"]["big"]["updated_at"] = time.time() - store.TERMINAL_RETENTION_SECONDS - 60
    replacement = _big_done_record("big", size=300_000)
    text = "y" * 120_000
    replacement["terminal"]["result"]["summary"] = text
    with store.locked_registry(path=path) as registry:
        store._prune(registry, time.time(), path)
        assert "big" not in registry["records"]
        registry["records"]["big"] = replacement
        assert store._offload_oversized(registry, path) == 1
    store._REGISTRY_CACHE.clear()
    stub = _load()["records"]["big"]
    assert (path.parent / stub["offloaded"]["sidecar"]).exists(), "replacement sidecar deleted"
    full = store.canonical_terminal(store.read_registry(), "big", path=path)["execution_result"]
    assert full is not None and full["summary"] == text


def test_offloaded_lone_surrogate_result_reads_back_in_full():
    """Prism: the sidecar was encoded with surrogatepass (not UTF-8) and read back with a strict
    decode, so a lone surrogate made the full body unreadable after the record was stubbed. The
    registry write itself refuses a lone surrogate (strict checksum), so this drives the offload
    pass directly on the in-memory registry it receives."""
    _seed({})
    path = store.registry_path()
    record = _big_done_record("big", size=3000)
    text = "\ud800" + "x" * 40000
    record["terminal"]["result"]["summary"] = text
    registry = {"schema_version": 1, "updated_at": time.time(), "records": {"big": record}}
    assert store._offload_oversized(registry, path) == 1
    stub = registry["records"]["big"]
    raw = (path.parent / stub["offloaded"]["sidecar"]).read_bytes()
    assert raw.isascii()
    full = sidecars.read_offloaded_record(path, stub)
    assert full is not None, "sidecar unreadable"
    assert full["terminal"]["result"]["summary"] == text


def test_sidecar_dir_creation_not_durable_offloads_nothing(monkeypatch):
    """Prism: the first mkdir of <registry>.sidecars/ must be durable in the registry's parent
    before any stub replaces a full record."""
    _seed({"big": _big_done_record("big")})
    path = store.registry_path()
    assert store._backup_before_first_compaction(path)  # the backup is not under test here
    real = sidecars.fsync_directory

    def parent_fsync_fails_once_sidecars_exist(directory):
        if Path(directory) == path.parent and sidecars.sidecar_dir(path).exists():
            return False
        return real(directory)

    monkeypatch.setattr(sidecars, "fsync_directory", parent_fsync_fails_once_sidecars_exist)
    store.persist_dispatch(delegation_id="n0", durable_spec=_spec(), boot_id="100:1.0",
                           dispatched_at=time.time())
    monkeypatch.setattr(sidecars, "fsync_directory", real)
    stub = _load()["records"]["big"]
    assert "offloaded" not in stub, "record stubbed although the sidecar dir is not durable"
    assert stub["terminal"]["result"]["summary"] == "x" * (BIG_BYTES // 3)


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
        # Never shrunk (below): 9 MB of full records stay in the file the admissions read.
        settled["source"].update(shared_context="x" * 40_000, pad=[0] * 2_000)
        padding[f"done{i}"] = settled
    monkeypatch.setattr(store, "SHRINK_REGISTRY_BYTES", 1 << 40)
    monkeypatch.setattr(store, "OFFLOAD_RECORD_BYTES", 1 << 40)
    _seed(padding)
    assert store.registry_path().stat().st_size > 8_500_000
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

    monkeypatch.setattr(store.hashlib, "sha256", Recording)
    assert store._record_checksum(record) == expected
    assert max(sizes) < 2048
    # The write path hashes every record too; only the one whole-file content hash may be large.
    sizes.clear()
    _seed({f"done{i}": _big_done_record(f"done{i}", size=30_000) for i in range(20)})
    assert sum(size >= 2048 for size in sizes) <= 2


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
