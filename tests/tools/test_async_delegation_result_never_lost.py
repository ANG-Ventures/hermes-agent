"""A finished background unit's result survives a registry lock it cannot take (t_d9505bf9).

2026-12-25 (Studio): two readers finished after 81 and 43 minutes, waited 5 s for async-delegations.lock,
raised TimeoutError and were reported as "unit worker ended without a result"; three dispatches were refused.
The registry was an 8.7 MB file that every state change rewrote under the lock.
"""
from __future__ import annotations

import json
import os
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


def _in_process(did, tmp_path):
    spec = _spec(tmp_path)
    spec["execution"]["runtime"] = "in_process"
    record, why = store.persist_dispatch(delegation_id=did, durable_spec=spec, boot_id=BOOT, dispatched_at=time.time())
    assert why is None
    return record["attempt"]["attempt_id"]


def _edit(did, **fields):
    with store.locked_registry() as registry:
        registry["records"][did].update(fields)


def _drop(did):
    with store.locked_registry() as registry:
        del registry["records"][did]


def _boot_and_drain(home):
    """The next gateway: its recovery scan, then two drain ticks. What the scan re-dispatched."""
    claimed, _ = store.claim_recoveries(current_boot_id="200:2.0", resume_enabled=True, owner_alive=lambda boot: False)
    akb.drain_profile(home, "200:2.0")
    akb.drain_profile(home, "200:2.0")
    return claimed


@pytest.mark.parametrize("contended", [True, False])
def test_a_result_finished_across_a_shutdown_is_delivered_once_not_rerun(
        home, tmp_path, short_waits, completions, monkeypatch, contended):
    attempt = _in_process("d", tmp_path)
    if contended:
        _spill("d", attempt, monkeypatch)
        _edit("d", state="recoverable")
    else:  # shutdown marked the record while the finished unit was on its way to the registry
        _edit("d", state="recoverable")
        assert store.append_terminal("d", attempt, {"status": "completed", "summary": "finished"}, "completed") is None
    assert len(_undelivered()) == 1

    assert _boot_and_drain(home) == []
    assert completions.get_nowait()["summary"] == "finished"
    assert completions.empty() and _undelivered() == []
    assert _record("d")["state"] == "done"


def test_a_file_whose_result_the_registry_already_holds_is_removed_and_not_delivered_again(
        home, tmp_path, completions, monkeypatch):
    attempt = _in_process("d", tmp_path)
    monkeypatch.setattr(spill.Path, "unlink", lambda *a, **k: None)  # killed between the write and the unlink
    assert store.append_terminal("d", attempt, {"status": "completed", "summary": "x"}, "completed")
    monkeypatch.undo()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert len(_undelivered()) == 1
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert _undelivered() == [] and not _unclaimed()


def _unclaimed():
    return sorted(store.registry_path().parent.glob("*.undelivered/unclaimed/*.json"))


def test_fifty_refused_results_stay_on_disk_and_none_is_delivered(home, tmp_path, completions, monkeypatch, caplog):
    def settled(status):
        return lambda did, attempt: store.append_terminal(
            did, attempt, {"status": status, "summary": "another answer"}, status)

    breaks = set()
    refuse = {
        "unknown_record": lambda did, attempt: _drop(did),
        "superseded": store.supersede_attempt,
        "already_cancelled": lambda did, attempt: _edit(did, state="cancelled"),
        "already_done": settled("completed"),
        "already_failed": settled("error"),
        "invalid_record": lambda did, attempt: None,  # its checksum is broken below
        "unreadable": lambda did, attempt: None,
        "ValueError": lambda did, attempt: breaks.add(did),
    }
    kinds = list(refuse)
    folder = spill.spill_path(store.registry_path(), "_").parent
    folder.mkdir(parents=True)
    expected = {}
    for i in range(50):
        kind, did = kinds[i % len(kinds)], f"d{i}"
        attempt = _in_process(did, tmp_path)
        refuse[kind](did, attempt)
        text = json.dumps({"delegation_id": did, "attempt_id": attempt, "status": "completed",
                           "result": {"status": "completed", "summary": f"work {i}"}})
        text = text[:-9] if kind == "unreadable" else text
        spill.spill_path(store.registry_path(), attempt).write_text(text)
        expected[text] = kind
    path = store.registry_path()
    raw = json.loads(path.read_text())
    for i in range(kinds.index("invalid_record"), 50, len(kinds)):
        raw["records"][f"d{i}"]["integrity"] = "0" * 64
    path.write_text(json.dumps(raw))
    real = store._terminal_payload

    def payload(record, *args):
        if record["delegation_id"] in breaks:
            raise ValueError("cannot build an envelope")
        return real(record, *args)

    monkeypatch.setattr(store, "_terminal_payload", payload)
    out = {"queued": 0}
    for _ in range(3):
        akb._deliver_spilled(home, "200:2.0", out)
    kept = {file.read_text(): file for file in _unclaimed()}
    assert set(kept) == set(expected) and len(kept) == 50
    for text, kind in expected.items():
        assert f".{kind}." in kept[text].name
    logged = [r.getMessage() for r in caplog.records if "async_delegation_result_unclaimed " in r.getMessage()]
    assert len(logged) == 50 and all(any(str(file) in line for line in logged) for file in kept.values())
    assert out["queued"] == 0 and completions.empty() and _undelivered() == []


