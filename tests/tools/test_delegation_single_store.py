"""The background units of a profile are rows, and nothing writes ``async-delegations.json`` (ontology D3, slice D3-20).

A JSON file here is one from before: of a profile that had no rows yet, or of a process of older code that still runs.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from tests.tools import test_async_delegation_result_never_lost as never_lost
from tests.tools import test_delegate_background_admission as admission
from tests.tools import test_delegation_unit_worker as worker_tests
from tests.tools._delegation_rows import put_record, sql, stored
from tests.tools.test_async_delegation_lock_contention import _big_done_record
from tests.tools.test_delegation_unit_worker import _spec
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools.delegation_store import held, spill, units

home, completions = worker_tests.home, never_lost.completions
DAY = 24 * 60 * 60


def _records(home):
    return stored(home)["records"]


def _persist(home, did, **execution):
    spec = _spec(home)
    spec["execution"].update(execution)
    return store.persist_dispatch(delegation_id=did, durable_spec=spec, boot_id="100:1.0", dispatched_at=time.time())


def _dispatch(home, did, **execution):
    record, why = _persist(home, did, **execution)
    assert why is None
    return record["attempt"]["attempt_id"]


def _finish(did, attempt):
    return store.append_terminal(did, attempt, {"status": "completed", "summary": did}, "completed", queued_boot_id=None)


def _delivered(did):
    store.acknowledge(f"{did}:terminal:g0", outcome="delivered")


def _claimed(boot="200:2.0"):
    return [event["delegation_id"] for event in store.enqueue_pending_outbox(current_boot_id=boot)]


def _rerun():
    claimed, _ = store.claim_recoveries(current_boot_id="200:2.0", resume_enabled=True, owner_alive=lambda _boot: False)
    return [record["delegation_id"] for record in claimed]


def _drain(home):
    out = {"queued": 0}
    akb._deliver_spilled(home, "200:2.0", out)
    return out["queued"]


def _load(home):
    with store.locked_registry(home, write=False) as registry:
        return registry


def _json(home):
    return store.registry_path(home)


def _json_files(home):
    return sorted(path.name for path in (home / "state").glob("async-delegations.json*") if path.is_file())


def _revision(home):
    return dict(zip(("id", "rev"), sql("SELECT store_id, rev FROM delegation_units_meta", home=home)[0]))


def _older_code_writes(home, records, stamp=None):
    """The whole registry as code from before this slice writes it; ``stamp``: of the rows it was made from."""
    for record in records.values():
        record["integrity"] = store._record_checksum(record)
    _json(home).parent.mkdir(parents=True, exist_ok=True)
    _json(home).write_text(json.dumps({"schema_version": 1, "updated_at": time.time(), "records": records,
                                       **({units.STAMP: stamp} if stamp else {})}), encoding="utf-8")


# The rows are the only store ─────

def test_the_life_of_a_unit_writes_no_json_file_and_delivers_it_once(home):
    finished, lost = _dispatch(home, "finished", runtime="in_process"), _dispatch(home, "lost", runtime="in_process")
    for did, attempt in (("finished", finished), ("lost", lost)):
        assert store.mark_submitted(did, attempt)
    assert _finish("finished", finished)
    assert _rerun() == ["lost"], "the restart runs the unfinished unit again"
    again = _records(home)["lost"]["attempt"]["attempt_id"]
    assert again != lost and store.append_terminal("lost", lost, {"status": "completed", "summary": "x"}, "completed") is None
    assert _finish("lost", again)
    events = store.enqueue_pending_outbox(current_boot_id="200:2.0")
    assert sorted(e["delegation_id"] for e in events if e["type"] == "async_delegation") == ["finished", "lost"]
    for event in events:
        store.acknowledge(event["event_id"], outcome="delivered")
    assert _claimed() == [] == _claimed(boot="300:3.0")
    assert _json_files(home) == [] and {r["state"] for r in _records(home).values()} == {"done"}


def test_one_state_change_writes_one_row(home):
    attempts = {did: _dispatch(home, did) for did in ("a", "b", "c")}
    before = dict(sql("SELECT delegation_id, rev FROM delegation_units"))
    assert store.mark_submitted("b", attempts["b"])
    after = dict(sql("SELECT delegation_id, rev FROM delegation_units"))
    assert {did for did in after if after[did] != before[did]} == {"b"}
    _finish("b", attempts["b"])
    assert sql("SELECT state, attempt_id, generation, owner_boot_id, outbox_event_id, delivery_state"
               " FROM delegation_units WHERE delegation_id = 'b'") == [
        ("done", attempts["b"], 0, "100:1.0", "b:terminal:g0", "pending")]
    with store.locked_registry() as registry:
        del registry["records"]["a"]
    assert list(_records(home)) == ["b", "c"]


def test_a_profile_has_its_own_rows(home):
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0", dispatched_at=time.time(),
                           profile_home=other)
    assert list(_records(other)) == ["b"] and not (home / "state" / "delegation_units.db").exists()
    assert (other / "state" / "delegation_units.db").stat().st_mode & 0o777 == 0o600


def test_a_cancel_and_an_adoption_find_the_unit(home):
    _dispatch(home, "a")
    looked = []
    store.claim_detached_adoptions(current_boot_id="9:1.0", stand_down_unknown=lambda at: looked.append(at) or [])
    assert looked == [home.resolve()]
    assert store.cancel_matching(all_active=True, include_kanban=True, reason="stop") == 1
    assert _records(home)["a"]["state"] == "cancelled" and _json_files(home) == []


def test_a_dropped_unit_leaves_its_row_for_thirty_days(home, monkeypatch):
    assert _finish("a", _dispatch(home, "a", runtime="in_process"))
    _delivered("a")
    now = [time.time() + 8 * DAY]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    _dispatch(home, "b", runtime="in_process")
    assert list(_records(home)) == ["b"], "the registry keeps its 7 days"
    ((did, body),) = sql("SELECT delegation_id, body FROM delegation_units_pruned")
    assert did == "a" and json.loads(body)["outbox"][0]["state"] == "delivered"
    assert _claimed() == [] and _rerun() == ["b"], "it is not read back"
    now[0] += 23 * DAY
    _dispatch(home, "c")
    assert "a" not in dict(sql("SELECT delegation_id, updated_at FROM delegation_units_pruned"))


def test_what_the_registry_says_beside_its_records_is_kept(home):
    _dispatch(home, "a")
    with store.locked_registry() as registry:
        registry["operator_note"] = "kept"
    _dispatch(home, "b")
    units._CACHE.clear()
    assert _load(home)["operator_note"] == "kept"


def test_the_switch_that_is_gone_is_refused_nothing_and_said(home, caplog):
    from hermes_cli.record_switch import _parse
    for value, lines in (("on", 0), ("off", 1)):
        caplog.clear()
        assert "delegation_units" not in _parse({"delegation_units": value})
        assert caplog.text.count("records.delegation_units") == lines


# The import ─────

def _an_old_profile(home):
    """More records than the cap: expired, oversized, running, offloaded, damaged and not even an object."""
    old = time.time() - 40 * DAY
    records = {f"old{i}": {**_big_done_record(f"old{i}", 300), "created_at": old, "updated_at": old}
               for i in range(store.MAX_REGISTRY_RECORDS)}
    records["big"] = _big_done_record("big", 90_000)
    records["odd"] = {**_big_done_record("odd", 300), "note": "\u00e9 \x00 \U0001f600", "wide": 2 ** 100, "one": 1, "yes": True}
    records["running"] = {**_big_done_record("running", 300), "state": "running", "terminal": None, "outbox": []}
    stub, full = _offloaded(home, "stub")
    records["stub"] = stub
    _older_code_writes(home, records)
    raw = json.loads(_json(home).read_text(encoding="utf-8"))
    raw["records"]["damaged"] = {**raw["records"]["old0"], "state": "running"}
    raw["records"]["text"] = "not a record"
    _json(home).write_text(json.dumps(raw), encoding="utf-8")
    return raw["records"], full


def _offloaded(home, did):
    """A settled record as older code left it: its body in a side file, a stub in the registry. (stub, full record)"""
    import hashlib

    from tools.delegation_store import sidecars
    full = _big_done_record(did, 600_000)
    full["integrity"] = store._record_checksum(full)
    body = json.dumps(full, separators=(",", ":"), sort_keys=True).encode()
    target = sidecars.sidecar_path(_json(home), did)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    stub = json.loads(body)
    stub["terminal"]["result"] = {"summary": "x" * 300 + "... [199700 chars offloaded]"}
    stub["source"]["tasks"][0].pop("materialized_prefill_messages")
    stub["offloaded"] = {"sidecar": f"{target.parent.name}/{target.name}", "sha256": hashlib.sha256(body).hexdigest(),
                         "bytes": len(body)}
    return stub, full


def test_an_old_profile_is_imported_whole_and_its_files_stay(home, caplog):
    records, full = _an_old_profile(home)
    before = _json(home).read_bytes()
    with store.locked_registry(home, write=False, snapshot=True) as registry:
        assert registry["records"] == records
    assert not (home / "state" / "delegation_units.db").exists(), "a reader without the lock writes nothing"
    with caplog.at_level("INFO"):
        for _ in range(2):
            registry = _load(home)
            assert registry["records"] == records and set(registry["_invalid_record_ids"]) == {"damaged", "text"}
            units._CACHE.clear()  # another process: from the rows alone
    assert caplog.text.count("delegation_units_imported") == 1
    assert list(_records(home)) == list(records) and _records(home) == records
    (retired,) = _json_files(home)
    assert re.fullmatch(r"async-delegations\.json\.imported-\d{8}T\d{6}Z", retired)
    assert (home / "state" / retired).read_bytes() == before
    (side_file,) = (home / "state" / "async-delegations.json.sidecars").iterdir()

    def result():
        return store.canonical_terminal(_load(home), "stub", path=_json(home))["execution_result"]
    assert result() == full["terminal"]["result"]
    side_file.unlink()
    assert result() == full["terminal"]["result"], "a large result outlives its side file"


_KILLED_BEFORE_THE_RENAME = """
import os
from tools import async_delegation_store as store
from tools.delegation_store import units
units._retire = lambda path: os._exit(9)
store.locked_registry(write=False).__enter__()
"""


def test_a_file_whose_import_was_cut_before_the_rename_is_not_imported_again(home):
    attempt = _dispatch(home, "a")
    records = _records(home)
    (home / "state" / "delegation_units.db").unlink()
    _older_code_writes(home, records)
    root = Path(store.__file__).resolve().parents[1]
    killed = subprocess.run([sys.executable, "-c", _KILLED_BEFORE_THE_RENAME], cwd=root, timeout=120,
                            env={**os.environ, "PYTHONPATH": str(root)}, stdin=subprocess.DEVNULL)
    assert killed.returncode == 9 and _json(home).exists() and _records(home) == records
    assert _finish("a", attempt) and _claimed() == ["a"], "the rows went on from the file"
    assert _records(home)["a"]["state"] == "done" and not _json(home).exists()


def test_a_file_that_cannot_be_renamed_never_takes_the_rows_back(home, monkeypatch, caplog):
    attempt = _dispatch(home, "a")
    _older_code_writes(home, _records(home), _revision(home))
    real = os.replace

    def refused(source, target, **kwargs):
        if "async-delegations.json.imported" in str(target):
            raise PermissionError(13, "Permission denied")
        return real(source, target, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(units.os, "replace", refused)
        assert _finish("a", attempt)
        units._CACHE.clear()
        for snapshot in (True, False):
            with store.locked_registry(write=False, snapshot=snapshot) as registry:
                assert registry["records"]["a"]["state"] == "done"
    assert "delegation_units_file_not_renamed" in caplog.text and _json(home).exists()
    assert _load(home)["records"]["a"]["state"] == "done" and not _json(home).exists()


def test_a_failed_import_leaves_the_file_and_no_row(home, monkeypatch):
    attempt = _dispatch(home, "a")
    records = _records(home)
    (home / "state" / "delegation_units.db").unlink()
    _older_code_writes(home, records)
    before = _json(home).read_bytes()

    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    with monkeypatch.context() as patch:
        patch.setattr(units, "_keep_body", full)
        with pytest.raises(store.RegistryError):
            _load(home)
    assert _json_files(home) == ["async-delegations.json"] and _json(home).read_bytes() == before and _records(home) == {}
    assert _finish("a", attempt) and _claimed() == ["a"]


def test_two_retired_files_of_one_second_keep_their_names(home, monkeypatch):
    monkeypatch.setattr(units.time, "strftime", lambda *_args: "20270101T000000Z")
    _dispatch(home, "a")
    for _ in range(2):
        _older_code_writes(home, _records(home), _revision(home))
        _load(home)
    assert _json_files(home) == ["async-delegations.json.imported-20270101T000000Z",
                                 "async-delegations.json.imported-20270101T000000Z.1"]


@pytest.mark.parametrize("damage", ["{ not json", '{"schema_version": 999, "records": {}}'])
def test_an_unreadable_file_is_refused_and_stays(home, damage):
    _json(home).parent.mkdir(parents=True, exist_ok=True)
    _json(home).write_text(damage, encoding="utf-8")
    assert _persist(home, "a") == (None, "registry_error")
    assert _json(home).read_text(encoding="utf-8") == damage


def test_a_result_waiting_outside_the_registry_is_delivered_after_the_import(home, completions, monkeypatch):
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    attempt = _dispatch(home, "a")
    never_lost._spill("a", attempt, monkeypatch)
    records = _records(home)
    (home / "state" / "delegation_units.db").unlink()
    _older_code_writes(home, records)
    for _ in range(2):
        _drain(home)
    assert completions.get_nowait()["summary"] == "finished"
    assert completions.empty() and never_lost._undelivered() == [] and _records(home)["a"]["state"] == "done"


# A process of older code, still running, writes a JSON file beside the rows ─────

def test_what_an_older_process_changed_and_dropped_is_taken(home):
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("ran", "pruned", "same")}
    assert _finish("pruned", attempts["pruned"])
    records, stamp = _records(home), _revision(home)
    del records["pruned"]
    records["ran"].update(state="cancelled")
    records["new"] = {**_records(home)["same"], "delegation_id": "new"}
    _older_code_writes(home, records, stamp)
    with store.locked_registry(write=False, snapshot=True) as registry:
        assert registry["records"] == records
    assert _claimed() == [] and _rerun() == ["same", "new"]
    assert _records(home)["ran"]["state"] == "cancelled" and "pruned" not in _records(home) and not _json(home).exists()


def test_an_older_copy_of_the_file_replaces_no_newer_row(home):
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("pending", "delivered", "running", "ended")}
    copy, stamp = _records(home), _revision(home)
    attempts["later"] = _dispatch(home, "later", runtime="in_process")
    for did in ("pending", "delivered", "later"):
        assert _finish(did, attempts[did])
    _delivered("delivered")
    copy["ended"].update(state="cancelled")  # an end that only the file has counts
    _older_code_writes(home, copy, stamp)
    assert sorted(_claimed()) == ["later", "pending"] and _rerun() == ["running"]
    records = _records(home)
    assert set(records) == set(attempts) and records["ended"]["state"] == "cancelled"
    assert records["delivered"]["outbox"][0]["state"] == "delivered"


def test_a_file_started_anew_takes_back_the_unfinished_units(home):
    attempts = {did: _dispatch(home, did) for did in ("running", "undelivered", "settled", "new")}
    for did in ("undelivered", "settled"):
        assert _finish(did, attempts[did])
    _delivered("settled")
    new = _records(home)["new"]
    with store.locked_registry() as registry:
        del registry["records"]["new"]
    _older_code_writes(home, {"new": new}, {"id": _revision(home)["id"], "rev": 0})
    with store.locked_registry(write=False, snapshot=True) as registry:
        assert set(registry["records"]) == {"running", "undelivered", "new"}
    assert set(_load(home)["records"]) == {"running", "undelivered", "new"} and _claimed() == ["undelivered"]


@pytest.mark.parametrize("newer", ["row", "file"])
def test_the_end_of_an_older_attempt_does_not_replace_a_newer_one(home, newer):
    _dispatch(home, "a", runtime="in_process")
    copy, stamp = _records(home), _revision(home)
    if newer == "row":
        assert _rerun() == ["a"]
    else:
        _dispatch(home, "b")  # the copy is older now
        copy["a"]["attempt"]["generation"] = 1
    copy["a"]["state"] = "cancelled"
    _older_code_writes(home, copy, stamp)
    record = _load(home)["records"]["a"]
    assert (record["attempt"]["generation"], record["state"]) == (1, "running" if newer == "row" else "cancelled")


def test_a_young_unit_comes_back_at_the_cap_and_the_next_dispatch_is_refused(home, monkeypatch):
    monkeypatch.setattr(store, "MAX_REGISTRY_RECORDS", 3)
    attempt = _dispatch(home, "a")
    others = {did: {**_records(home)["a"], "delegation_id": did} for did in ("b", "c", "d")}
    _older_code_writes(home, others, {"id": _revision(home)["id"], "rev": 0})
    assert store.admission_refusal() == "registry_cap" and _persist(home, "e") == (None, "registry_cap")
    assert _records(home)["a"]["state"] == "running" and len(_records(home)) == 4
    assert _finish("a", attempt) and _claimed() == ["a"]


def test_an_unfinished_old_unit_is_set_aside_and_its_late_result_delivered(home, monkeypatch, completions):
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("direct", "spilled", "never")}
    never_lost._spill("spilled", attempts["spilled"], monkeypatch)
    start = time.time()
    now = [start + 8 * DAY]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    _older_code_writes(home, {}, {"id": _revision(home)["id"], "rev": 0})
    assert _rerun() == []
    assert _finish("direct", attempts["direct"]) and "direct" in _claimed()
    _drain(home)
    assert completions.get_nowait()["delegation_id"] == "spilled" and never_lost._unclaimed() == []
    assert _records(home)["never"]["state"] == store.SET_ASIDE
    now[0] = start + 31 * DAY
    _dispatch(home, "later")
    assert "never" not in _records(home), "the 30-day limit still holds"


@pytest.mark.parametrize("newer_file", [True, False], ids=["current file", "older file"])
def test_a_damaged_record_of_the_file_replaces_no_intact_row(home, newer_file):
    """Prism 9f64ad9dfc30, 3a9adaa457da and 81de66936e96 on hermes-agent 1810."""
    attempt = _dispatch(home, "a")
    intact, stamp = _records(home)["a"], _revision(home)
    if not newer_file:
        _dispatch(home, "b")
    _older_code_writes(home, {**_records(home)}, stamp)
    raw = json.loads(_json(home).read_text(encoding="utf-8"))
    raw["records"]["a"]["state"] = "done"  # its checksum is stale
    _json(home).write_text(json.dumps(raw), encoding="utf-8")
    for snapshot in (True, False):
        with store.locked_registry(write=False, snapshot=snapshot) as registry:
            assert registry["records"]["a"] == intact and "_invalid_record_ids" not in registry
    assert _finish("a", attempt)


def test_an_imported_database_never_takes_the_store_id_of_the_file(home):
    """Prism d3ab287382c5 and dcf9ad430ca2 on hermes-agent 1810: a cached revision would be met again."""
    _dispatch(home, "a")
    records, stamp = _records(home), _revision(home)
    (home / "state" / "delegation_units.db").unlink()
    records["a"]["attempt"]["last_error"] = "another"
    _older_code_writes(home, records, stamp)
    assert _load(home)["records"]["a"]["attempt"]["last_error"] == "another"
    assert _revision(home)["id"] != stamp["id"] and _revision(home)["rev"] > stamp["rev"]


def _refused_by_an_unstamped_file(home, monkeypatch):
    """Units ``a`` and ``b`` are only rows, ``new`` only in a file of code from before the rows; both results wait."""
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempts = {did: _dispatch(home, did) for did in ("a", "b", "new")}
    new = _records(home)["new"]
    with store.locked_registry() as registry:
        del registry["records"]["new"]
    _older_code_writes(home, {"new": new})
    for did in ("a", "b"):
        with pytest.raises(spill.ResultSpilled):
            _finish(did, attempts[did])


@pytest.mark.parametrize("way_out", ["the JSON file", "the database"])
def test_an_unstamped_file_beside_rows_is_refused_and_both_ways_out_deliver(home, completions, monkeypatch, way_out):
    _refused_by_an_unstamped_file(home, monkeypatch)
    before = sql("SELECT * FROM delegation_units ORDER BY seq"), _json(home).read_bytes()
    assert _persist(home, "c") == (None, "registry_error")
    assert _drain(home) == 0 and len(never_lost._undelivered()) == 2
    assert (sql("SELECT * FROM delegation_units ORDER BY seq"), _json(home).read_bytes()) == before
    path = _json(home) if "JSON" in way_out else home / "state" / "delegation_units.db"
    path.rename(path.with_suffix(".moved"))
    assert _drain(home) == 2 and never_lost._undelivered() == [] == never_lost._unclaimed()
    assert {completions.get_nowait()["summary"] for _ in "ab"} == {"a", "b"}
    assert ("new" in _records(home)) is (way_out == "the database")


@pytest.mark.parametrize("ending", ["cancelled", "acknowledged"])
def test_a_held_result_is_not_delivered_once_its_unit_was_finished_with(home, completions, monkeypatch, ending):
    """The waiting file has the unit's record from the time of the refusal; the repaired registry then had the unit."""
    _refused_by_an_unstamped_file(home, monkeypatch)
    assert _drain(home) == 0
    waiting = {path: path.read_text(encoding="utf-8") for path in never_lost._undelivered()}
    assert len(waiting) == 2 and all('"running"' in text for text in waiting.values()), "with the unit's record"
    _json(home).unlink()
    if ending == "cancelled":
        assert store.cancel_matching(all_active=True, include_kanban=True) == 2
    else:
        for did in ("a", "b"):
            assert _finish(did, _records(home)[did]["attempt"]["attempt_id"])
            _delivered(did)
        for path, text in waiting.items():  # as when the process was killed before it removed them
            path.write_text(text, encoding="utf-8")
    assert store.admission_refusal(max_records=1) is None and _records(home) == {}
    assert _drain(home) == 0 and completions.empty() and _claimed() == [] and _records(home) == {}
    assert never_lost._undelivered() == [] and len(never_lost._unclaimed()) == 2


