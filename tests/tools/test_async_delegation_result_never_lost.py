"""A finished background unit's result survives a registry lock it cannot take (t_d9505bf9).

2026-12-25 (Studio): two readers finished after 81 and 43 minutes, waited 5 s for async-delegations.lock,
raised TimeoutError and were reported as "unit worker ended without a result"; three dispatches were refused.
The registry was an 8.7 MB file that every state change rewrote under the lock.
"""
from __future__ import annotations

import json
import queue
import threading
import time

import pytest

from agent.subagents import background as ad
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw
from tools.delegation_store import sidecars, spill

from tests.waiting import wait_until
from tests.tools.test_async_delegation_lock_contention import _big_done_record, _hold_lock, _seed
from tests.tools import test_delegation_unit_worker as units
from tests.tools.test_delegation_unit_worker import BOOT, _card, _parent, _record, _spec

home, unit = units.home, units.unit  # the sandboxed profile and a dispatched unit with its claimed card


@pytest.fixture
def short_waits(monkeypatch):
    """One lock wait is 0.2 s here (5 s live); the holders below outlast several of them."""
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)


@pytest.fixture
def completions(monkeypatch):
    from terminal_backends.process_registry import process_registry

    fresh = queue.Queue()
    monkeypatch.setattr(process_registry, "completion_queue", fresh)
    return fresh


def _undelivered():
    return list(store.registry_path().parent.glob("*.undelivered/*.json"))


def test_unit_finishing_behind_a_long_lock_hold_delivers_its_result(unit, short_waits):
    holders = []

    def factory(record, parent):
        def runner():
            holders.append(_hold_lock(1.5))
            return {"status": "completed", "summary": "81 minutes of work"}
        return runner

    assert duw.run(runner_factory=factory, parent_factory=_parent) == 0
    record = _record(unit.did)
    assert record["state"] == "done"
    assert record["outbox"][-1]["payload"]["summary"] == "81 minutes of work"
    assert _undelivered() == []


def test_result_outlives_the_write_budget_and_the_gateway_delivers_it(
        unit, home, short_waits, completions, monkeypatch, capsys):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.5)
    holders = []

    def factory(record, parent):
        def runner():
            holders.append(_hold_lock(2.0))
            return {"status": "completed", "summary": "81 minutes of work"}
        return runner

    assert duw.run(runner_factory=factory, parent_factory=_parent) == 1
    (kept,) = _undelivered()
    assert str(kept) in capsys.readouterr().out
    assert kept.stat().st_mode & 0o777 == 0o600
    assert _card(unit.task_id).status == "done"
    holders[0].join(5)
    assert _record(unit.did)["state"] == "running"

    akb.drain_profile(home, "200:2.0", scan=lambda task_id: [])
    payload = completions.get_nowait()
    assert (payload["delegation_id"], payload["summary"]) == (unit.did, "81 minutes of work")
    assert completions.empty() and _undelivered() == []
    assert _record(unit.did)["state"] == "done"


def _spill(did, attempt, monkeypatch, summary="finished"):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    holder = _hold_lock(0.8)
    with pytest.raises(spill.ResultSpilled):
        store.append_terminal(did, attempt, {"status": "completed", "summary": summary}, "completed")
    holder.join(5)


def test_a_dead_runners_error_never_replaces_its_spilled_result(unit, short_waits, monkeypatch):
    _spill(unit.did, unit.attempt, monkeypatch)
    payload = store.fail_attempt(unit.did, unit.attempt, "unit worker ended without a result", queued_boot_id=None)
    assert (payload["status"], payload["summary"]) == ("completed", "finished")


def test_a_spilled_result_is_redacted(unit, short_waits, monkeypatch):
    secret = "sk-ant-api03-" + "Ab3dEf9hIj" * 9
    _spill(unit.did, unit.attempt, monkeypatch, summary=f"the key is {secret}")
    (kept,) = _undelivered()
    assert secret not in kept.read_text()


def test_restart_never_reruns_a_unit_with_a_spilled_result(home, tmp_path, short_waits, monkeypatch):
    spec = _spec(tmp_path)
    spec["execution"]["runtime"] = "in_process"
    record, _ = store.persist_dispatch(delegation_id="d", durable_spec=spec, boot_id=BOOT, dispatched_at=time.time())
    _spill("d", record["attempt"]["attempt_id"], monkeypatch)
    claimed, _ = store.claim_recoveries(current_boot_id="200:2.0", resume_enabled=True, owner_alive=lambda boot: False)
    assert claimed == []


def test_in_process_unit_releases_its_slot_and_is_delivered_by_the_drain(
        home, tmp_path, short_waits, completions, monkeypatch):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    spec = _spec(tmp_path)
    spec["execution"]["runtime"] = "in_process"
    holders = []

    def runner():
        holders.append(_hold_lock(1.0))
        return {"status": "completed", "summary": "in-process answer"}

    out = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="k", runner=runner,
        durable_spec=spec, current_boot_id=BOOT)
    assert out["status"] == "dispatched", out
    assert wait_until(lambda: not ad.active_count(), timeout=20)
    holders[0].join(5)
    akb.drain_profile(home, BOOT)
    assert completions.get_nowait()["summary"] == "in-process answer"