@pytest.mark.parametrize("damage", ["{ not json", '{"schema_version": 999, "records": {}}'])
def test_a_result_that_met_an_unreadable_registry_is_delivered_once_it_reads_again(
        unit, home, completions, capsys, damage):
    good = store.registry_path().read_bytes()

    def factory(record, parent):
        def runner():
            store.registry_path().write_text(damage)
            return {"status": "completed", "summary": "81 minutes of work"}
        return runner

    assert duw.run(runner_factory=factory, parent_factory=_parent) == 1
    (kept,) = _undelivered()
    assert str(kept) in capsys.readouterr().out
    for _ in range(3):
        akb.drain_profile(home, "200:2.0", scan=lambda task_id: [])
    assert _undelivered() == [kept] and _unclaimed() == [] and completions.empty()

    store.registry_path().write_bytes(good)
    for _ in range(2):
        akb.drain_profile(home, "200:2.0", scan=lambda task_id: [])
    assert completions.get_nowait()["summary"] == "81 minutes of work"
    assert completions.empty() and _undelivered() == [] and _unclaimed() == []


def test_a_kept_file_that_cannot_be_deleted_is_still_delivered_once(home, tmp_path, short_waits, completions, monkeypatch):
    _spill("d", _in_process("d", tmp_path), monkeypatch)

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patched:
        patched.setattr(spill.Path, "unlink", refuse)
        for _ in range(2):
            akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["summary"] == "finished"
    assert completions.empty() and _undelivered() == [] and _unclaimed() == []


def test_a_unit_refused_for_moved_code_behind_a_held_lock_ends_its_card(unit, short_waits, monkeypatch, capsys):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    holder = _hold_lock(1.5)
    assert duw.main(code_moved="moved from A to B") == 1
    (kept,) = _undelivered()
    assert str(kept) in capsys.readouterr().out and "moved from A to B" in kept.read_text()
    assert _card(unit.task_id).status == "done"
    holder.join(5)


def test_a_preview_cut_again_keeps_the_count_of_the_original_text():
    once = sidecars.preview("x" * 50_000)
    assert once.endswith("... [49700 chars offloaded]")
    assert sidecars.preview(once) == once
    longer = "x" * 2000 + "... [48000 chars offloaded]"  # a stub from before previews were this short
    assert sidecars.preview(longer) == once


def test_a_text_that_ends_in_a_huge_count_is_cut_like_any_other():
    """``int`` raises over 4,300 digits, and an offload that fails blocks every later admission."""
    text = ("... [" + "9" * 4301 + " chars offloaded]").rjust(33_000, "x")
    assert sidecars.preview(text) == "x" * 300 + "... [32700 chars offloaded]"


def test_a_full_disk_leaves_the_result_for_the_next_tick(home, tmp_path, short_waits, completions, monkeypatch):
    _spill("d", _in_process("d", tmp_path), monkeypatch)
    real = store._write

    def full(path, registry):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write", full)
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert len(_undelivered()) == 1 and not _unclaimed()
    monkeypatch.setattr(store, "_write", real)
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["summary"] == "finished" and _undelivered() == []


def test_unclaimed_results_are_pruned_fourteen_days_after_the_refusal(home):
    folder = spill.spill_path(store.registry_path(), "_").parent
    folder.mkdir(parents=True)
    finished_long_ago = time.time() - 40 * 86400
    for name in ("a", "b"):
        (folder / f"{name}.json").write_text("broken")
        os.utime(folder / f"{name}.json", (finished_long_ago, finished_long_ago))
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    first, second = _unclaimed()
    for file, days in ((first, 13), (second, 15)):
        os.utime(file, (time.time() - days * 86400,) * 2)
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert _unclaimed() == [first]


def test_the_temp_file_of_a_killed_spill_write_is_pruned_after_a_day(home):
    folder = spill.spill_path(store.registry_path(), "_").parent
    folder.mkdir(parents=True)
    fresh, old = folder / ".a_x1y2.tmp", folder / ".b_x1y2.tmp"  # atomic_json_write's names
    for file, hours in ((fresh, 23), (old, 25)):
        file.write_text('{"half')
        os.utime(file, (time.time() - hours * 3600,) * 2)
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert list(folder.glob("*.tmp")) == [fresh]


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


def test_a_restart_reruns_a_unit_whose_kept_file_is_truncated(home, tmp_path, short_waits, monkeypatch):
    _spill("d", _in_process("d", tmp_path), monkeypatch)
    (kept,) = _undelivered()
    kept.write_bytes(kept.read_bytes()[:-9])
    assert [record["delegation_id"] for record in _boot_and_drain(home)] == ["d"]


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
    holder = _hold_lock(4.0)
    assert ad.preflight_admission(max_async_children=3, durable=True)["reason"] == "registry_busy"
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


def test_a_big_registry_does_not_delay_the_kept_file(home, tmp_path):
    """The live 5 s lock wait: the shrink's own wait used to run first, so the file appeared after 10 s."""
    _nine_megabytes()
    attempt = _in_process("d", tmp_path)
    holder = _hold_lock(7.0)
    t0 = time.monotonic()
    finisher = threading.Thread(
        target=store.append_terminal, args=("d", attempt, {"status": "completed", "summary": "x"}, "completed"))
    finisher.start()
    assert wait_until(_undelivered, timeout=2)
    assert time.monotonic() - t0 < 2 and holder.is_alive()
    finisher.join(60)
    assert _record("d")["state"] == "done" and _undelivered() == []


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