def test_a_refusal_says_how_many_results_it_holds_and_why(home, monkeypatch, caplog):
    _refused_by_an_unstamped_file(home, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(held.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(held, "_reported", {})
    for passed in (0.0, 5.0, held.REPEAT_SECONDS):
        now[0] += passed
        _drain(home)
    lines = [r for r in caplog.records if "async_delegation_results_held" in r.message]
    assert [r.levelname for r in lines] == ["ERROR"] * 2, "at once, and again after REPEAT_SECONDS"
    assert "count=2" in lines[0].message and "refused" in lines[0].message and "rows_revision" in lines[0].message
    dt, seen = admission._seams(monkeypatch)
    admission.set_session_vars(platform="discord", chat_id="c", session_key="agent:main:discord:c",
                               session_id="parent-sess", async_delivery=True)
    out, _ = admission._delegate(dt, admission._parent())
    assert (out["status"], out["reason"]) == ("rejected", "registry_error") and seen["built"] == []


# A database that cannot be read or written ─────

def _damage(home):
    for name in ("delegation_units.db-wal", "delegation_units.db-shm"):
        (home / "state" / name).unlink(missing_ok=True)
    (home / "state" / "delegation_units.db").write_bytes(b"this is not a database" * 400)


def test_an_unreadable_database_is_a_registry_error_and_drops_no_result(home, completions, monkeypatch):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _dispatch(home, "a")
    good = (home / "state" / "delegation_units.db").read_bytes()
    _damage(home)
    for read in (store.read_registry, lambda: store.locked_registry().__enter__(),
                 lambda: store.locked_registry(write=False, snapshot=True).__enter__()):
        with pytest.raises(store.RegistryError):
            read()
    assert store.admission_refusal() == "registry_error"
    assert _persist(home, "b") == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        _finish("a", attempt)
    assert _drain(home) == 0
    assert len(never_lost._undelivered()) == 1 and never_lost._unclaimed() == [], "kept for the next tick"
    (home / "state" / "delegation_units.db").write_bytes(good)
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a" and never_lost._undelivered() == []


def test_a_row_that_went_missing_is_noticed_by_a_process_that_has_read_it(home):
    assert _finish("a", _dispatch(home, "a"))
    store.read_registry()
    sql("DELETE FROM delegation_units")
    assert store.admission_refusal() == "registry_error"


def test_a_write_the_disk_refuses_changes_nothing_and_keeps_the_result(home, monkeypatch, completions):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _dispatch(home, "a")
    before, real = sql("SELECT * FROM delegation_units"), units.open_db

    def full(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
        return conn
    with monkeypatch.context() as patch:
        patch.setattr(units, "open_db", full)
        with pytest.raises(spill.ResultSpilled):
            store.append_terminal("a", attempt, {"status": "completed", "summary": "x" * 200_000}, "completed")
    assert sql("SELECT * FROM delegation_units") == before
    assert _drain(home) == 1 and completions.get_nowait()["delegation_id"] == "a"


@contextmanager
def _locked_database(home, how):
    with closing(sqlite3.connect(home / "state" / "delegation_units.db", isolation_level=None)) as conn:
        if how == "exclusive":
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")  # keeps readers out of a WAL database, BEGIN EXCLUSIVE of any other
        conn.execute("BEGIN EXCLUSIVE" if how == "exclusive" else "BEGIN IMMEDIATE")
        conn.execute("UPDATE delegation_units_meta SET rev = rev")
        yield
        conn.execute("ROLLBACK")


@pytest.mark.parametrize("how", ["write", "exclusive"])
def test_a_locked_database_is_a_busy_registry(home, monkeypatch, completions, how):
    """Something that is no registry writer (a backup, a person's shell) holds the database."""
    monkeypatch.setattr(units, "LOCKED_WAIT_MS", 50)
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _dispatch(home, "a")
    with _locked_database(home, how):
        if how == "write":
            assert list(store.read_registry()["records"]) == ["a"], "a reader does not wait for a writer"
        with pytest.raises(TimeoutError):
            with store.locked_registry():
                pass
        with pytest.raises(spill.ResultSpilled):
            _finish("a", attempt)
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a"


def test_a_change_made_without_the_lock_is_not_overwritten(home):
    _dispatch(home, "a")
    with pytest.raises(store.RegistryError, match="without the registry lock"):
        with store.locked_registry() as registry:
            other = _records(home)["a"]
            other["attempt"]["last_error"] = "by hand"
            put_record("a", other)
            registry["records"]["a"]["updated_at"] += 1
    assert _records(home)["a"] == other


_DAMAGE = {
    "delegation_units_meta": {
        "head": ["[1]", "5", "null", "{", "", b"\xff\x00", "[" * 200_000],
        "rev": ["abc", "", 1.5, -1, 2 ** 63 - 1, b"\xff"], "store_id": [b"\xff"], "units": ["x", 0, 7],
        None: ["DELETE FROM delegation_units_meta"]},
    "delegation_units": {
        "body": ["{", "", "[1]", "null", "5", "{}", '"text"', b"\xff\x00", 5, "[" * 200_000,
                 '{"delegation_id": "a", "state": "running"}', '{"delegation_id": "a", "state": 5, "outbox": 5}'],
        "delegation_id": ["zzz", b"\xff"], "sha256": ["", b"\xff"], "in_file": [7, "x"],
        None: ["DELETE FROM delegation_units WHERE delegation_id = 'a'",
               "UPDATE delegation_units SET body = json_set(body, '$.state', 'nonsense')",
               "ALTER TABLE delegation_units RENAME COLUMN rev TO revision"]},
}


@pytest.mark.parametrize("table, column, value", [
    pytest.param(table, column, value, id=f"{table[17:] or 'row'}-{column}-{i}")
    for table, columns in _DAMAGE.items() for column, values in columns.items() for i, value in enumerate(values)])
def test_a_malformed_row_refuses_all_work_and_costs_no_result(home, completions, monkeypatch, table, column, value):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _dispatch(home, "a")
    good = home / "good.db"
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, closing(sqlite3.connect(good)) as copy:
        conn.backup(copy)
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        if column is None:
            conn.execute(value)
        else:
            conn.execute(f"UPDATE {table} SET {column} = ?", (value,))
    units._CACHE.clear()  # as another process
    assert _persist(home, "b") == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        _finish("a", attempt)
    for _ in range(2):
        assert _drain(home) == 0
        assert never_lost._unclaimed() == [] and len(never_lost._undelivered()) == 1
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, closing(sqlite3.connect(good)) as copy:
        copy.backup(conn)
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a" and completions.empty()


@pytest.mark.parametrize("newer", ["PRAGMA user_version = 999",
                                   "UPDATE delegation_units_meta SET head = json_set(head, '$.schema_version', 999)"])
def test_a_database_of_newer_code_is_left_alone(home, monkeypatch, newer):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _dispatch(home, "a")
    sql(newer)
    units._CACHE.clear()
    before = sql("SELECT * FROM delegation_units"), sql("SELECT * FROM delegation_units_meta")
    assert _persist(home, "b") == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        _finish("a", attempt)
    assert (sql("SELECT * FROM delegation_units"), sql("SELECT * FROM delegation_units_meta")) == before


def test_readers_and_writers_of_one_registry_never_see_half_a_write(home):
    """A reader without the lock, while another thread adds pairs of units."""
    stop, torn = threading.Event(), []

    def read():
        while not stop.is_set():
            with store.locked_registry(home, write=False, snapshot=True) as registry:
                if len(registry["records"]) % 2:
                    torn.append(len(registry["records"]))
    reader = threading.Thread(target=read, daemon=True)
    template = {**_big_done_record("x", 300), "state": "running", "terminal": None, "outbox": []}
    reader.start()
    for i in range(30):
        with store.locked_registry(home) as registry:
            for did in (f"p{i}", f"q{i}"):
                registry["records"][did] = {**json.loads(json.dumps(template)), "delegation_id": did}
    stop.set()
    reader.join(10)
    assert torn == [] and len(_records(home)) == 60