def test_dispatch_waits_out_a_busy_registry_without_blocking_other_delegation_calls(home, tmp_path, short_waits):
    _seed({})
    holder = _hold_lock(1.5)
    t0 = time.monotonic()
    assert store.admission_refusal() is None
    assert time.monotonic() - t0 > 1.0, "the holder was gone before the admission ran"
    holder.join(5)

    holder = _hold_lock(1.5)
    free = []

    def capacity_probe():
        while holder.is_alive():
            if ad._records_lock.acquire(blocking=False):
                ad._records_lock.release()
                free.append(1)
            holder.join(0.005)

    probe = threading.Thread(target=capacity_probe, daemon=True)
    probe.start()
    out = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="k",
        runner=lambda: {"status": "completed", "summary": "ok"}, durable_spec=_spec(tmp_path), current_boot_id=BOOT)
    probe.join(5)
    assert out["status"] == "dispatched", out
    assert free, "the dispatch kept every other delegation call out while it waited"


def test_dispatch_is_refused_once_its_budget_is_spent(home, tmp_path, short_waits, monkeypatch):
    monkeypatch.setattr(spill, "DISPATCH_BUDGET_SECONDS", 0.5)
    _seed({})
    holder = _hold_lock(2.5)
    out = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="k",
        runner=lambda: {"status": "completed"}, durable_spec=_spec(tmp_path), current_boot_id=BOOT)
    holder.join(5)
    assert (out["status"], out["reason"]) == ("rejected", "registry_busy")
    assert ad.active_count() == 0


def _nine_megabytes():
    records = {}
    for i in range(240):
        records[f"done{i}"] = _big_done_record(f"done{i}", size=30_000)
        records[f"done{i}"]["terminal"]["result"]["results"][0]["tool_trace"] = [{"tool": "terminal"}] * 300
    _seed(records)
    assert store.registry_path().stat().st_size > 9_000_000
    return records


def test_one_append_on_a_nine_megabyte_registry_holds_the_lock_briefly(home, tmp_path, monkeypatch):
    attempts = {}
    _nine_megabytes()
    before = store.registry_path().read_bytes()
    monkeypatch.setattr(store, "shrink_registry", lambda path: 0)
    for i in range(3):
        record, why = store.persist_dispatch(
            delegation_id=f"u{i}", durable_spec=_spec(tmp_path), boot_id=BOOT, dispatched_at=time.time())
        assert why is None
        attempts[f"u{i}"] = record["attempt"]["attempt_id"]
    assert store.registry_path().stat().st_size > len(before) * 0.9
    monkeypatch.undo()
    monkeypatch.setenv("HERMES_HOME", str(home))
    holds = []

    def timing(path, write, started, acquired_at, caller="?"):
        if "append_terminal" in caller:
            holds.append(time.monotonic() - acquired_at)

    monkeypatch.setattr(store, "_log_lock_timing", timing)
    for did, attempt in attempts.items():
        store._REGISTRY_CACHE.clear()  # a unit's process starts cold
        assert store.append_terminal(did, attempt, {"status": "completed", "summary": "x"}, "completed")
    assert len(holds) == 3
    assert min(holds) < 0.2, holds  # the best of three: a loaded host stalls one, not all
    assert store.registry_path().stat().st_size < store.SHRINK_REGISTRY_BYTES


def test_shrink_keeps_every_body_readable_and_its_identity():
    records = _nine_megabytes()
    path = store.registry_path()
    assert store.shrink_registry(path) == len(records)
    store._REGISTRY_CACHE.clear()
    registry = store.read_registry()
    for did, original in records.items():
        full = store.canonical_terminal(registry, did, path=path)["execution_result"]
        assert full == original["terminal"]["result"]
    assert store.shrink_registry(path) == 0


def test_shrink_leaves_a_record_that_changed_meanwhile_alone(monkeypatch):
    _nine_megabytes()
    path = store.registry_path()
    real = store.prepare_sidecar_dir

    def another_process_edits(target):
        monkeypatch.setattr(store, "prepare_sidecar_dir", real)
        with store.locked_registry(path=path) as registry:
            registry["records"]["done0"]["updated_at"] += 1
        return real(target)

    monkeypatch.setattr(store, "prepare_sidecar_dir", another_process_edits)
    assert store.shrink_registry(path) == 239
    record = json.loads(path.read_text())["records"]["done0"]
    assert "offloaded" not in record and len(record["terminal"]["result"]["results"][0]["tool_trace"]) == 300
    assert not list(sidecars.sidecar_dir(path).glob("done0.*"))
