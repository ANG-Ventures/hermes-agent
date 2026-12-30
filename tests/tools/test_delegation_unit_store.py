"""``delegation.unit_store: own``: a kanban unit writes its children to its own file (t_ea359681).

The runner is the real one in its own process, with a real ``AIAgent`` child against a loopback model.

The second half is another store of the units: ``records.delegation_units``, their records as rows.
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
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.inline_tool_executors import _session_search
from persistence import ProfileScope
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.fake_llm_provider import FakeLLMServer, Hang, Text, ToolCall, write_hermes_home
from tests.tools import test_async_delegation_result_never_lost as never_lost
from tests.tools import test_delegate_background_admission as admission
from tests.tools import test_delegation_unit_worker as worker_tests
from tests.tools.test_async_delegation_lock_contention import _big_done_record
from tests.tools.test_delegation_unit_worker import _spec
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw
from tools.delegate_detached import _acquire_session_db
from tools.delegation_store import held, sidecars, spill, units
from tools.delegation_unit_store import open_unit_store, unit_store_dir
from tools.unit_recall import REFUSAL, reading_own_lineage

home, unit = worker_tests.home, worker_tests.unit  # its fixtures

# Prints each message row once the store has acknowledged it, then runs the unit. The shorter write patience only
# shortens the home writes (resume record, ledger mirror) that wait out a held lock.
_UNIT = '''
import sys
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation import messages as m
from tools import delegation_unit_worker as duw
real = m.SQLiteMessageRepository.append_batch
def acked(self, session_id, *args, **kwargs):
    result = real(self, session_id, *args, **kwargs)
    for row_id in [o.id for o in result.outcomes]:
        print("ACK", session_id, row_id, flush=True)
    return result
m.SQLiteMessageRepository.append_batch = acked
StoreHolder._WRITE_PATIENCE_S = 3.0
sys.exit(duw.main())
'''
# The ledger writes (five resume records, one mirror) wait on a patience of their own, 10 s each, which the line above does
# not reach. Only for the test whose home lock is never released: elsewhere such a write must wait out a sibling.
_SHORT_LEDGER_WAIT = '''
from persistence.sqlite.authority import coordination, delegation_mirror
for module in (coordination, delegation_mirror):
    assert module.LEDGER_PATIENCE_S > 1.0
    module.LEDGER_PATIENCE_S = 1.0
'''
_HOLD = '''
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN IMMEDIATE")
print("held", flush=True)
time.sleep(300)
'''


_ALICE_IS_OPERATOR = "group_sessions:\n  recall_scope: sender\n  recall_operators: ['telegram:alice']\n"


def _seed_alice(db):
    """Alice's shared group session, which dispatches the unit, and her own direct messages."""
    db.sessions.create(NewSession(session_id="parent-1", source="telegram", user_id="alice", chat_id="-100", chat_type="group"))
    db.sessions.create(NewSession(session_id="alice-dm", source="telegram", user_id="alice", chat_id="alice", chat_type="dm"))
    db.messages.append_batch("alice-dm", [NewMessage(role="user", content="the zebra password is under the mat")])


def _prepare(home, unit_store, llm):
    write_hermes_home(home, llm.base_url, extra_config=f"{_ALICE_IS_OPERATOR}delegation:\n  unit_store: {unit_store}\n")
    with open_persistence(profile_scope(home=home), eager=True) as db:
        _seed_alice(db)
    with store.locked_registry(home) as registry:
        record = registry["records"]["deleg_u1"]
        record["execution"].update(provider="custom", toolsets=["file", "session_search"])
        record["route"].update(user_id="alice")


def _spawn_unit(setup=""):
    root = Path(duw.__file__).resolve().parents[1]
    return subprocess.Popen([sys.executable, "-c", setup + _UNIT], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env={**os.environ, "PYTHONPATH": str(root), "OPENAI_API_KEY": "sk-fake-e2e"})


def _query(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def _children(path):
    return _query(path, "SELECT m.role FROM messages m JOIN sessions s ON s.id = m.session_id"
                        " WHERE s.source = 'subagent' ORDER BY m.id")


@pytest.mark.slow_test(280, reason="the unit waits out the store's write patience on each home write")
def test_own_completes_while_another_process_holds_the_home_write_lock(home, unit):
    with FakeLLMServer([ToolCall("read_file", {"path": str(home / "config.yaml")}), Text("unit answer")]) as llm:
        _prepare(home, "own", llm)
        holder = subprocess.Popen([sys.executable, "-c", _HOLD, str(home / "state.db")], stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline() == "held\n"
            run = _spawn_unit(_SHORT_LEDGER_WAIT)
            out, _ = run.communicate(timeout=240)
            assert holder.poll() is None, "the lock was held for the unit's whole life"
        finally:
            holder.kill()
            holder.communicate()
            run.kill()
        assert run.returncode == 0, out
    assert "terminal mirror failed: database is locked" in out, "a home write met the held lock and gave up"
    with store.locked_registry(home, write=False) as registry:
        assert registry["records"][unit.did]["state"] == "done", out
    assert _children(unit_store_dir(home, unit.attempt) / "state.db") == [
        ("user",), ("assistant",), ("tool",), ("assistant",)]
    assert _query(home / "state.db", "SELECT id FROM sessions ORDER BY id") == [("alice-dm",), ("parent-1",)]


@pytest.mark.parametrize("unit_store", ["home", "own"])
def test_the_mode_moves_the_child_rows_and_nothing_else(home, unit, unit_store):
    with FakeLLMServer([Text("unit answer")]) as llm:
        _prepare(home, unit_store, llm)
        run = _spawn_unit()
        out, _ = run.communicate(timeout=240)
        assert run.returncode == 0, out
    own = unit_store_dir(home, unit.attempt) / "state.db"
    strays = {p.name for p in own.parent.rglob("*") if not p.name.startswith("state.db")}
    assert own.exists() is (unit_store == "own")
    assert strays <= {"cache", "schema_columns.json", "unit.json"}, "the schema cache and what names the unit, no other home file"
    assert list((home / "cache" / "delegation" / "live").rglob("*.log"))
    rows = [("user",), ("assistant",)]
    assert _children(home / "state.db") == ([] if unit_store == "own" else rows)
    assert _query(home / "state.db", "SELECT state FROM resumable_subagents") == [("completed",)]
    if unit_store == "own":
        assert _children(own) == rows
        assert _query(own, "SELECT COUNT(*) FROM resumable_subagents") == [(0,)]


@pytest.mark.slow_test(220, reason="a real agent process on a loaded runner")
def test_a_killed_unit_keeps_every_acknowledged_row(home, unit):
    read = ToolCall("read_file", {"path": str(home / "config.yaml")})
    with FakeLLMServer([read, read, Hang()]) as llm:
        _prepare(home, "own", llm)
        run = _spawn_unit()
        try:
            llm.wait_for_requests(3, timeout=200)
        finally:
            run.kill()
            out, _ = run.communicate()
    acked = {(sid, int(row)) for sid, row in re.findall(r"^ACK (\S+) (\d+)$", out, re.MULTILINE)}
    kept = set(_query(unit_store_dir(home, unit.attempt) / "state.db", "SELECT session_id, id FROM messages"))
    assert len(acked) >= 5, out  # the goal and two rounds of call + result
    assert acked <= kept


@pytest.mark.parametrize("unit_store, answer", [("own", REFUSAL), ("fallback", REFUSAL), ("home", "under the mat")],
                         ids=["own", "fallback", "home"])
def test_the_limit_reaches_the_child_of_a_real_unit(home, unit, unit_store, answer):
    """The real unit process, on its tool thread; ``home`` answers as it did before the setting existed."""
    with FakeLLMServer([ToolCall("session_search", {"query": "zebra"}), Text("unit answer")]) as llm:
        _prepare(home, "home" if unit_store == "home" else "own", llm)
        if unit_store == "fallback":
            (home / "delegation-units").write_text("in the way", encoding="utf-8")
        run = _spawn_unit()
        out, _ = run.communicate(timeout=240)
        assert run.returncode == 0, out
        assert answer in str(llm.main_requests()[1]["messages"][-1]["content"])


@contextmanager
def _unit_with_history(home, unit_store):
    """The store a unit gets, with its child ``first`` compacted into ``current`` and a second child ``sibling``."""
    (home / "config.yaml").write_text(f"{_ALICE_IS_OPERATOR}delegation:\n  unit_store: own\n", encoding="utf-8")
    with open_persistence(profile_scope(), eager=True) as db:
        _seed_alice(db)
        db.messages.append_batch("parent-1", [NewMessage(role="user", content="the group's zebra")])
        db.sessions.end("parent-1", "compression")  # it was compacted while the unit ran
    if unit_store == "fallback":
        (home / "delegation-units").write_text("in the way", encoding="utf-8")
    db = _acquire_session_db("a:1", {"parent_session_id": "parent-1"})
    assert (db.scope.store_dir is not None) is (unit_store == "own")
    with db:
        for sid in ("first", "sibling"):
            db.sessions.create(NewSession(session_id=sid, source="subagent", parent_session_id="parent-1",
                                          model_config={"_delegate_from": "parent-1"}))
            db.messages.append_batch(sid, [NewMessage(role="user", content=f"zebra of {sid}")])
        db.lineage.publish_compression_child(
            "first", CompressionChild(session_id="current", source="subagent", model_config={"_delegate_from": "parent-1"}),
            [NewMessage(role="user", content="summary")], require_compression_lease=False)
        db.sessions.create(NewSession(session_id="created", source="subagent", parent_session_id="current",
                                      model_config={"_delegate_from": "current"}))
        db.messages.append_batch("created", [NewMessage(role="user", content="zebra of created")])
        yield SimpleNamespace(persistence=db, session_id="current", _get_session_db_for_recall=lambda: db)


def _recall(agent, **args):
    return reading_own_lineage(lambda: _session_search(agent, args, None))()


@pytest.mark.parametrize("unit_store", ["own", "fallback"])
def test_an_own_store_unit_reads_only_its_own_lineage(home, unit_store):
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    with open_persistence(profile_scope(home=other), eager=True) as db:  # the same session id in another profile
        db.sessions.create(NewSession(session_id="first", source="cli"))
        db.messages.append_batch("first", [NewMessage(role="user", content="zebra of another profile")])
    with _unit_with_history(home, unit_store) as agent, open_persistence(profile_scope()) as db:
        in_parent = db.messages.read_transcript("parent-1")[0].id
        for allowed, text in (
            ({"session_id": "first", "query": "zebra"}, ">>>zebra<<< of first"),  # the compaction footer's call
            ({"session_id": "first"}, "zebra of first"), ({"session_id": "created"}, "zebra of created"),
            ({"session_id": "default/first"}, "zebra of first"),
            ({"session_id": "first", "profile": "Default"}, "zebra of first"),
        ):
            assert text in _recall(agent, **allowed), allowed
        for refused in (
            {"session_id": "alice-dm"}, {"session_id": "alice-dm", "query": "zebra"}, {"session_id": "sibling"},
            {"session_id": "parent-1"}, {"session_id": "no-such-session"},
            {"query": "zebra"}, {"query": "zebra", "profile": "other"}, {}, {"session_id": " "},
            {"session_id": "first", "profile": "other"}, {"session_id": "other/first"},
            {"session_id": "default/first", "profile": "other"}, {"session_id": "first", "profile": "no such/name"},
        ):
            assert json.loads(_recall(agent, **refused)) == {"error": REFUSAL, "success": False}, refused
        # A scroll follows its anchor: in the shared store this id is a message of the group's session.
        assert "the group's zebra" not in _recall(agent, session_id="first", around_message_id=in_parent)
        agent.session_id = "created"
        assert REFUSAL in _recall(agent, session_id="first"), "the session that created it is not its own"


def test_the_unit_store_holds_the_parents_lineage():
    with open_persistence(profile_scope(), eager=True) as db:
        db.sessions.create(NewSession(session_id="root", source="cli"))
        db.sessions.create(NewSession(session_id="parent", source="cli", parent_session_id="root"))
    with open_unit_store("a:1", "parent") as own:
        assert own.scope != profile_scope() and own.scope.home_scope == profile_scope()
        assert own.sessions.get("parent").parent_session_id == "root"


def test_a_scope_with_its_own_store_keeps_the_home_it_belongs_to(tmp_path):
    scope = ProfileScope(profile_dir=tmp_path, name="p", store_dir=tmp_path / "delegation-units" / "a")
    assert scope.profile_dir == tmp_path.resolve()
    assert scope != scope.home_scope == ProfileScope(profile_dir=tmp_path, name="p")


# ``records.delegation_units``: the registry as one row per unit beside the JSON file (ontology D3, slice D3-19) ─────

completions = never_lost.completions
DAY = 24 * 60 * 60


def _switch(home, mode):
    (home / "config.yaml").write_text(f"records:\n  delegation_units: '{mode}'\n", encoding="utf-8")


def _sql(home, sql, *args):
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn:
        return conn.execute(sql, args).fetchall()


def _bodies(home):
    return {rid: json.loads(body) for rid, body in
            _sql(home, "SELECT delegation_id, body FROM delegation_units ORDER BY seq")}


def _file(home):
    return json.loads(store.registry_path(home).read_text(encoding="utf-8"))["records"]


def _dispatch(home, did, **execution):
    spec = _spec(home)
    spec["execution"].update(execution)
    record, why = store.persist_dispatch(delegation_id=did, durable_spec=spec, boot_id="100:1.0",
                                         dispatched_at=time.time())
    assert why is None
    return record["attempt"]["attempt_id"]


def test_one_state_change_writes_one_row(home):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did) for did in ("a", "b", "c")}
    before = dict(_sql(home, "SELECT delegation_id, rev FROM delegation_units"))
    assert store.mark_submitted("b", attempts["b"])
    after = dict(_sql(home, "SELECT delegation_id, rev FROM delegation_units"))
    assert {did for did in after if after[did] != before[did]} == {"b"}
    store.append_terminal("b", attempts["b"], {"status": "completed", "summary": "x"}, "completed")
    assert _sql(home, "SELECT state, attempt_id, generation, owner_boot_id, outbox_event_id, delivery_state"
                        " FROM delegation_units WHERE delegation_id = 'b'") == [
        ("done", attempts["b"], 0, "100:1.0", "b:terminal:g0", "pending")]
    with store.locked_registry() as registry:
        del registry["records"]["a"]
    assert list(_bodies(home)) == ["b", "c"] and _bodies(home) == _file(home)


def _every_kind_of_record(home):
    """More records than the cap: expired, oversized, running, offloaded, damaged and not even an object."""
    old = time.time() - 40 * DAY
    records = {f"old{i}": {**_big_done_record(f"old{i}", 300), "created_at": old, "updated_at": old}
               for i in range(store.MAX_REGISTRY_RECORDS)}
    records["big"] = _big_done_record("big", 90_000)
    records["stub"] = _big_done_record("stub", 600_000)
    records["odd"] = {**_big_done_record("odd", 300), "note": "é \x00 \U0001f600", "wide": 2 ** 100, "one": 1, "yes": True}
    store.write_for_tests({"schema_version": 1, "updated_at": 0.0, "records": records}, home)
    path = store.registry_path(home)
    with store.locked_registry(home) as registry:
        only = {"records": {"stub": registry["records"]["stub"]}}
        assert store._offload_oversized(only, path) == 1
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["records"]["damaged"] = {**raw["records"]["old0"], "state": "running"}
    raw["records"]["text"] = "not a record"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_the_import_keeps_every_record_field_by_field(home, caplog):
    _switch(home, "off")  # not the default: the file must be one the rows have never seen, whatever ships
    path = _every_kind_of_record(home)
    def without_stamp(registry):
        return {key: value for key, value in registry.items() if key not in (units.STAMP, "updated_at")}
    with store.locked_registry(home, write=False) as registry:
        as_before = without_stamp(registry)
    _switch(home, "on")
    with caplog.at_level("INFO"):
        for _ in range(2):
            with store.locked_registry(home, write=False) as registry:
                assert without_stamp(registry) == as_before
    assert caplog.text.count("delegation_units_imported") == 1 and "delegation_units_repaired" not in caplog.text
    rows, records = _bodies(home), _file(home)
    assert len(rows) == store.MAX_REGISTRY_RECORDS + 5 and list(rows) == list(records)
    for did, record in records.items():
        assert json.dumps(rows[did], sort_keys=True) == json.dumps(record, sort_keys=True), did
    assert set(registry["_invalid_record_ids"]) == {"damaged", "text"}
    units._CACHE.clear()  # another process: from the rows alone
    with store.locked_registry(home, write=False) as registry:
        assert without_stamp(registry) == as_before
    (stored,) = _sql(home, "SELECT delegation_id, body FROM delegation_unit_bodies")
    side_file = sidecars.sidecar_path(path, "stub")
    assert stored == ("stub", side_file.read_bytes())
    side_file.unlink()
    full = store.canonical_terminal(registry, "stub", path=path)["execution_result"]
    assert full["summary"] == "x" * 200_000, "a large result outlives its side file"


_KILLED_BETWEEN_THE_WRITES = """
import os, sys
from tools import async_delegation_store as store
from tools.delegation_store import units
units.save = lambda *args, **kwargs: os._exit(9)
store.mark_submitted(sys.argv[1], sys.argv[2])
"""


def _submitted(record):
    return record["attempt"]["submitted_at"]


def test_a_crash_between_the_two_writes_is_repaired_at_the_next_open(home):
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    _dispatch(home, "b")
    root = Path(store.__file__).resolve().parents[1]
    killed = subprocess.run([sys.executable, "-c", _KILLED_BETWEEN_THE_WRITES, "a", attempt], cwd=root, timeout=120,
                            env={**os.environ, "PYTHONPATH": str(root)}, stdin=subprocess.DEVNULL)
    assert killed.returncode == 9
    assert _submitted(_file(home)["a"]) and not _submitted(_bodies(home)["a"])
    revs = dict(_sql(home, "SELECT delegation_id, rev FROM delegation_units"))
    with store.locked_registry(home, write=False, snapshot=True) as registry:  # no lock: it may not repair
        assert _submitted(registry["records"]["a"])
    assert not _submitted(_bodies(home)["a"])
    with store.locked_registry(home, write=False) as registry:
        assert _submitted(registry["records"]["a"])
    assert _bodies(home) == _file(home)
    assert dict(_sql(home, "SELECT delegation_id, rev FROM delegation_units"))["b"] == revs["b"]


def test_a_failed_row_write_does_not_undo_the_change(home, monkeypatch, caplog):
    _switch(home, "on")
    attempt = _dispatch(home, "a")

    def full(*_args):
        raise sqlite3.OperationalError("database or disk is full")
    with monkeypatch.context() as patch:
        patch.setattr(units, "_replace", full)
        assert store.append_terminal("a", attempt, {"status": "completed", "summary": "x"}, "completed")
    assert "delegation_units_behind" in caplog.text
    assert [e["delegation_id"] for e in store.enqueue_pending_outbox(current_boot_id="200:2.0")] == ["a"]
    assert _bodies(home) == _file(home)


def test_rows_follow_a_process_that_has_the_switch_off(home):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did) for did in ("a", "b")}
    _switch(home, "off")
    for did in ("a", "b"):
        store.append_terminal(did, attempts[did], {"status": "completed", "summary": "x"}, "completed")
    store.acknowledge("b:terminal:g0", outcome="delivered")
    with store.locked_registry() as registry:
        del registry["records"]["b"]
    _dispatch(home, "c")
    assert list(_bodies(home)) == ["a", "b"], "off writes no row"
    _switch(home, "on")
    for locked in ({"snapshot": True}, {}):
        with store.locked_registry(write=False, **locked) as registry:
            assert {did: r["state"] for did, r in registry["records"].items()} == {"a": "done", "c": "running"}
    assert _bodies(home) == _file(home)


def test_a_missing_json_file_empties_nothing(home):
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    store.registry_path(home).unlink()
    assert list(store.read_registry()["records"]) == ["a"]
    with store.locked_registry(home, write=False) as registry:
        assert list(registry["records"]) == ["a"]
    assert _file(home) == _bodies(home), "the next locked load writes the file back"
    assert store.mark_submitted("a", attempt)
    assert _submitted(_file(home)["a"]) and _bodies(home) == _file(home)


def test_a_result_waiting_outside_the_registry_is_delivered_after_the_import(home, completions, monkeypatch):
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    never_lost._spill("a", _dispatch(home, "a"), monkeypatch)
    _switch(home, "on")
    for _ in range(2):
        akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["summary"] == "finished"
    assert completions.empty() and never_lost._undelivered() == []
    assert _bodies(home)["a"]["state"] == "done" and _bodies(home) == _file(home)


def _damage(home):
    for name in ("delegation_units.db-wal", "delegation_units.db-shm"):
        (home / "state" / name).unlink(missing_ok=True)
    (home / "state" / "delegation_units.db").write_bytes(b"this is not a database" * 400)


@pytest.mark.parametrize("repair", ["switch off", "remove the database"])
def test_an_unreadable_database_is_a_registry_error_and_drops_no_result(home, completions, monkeypatch, repair):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    _damage(home)
    for read in (store.read_registry, lambda: store.locked_registry().__enter__(),
                 lambda: store.locked_registry(write=False, snapshot=True).__enter__()):
        with pytest.raises(store.RegistryError):
            read()
    assert store.admission_refusal() == "registry_error"
    assert store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0",
                                  dispatched_at=time.time()) == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        store.append_terminal("a", attempt, {"status": "completed", "summary": "finished"}, "completed")
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert len(never_lost._undelivered()) == 1 and never_lost._unclaimed() == [], "kept for the next tick"
    if repair == "switch off":
        _switch(home, "off")
    else:
        (home / "state" / "delegation_units.db").unlink()
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["summary"] == "finished" and never_lost._undelivered() == []


def test_shadow_reads_the_file_reports_a_wrong_row_and_never_fails(home, caplog):
    _switch(home, "shadow")
    attempt = _dispatch(home, "a")
    _dispatch(home, "b")
    assert _bodies(home) == _file(home) and "record_mismatch" not in caplog.text
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("UPDATE delegation_units SET body = json_set(body, '$.state', 'lost') WHERE delegation_id = 'a'")
    units._CACHE.clear()
    with store.locked_registry(write=False) as registry:
        assert registry["records"]["a"]["state"] == "running"
    assert "record_mismatch name=delegation_units key=a" in caplog.text and "key=b" not in caplog.text
    assert _bodies(home) == _file(home)
    _damage(home)
    assert store.mark_submitted("a", attempt)
    assert caplog.text.count("delegation_units_set_aside") == 1 and _bodies(home) == _file(home)
    assert (home / "state" / "delegation_units.db.unreadable").read_bytes().startswith(b"this is not a database")


def test_the_switch_is_the_profiles_own_and_off_opens_no_database(home, monkeypatch):
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    _switch(other, "on")
    _dispatch(home, "a")
    assert not (home / "state" / "delegation_units.db").exists()
    store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0", dispatched_at=time.time(),
                           profile_home=other)
    assert list(_bodies(other)) == ["b"] and not (home / "state" / "delegation_units.db").exists()
    assert (other / "state" / "delegation_units.db").stat().st_mode & 0o777 == 0o600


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
def test_a_locked_database_neither_slows_nor_fails_shadow(home, monkeypatch, caplog, how):
    """0.2 s at most by the waits in units.py; the limit here is for a loaded runner (it was 5 to 20 s)."""
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 2.0)
    _switch(home, "shadow")
    attempt = _dispatch(home, "a")
    others = []
    other = threading.Thread(target=lambda: others.extend(
        store.persist_dispatch(delegation_id=f"other{i}", durable_spec=_spec(home), boot_id="100:1.0",
                               dispatched_at=time.time())[1] for i in range(5)))
    with _locked_database(home, how):
        caplog.clear()
        for change in (lambda: store.mark_submitted("a", attempt), lambda: _dispatch(home, "b"),
                       lambda: store.append_terminal("a", attempt, {"status": "completed", "summary": "x"}, "completed")):
            started = time.monotonic()
            assert change()
            assert time.monotonic() - started < 2.0
        assert [r.message.split(":")[0] for r in caplog.records if "delegation_units_" in r.message] == [
            "delegation_units_skipped"] * 3, "one line for each skipped write"
        other.start()
        _dispatch(home, "c")
        other.join()
        assert others == [None] * 5, "no caller is refused registry_busy"
    assert _bodies(home) != _file(home)
    _dispatch(home, "d")
    assert _bodies(home) == _file(home)
    assert 4 * units.SHORT_WAIT_MS <= 200


def test_a_locked_database_does_not_stop_a_reader_without_the_lock(home):
    _switch(home, "on")
    _dispatch(home, "a")
    with _locked_database(home, "exclusive"):
        assert list(store.read_registry()["records"]) == ["a"]
        store.registry_path(home).unlink()
        assert list(store.read_registry()["records"]) == ["a"], "what was committed last"


_DAMAGE = {
    "delegation_units_meta": {
        "head": ["[1]", "5", "null", "{", "", b"\xff\x00", "[" * 200_000, '{"_invalid_record_ids": ["a"], "records": 1}'],
        "rev": ["abc", "", 1.5, -1, 2 ** 63 - 1, b"\xff"], "store_id": [5, b"\xff"], "units": ["x", 0, 7],
        "json_sha256": ["x", 5, b"\xff"], None: ["DELETE FROM delegation_units_meta"]},
    "delegation_units": {
        "body": ["{", "", "[1]", "null", "5", "{}", '"text"', b"\xff\x00", 5, "[" * 200_000,
                 '{"delegation_id": "a", "state": "running"}', '{"delegation_id": "a", "state": 5, "outbox": 5}'],
        "delegation_id": ["zzz", b"\xff"], "rev": ["abc", -5, 1.5, b"\xff"], "sha256": ["", b"\xff"], "in_file": [0, 7, "x"],
        None: ["DELETE FROM delegation_units WHERE delegation_id = 'a'",
               "UPDATE delegation_units SET body = json_set(body, '$.state', 'nonsense')",
               "ALTER TABLE delegation_units RENAME COLUMN rev TO revision"]},
}


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("table, column, value", [
    pytest.param(table, column, value, id=f"{table[17:] or 'row'}-{column}-{i}")
    for table, columns in _DAMAGE.items() for column, values in columns.items() for i, value in enumerate(values)])
def test_a_malformed_row_never_costs_a_result(home, completions, monkeypatch, mode, table, column, value):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    _switch(home, mode)
    attempt = _dispatch(home, "a")
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        if column is None:
            conn.execute(value)
        else:
            conn.execute(f"UPDATE {table} SET {column} = ?", (value,))
    units._CACHE.clear()  # as another process
    record, why = store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0",
                                         dispatched_at=time.time())
    assert why in ((None,) if mode == "shadow" else (None, "registry_error"))
    assert _file(home)["a"]["attempt"]["attempt_id"] == attempt, "the damage is not copied into the file"
    with suppress(spill.ResultSpilled):
        store.append_terminal("a", attempt, {"status": "completed", "summary": "finished"}, "completed", queued_boot_id=None)
    for _ in range(2):
        akb._deliver_spilled(home, "200:2.0", {"queued": 0})
        assert never_lost._unclaimed() == []
    if why is None:
        assert never_lost._undelivered() == [], "a database that takes a dispatch takes a result"
    else:
        (home / "state" / "delegation_units.db").unlink()
        akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert _file(home)["a"]["state"] == "done"
    if mode == "shadow":
        assert _bodies(home) == _file(home), "repaired without help"
    akb._put(store.enqueue_pending_outbox(current_boot_id="200:2.0"), home)
    assert completions.get_nowait()["summary"] == "finished" and completions.empty()


def test_a_cancel_and_an_adoption_find_the_unit_of_a_missing_file(home):
    _switch(home, "on")
    _dispatch(home, "a")
    store.registry_path(home).unlink()
    looked = []
    store.claim_detached_adoptions(current_boot_id="9:1.0", stand_down_unknown=lambda at: looked.append(at) or [])
    assert looked == [home.resolve()]
    assert store.cancel_matching(all_active=True, include_kanban=True, reason="stop") == 1
    assert _file(home)["a"]["state"] == _bodies(home)["a"]["state"] == "cancelled"


def test_a_file_started_anew_takes_back_the_unfinished_units(home, caplog):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did) for did in ("running", "undelivered", "settled")}
    for did in ("undelivered", "settled"):
        store.append_terminal(did, attempts[did], {"status": "completed", "summary": did}, "completed")
    store.acknowledge("settled:terminal:g0", outcome="delivered")
    before = _bodies(home)
    store.registry_path(home).unlink()
    _switch(home, "off")
    _dispatch(home, "new")
    _switch(home, "on")
    with store.locked_registry(write=False, snapshot=True) as registry:
        assert list(registry["records"]) == ["running", "undelivered", "new"]
    assert list(_file(home)) == ["new"], "a reader without the lock writes nothing"
    with store.locked_registry(write=False) as registry:
        assert list(registry["records"]) == ["running", "undelivered", "new"]
    assert "delegation_units_file_rebuilt units=2" in caplog.text
    assert _bodies(home) == _file(home) and _file(home)["running"] == before["running"]
    assert [e["delegation_id"] for e in store.enqueue_pending_outbox(current_boot_id="200:2.0")] == ["undelivered"]


def _finish(did, attempt):
    return store.append_terminal(did, attempt, {"status": "completed", "summary": did}, "completed", queued_boot_id=None)


def _claimed():
    return [e["delegation_id"] for e in store.enqueue_pending_outbox(current_boot_id="200:2.0")]


def _rerun():
    claimed, _ = store.claim_recoveries(current_boot_id="200:2.0", resume_enabled=True, owner_alive=lambda _boot: False)
    return [record["delegation_id"] for record in claimed]


@pytest.mark.parametrize("why", ["retention", "cap"])
def test_a_unit_that_finished_while_the_switch_was_off_does_not_run_again(home, monkeypatch, caplog, why):
    """Its row still says ``running``; a later version of the file has dropped it, finished and delivered."""
    _switch(home, "on")
    attempt = _dispatch(home, "a", runtime="in_process")
    _switch(home, "off")
    assert _finish("a", attempt)
    store.acknowledge("a:terminal:g0", outcome="delivered")
    if why == "cap":
        monkeypatch.setattr(store, "MAX_REGISTRY_RECORDS", 2)
        _dispatch(home, "b")
    else:
        later = time.time() + 8 * DAY
        monkeypatch.setattr(store.time, "time", lambda: later)
    _dispatch(home, "c", runtime="in_process")
    assert "a" not in _file(home) and _bodies(home)["a"]["state"] == "running"
    _switch(home, "on")
    assert _rerun() == ["c"] and _claimed() == ["c"]
    assert "a" not in _file(home) and _bodies(home) == _file(home) and "delegation_unit_set_aside" not in caplog.text


@pytest.mark.parametrize("through", [(), ("shadow",)], ids=["on", "shadow first"])
def test_what_an_off_process_pruned_is_neither_run_nor_delivered_again(home, through):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("ran", "pending", "other")}
    assert _finish("pending", attempts["pending"])
    _switch(home, "off")
    assert _finish("ran", attempts["ran"])
    for did in ("ran", "pending"):
        store.acknowledge(f"{did}:terminal:g0", outcome="delivered")
    assert store.admission_refusal(max_records=2) is None and list(_file(home)) == ["other"]
    for mode in (*through, "on"):
        _switch(home, mode)
        with store.locked_registry(write=False):
            pass
    assert _claimed() == [] and _rerun() == ["other"]
    assert list(_file(home)) == list(_bodies(home)) == ["other"]


@pytest.mark.parametrize("before_on", [(), ("off",), ("shadow",), ("off", "shadow", "off", "off")], ids=lambda modes: "-".join(modes) or "on")
def test_an_older_copy_of_the_file_replaces_no_newer_row(home, before_on):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("pending", "delivered", "running")}
    copy = store.registry_path(home).read_bytes()
    attempts["later"] = _dispatch(home, "later", runtime="in_process")
    for did in ("pending", "delivered", "later"):
        assert _finish(did, attempts[did])
    store.acknowledge("delivered:terminal:g0", outcome="delivered")
    store.registry_path(home).write_bytes(copy)
    for i, mode in enumerate(before_on):  # they write on from the older copy
        _switch(home, mode)
        attempts[f"new{i}"] = _dispatch(home, f"new{i}")
        assert store.mark_submitted("running", attempts["running"])
    if before_on:
        assert _finish("running", attempts["running"]), "an end that only the file has counts"
    _switch(home, "on")
    with store.locked_registry(write=False, snapshot=True) as registry:
        assert registry["records"]["pending"]["state"] == registry["records"]["later"]["state"] == "done"
    assert sorted(_claimed()) == ["later", "pending", *(["running"] if before_on else [])]
    assert _file(home)["delivered"]["outbox"][0]["state"] == "delivered" and _bodies(home) == _file(home)
    assert _rerun() == ([] if before_on else ["running"]) and set(_file(home)) == set(attempts)


@pytest.mark.parametrize("through", [(), ("shadow",)], ids=["on", "shadow first"])
def test_a_file_that_older_code_started_anew_is_refused_and_nothing_is_lost(home, monkeypatch, through):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    assert _finish("a", attempt)
    running = _dispatch(home, "running")
    store.registry_path(home).unlink()
    _switch(home, "off")
    with monkeypatch.context() as patch:
        patch.setattr(units, "stamp_new_file", lambda path, registry: None)  # code from before the rows
        _dispatch(home, "new")
    before = _sql(home, "SELECT * FROM delegation_units ORDER BY seq")
    for mode in through:
        _switch(home, mode)
        assert _claimed() == [] and units.STAMP not in json.loads(store.registry_path(home).read_text(encoding="utf-8"))
    _switch(home, "on")
    assert store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0",
                                  dispatched_at=time.time()) == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        _finish("running", running)
    assert list(_file(home)) == ["new"] and _sql(home, "SELECT * FROM delegation_units ORDER BY seq") == before
    store.registry_path(home).unlink()  # the operator's way to the rows; without the database, the file answers
    assert _claimed() == ["a"]


def test_every_write_that_reaches_the_rows_raises_the_revision_of_both_stores(home):
    seen = []

    def both(mode, change):
        _switch(home, mode)
        change()
        stamp = json.loads(store.registry_path(home).read_text(encoding="utf-8"))[units.STAMP]
        seen.append((stamp["id"], stamp["rev"], *_sql(home, "SELECT store_id, rev FROM delegation_units_meta")[0]))
    both("shadow", lambda: _dispatch(home, "a"))
    both("on", lambda: _dispatch(home, "b"))
    both("off", lambda: _dispatch(home, "c"))
    both("on", lambda: _dispatch(home, "d"))
    (home / "state" / "delegation_units.db").unlink()
    both("on", lambda: _dispatch(home, "e"))
    assert all(row[:2] == row[2:] for row in seen)
    assert len({row[0] for row in seen[:4]}) == 1 and seen[4][0] != seen[0][0], "a new database is another store"
    revs = [row[1] for row in seen]
    assert revs[0] < revs[1] == revs[2] < revs[3] < revs[4], "off carries it unchanged"


def test_an_unfinished_old_unit_is_set_aside_and_its_late_result_delivered(home, monkeypatch, completions):
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    _switch(home, "on")
    attempts = {did: _dispatch(home, did, runtime="in_process") for did in ("direct", "spilled", "never")}
    never_lost._spill("spilled", attempts["spilled"], monkeypatch)
    store.registry_path(home).unlink()
    _switch(home, "off")
    start = time.time()
    now = [start + 8 * DAY]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    _dispatch(home, "new", runtime="in_process")
    _switch(home, "on")
    assert _rerun() == ["new"]
    assert _finish("direct", attempts["direct"]) and "direct" in _claimed()
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["delegation_id"] == "spilled" and never_lost._unclaimed() == []
    assert _file(home)["never"]["state"] == store.SET_ASIDE
    now[0] = start + 31 * DAY
    _dispatch(home, "later")
    assert "never" not in _file(home) and _bodies(home) == _file(home), "the 30-day limit still holds"


def test_a_young_unit_comes_back_at_the_cap_and_the_next_dispatch_is_refused(home, monkeypatch):
    monkeypatch.setattr(store, "MAX_REGISTRY_RECORDS", 3)
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    store.registry_path(home).unlink()
    _switch(home, "off")
    for did in ("b", "c", "d"):
        _dispatch(home, did)
    _switch(home, "on")
    assert store.admission_refusal() == "registry_cap"
    assert store.persist_dispatch(delegation_id="e", durable_spec=_spec(home), boot_id="100:1.0",
                                  dispatched_at=time.time()) == (None, "registry_cap")
    assert _file(home)["a"]["state"] == "running" and len(_file(home)) == 4
    assert _finish("a", attempt) and _claimed() == ["a"]


@pytest.mark.parametrize("order", [("off", "shadow"), ("shadow", "off"), ("shadow",), ("off", "shadow", "gone", "off", "shadow")],
                         ids="-".join)
def test_processes_with_different_switches_lose_no_unit_of_a_missing_file(home, order):
    _switch(home, "on")
    attempts = {did: _dispatch(home, did) for did in ("pending", "running", "settled")}
    for did in ("pending", "settled"):
        assert _finish(did, attempts[did])
    store.acknowledge("settled:terminal:g0", outcome="delivered")
    store.registry_path(home).unlink()
    for i, step in enumerate(order):
        if step == "gone":
            store.registry_path(home).unlink()
            continue
        _switch(home, step)
        if step == "shadow":  # its answers are the file's, as with the switch off
            assert "pending" not in store.read_registry()["records"] and _claimed() == []
        attempts[f"new{i}"] = _dispatch(home, f"new{i}")
        assert store.mark_submitted(f"new{i}", attempts[f"new{i}"])
    _switch(home, "on")
    with store.locked_registry(write=False, snapshot=True) as registry:
        assert {"pending", "running"} <= set(registry["records"])
    assert _claimed() == ["pending"]
    records = _file(home)
    assert records["running"]["state"] == "running" and "settled" not in records and _bodies(home) == records
    assert _sql(home, "SELECT COUNT(*) FROM delegation_units WHERE in_file = 0") == [(0,)]
    assert _finish("running", attempts["running"]) and _claimed() == ["running"]


def test_shadow_drops_the_row_of_a_unit_the_file_dropped(home):
    _switch(home, "shadow")
    for did in ("a", "b"):
        _dispatch(home, did)
    with store.locked_registry() as registry:
        del registry["records"]["a"]
    assert list(_bodies(home)) == ["b"]


@pytest.mark.parametrize("imported", [False, True], ids=["damaged later", "imported damaged"])
@pytest.mark.parametrize("anew", [False, True], ids=["file missing", "file started anew"])
def test_a_damaged_row_of_a_missing_file_costs_no_result(home, completions, monkeypatch, anew, imported):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    intact = _sql(home, "SELECT body, sha256 FROM delegation_units")[0]
    damaged = json.dumps({**json.loads(intact[0]), "state": []})
    store.registry_path(home).unlink()
    if anew:
        _switch(home, "off")
        _dispatch(home, "new")
        _switch(home, "on")
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("UPDATE delegation_units SET body = ?, sha256 = ?",
                     (damaged, units._sha256("a", damaged) if imported else intact[1]))
    units._CACHE.clear()
    assert store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0",
                                  dispatched_at=time.time()) == (None, "registry_error")
    with pytest.raises(spill.ResultSpilled):
        _finish("a", attempt)
    for _ in range(2):
        akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert len(never_lost._undelivered()) == 1 and never_lost._unclaimed() == []
    path = store.registry_path(home)
    assert not path.exists() or "a" not in _file(home), "the damaged row is not written to the file"
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("UPDATE delegation_units SET body = ?, sha256 = ?", intact)
    units._CACHE.clear()
    akb._deliver_spilled(home, "200:2.0", {"queued": 0})
    assert completions.get_nowait()["summary"] == "a" and never_lost._undelivered() == []


@pytest.mark.parametrize("newer", ["PRAGMA user_version = 999",
                                   "UPDATE delegation_units_meta SET head = json_set(head, '$.schema_version', 999)"])
@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_database_of_newer_code_is_left_alone(home, monkeypatch, caplog, mode, newer):
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    _switch(home, mode)
    attempt = _dispatch(home, "a")
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute(newer)
    units._CACHE.clear()
    before = _sql(home, "SELECT * FROM delegation_units"), _sql(home, "SELECT * FROM delegation_units_meta")
    why = store.persist_dispatch(delegation_id="b", durable_spec=_spec(home), boot_id="100:1.0", dispatched_at=time.time())[1]
    if mode == "on":
        assert why == "registry_error"
        with pytest.raises(spill.ResultSpilled):
            _finish("a", attempt)
    else:
        assert why is None and _finish("a", attempt) and _claimed() == ["a"]
        assert caplog.text.count("schema") and len(
            [r for r in caplog.records if "delegation_units" in r.message and r.levelname == "WARNING"]) == 1
    assert (_sql(home, "SELECT * FROM delegation_units"), _sql(home, "SELECT * FROM delegation_units_meta")) == before
    assert not (home / "state" / "delegation_units.db.unreadable").exists()


def test_shadow_does_not_rename_a_database_the_host_refuses(home, monkeypatch, caplog):
    _switch(home, "shadow")
    _dispatch(home, "a")
    real = units.open_db

    def full(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
        return conn
    with monkeypatch.context() as patch:
        patch.setattr(units, "open_db", full)
        with store.locked_registry() as registry:
            registry["records"]["a"]["note"] = "x" * 200_000
    assert "database or disk is full" in caplog.text and "set_aside" not in caplog.text
    _dispatch(home, "b")
    assert _bodies(home) == _file(home)


def test_a_row_that_cannot_be_corrected_is_reported_once(home, caplog):
    _switch(home, "shadow")
    _dispatch(home, "a")
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("UPDATE delegation_units SET body = json_set(body, '$.state', 'lost')")
    with _locked_database(home, "write"):
        for _ in range(3):
            units._CACHE.clear()
            with store.locked_registry(write=False):
                pass
    assert caplog.text.count("record_mismatch name=delegation_units key=a") == 1
    with store.locked_registry(write=False):
        pass
    assert _bodies(home) == _file(home)


# A finished result whose registry lost its unit, or refuses everything ─────

def _held_result(home, monkeypatch, did="a"):
    """``did`` finished, but the registry in use took no result: it is in ``undelivered/``."""
    monkeypatch.setattr(spill, "TERMINAL_BUDGET_SECONDS", 0.3)
    attempt = _bodies(home)[did]["attempt"]["attempt_id"]
    with suppress(spill.ResultSpilled):
        assert _finish(did, attempt) is None


def _forget_records():
    """As when each process was killed before it added its unit's record to the waiting file."""
    for path in never_lost._undelivered():
        kept = json.loads(path.read_text(encoding="utf-8"))
        del kept["lost_unit"]
        path.write_text(json.dumps(kept), encoding="utf-8")


def _drain(home):
    out = {"queued": 0}
    akb._deliver_spilled(home, "200:2.0", out)
    return out["queued"]


@pytest.mark.parametrize("row", ["intact", "damaged"])
def test_the_rows_never_cost_the_result_of_a_unit_the_file_lost(home, completions, monkeypatch, row):
    _switch(home, "on")
    for did in ("a", "other"):
        _dispatch(home, did)
    before = _bodies(home)["other"]
    intact = _sql(home, "SELECT body FROM delegation_units WHERE delegation_id = 'a'")[0]
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _held_result(home, monkeypatch)
    if row == "damaged":
        _forget_records()
        with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
            conn.execute("UPDATE delegation_units SET body = 'bad' WHERE delegation_id = 'a'")
        units._CACHE.clear()
        monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
        never_lost._spill("new", _dispatch(home, "new"), monkeypatch)
        assert _drain(home) == 1 and completions.get_nowait()["delegation_id"] == "new", "it holds up no other result"
        assert len(never_lost._undelivered()) == 1 and never_lost._unclaimed() == []
        assert not (home / "state" / "delegation_units.db.unreadable").exists(), "it has units the file lacks"
        assert _sql(home, "SELECT body FROM delegation_units WHERE delegation_id = 'other'") == [(
            json.dumps(before, separators=(",", ":")),)]
        with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
            conn.execute("UPDATE delegation_units SET body = ? WHERE delegation_id = 'a'", intact)
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a"
    assert never_lost._undelivered() == [] == never_lost._unclaimed()
    store.acknowledge("a:terminal:g0", outcome="delivered")
    _switch(home, "on")
    assert _claimed() == [] and _file(home)["a"]["state"] == "done" and _file(home)["other"]["state"] == "running"


def _count_opens(patch):
    """The databases opened from here on, as a list that grows. Not an error: the drain would swallow it."""
    opened, real = [], units._open
    patch.setattr(units, "_open", lambda path, wait_ms: opened.append(path) or real(path, wait_ms))
    return opened


def _finished_with(home, ending, attempt):
    """The unit ``a`` was cancelled, or its result was delivered; then the registry dropped it."""
    if ending == "cancelled":
        assert store.cancel_matching(all_active=True, include_kanban=True) == 1
    else:
        assert _finish("a", attempt)
        store.acknowledge("a:terminal:g0", outcome="delivered")
    assert store.admission_refusal(max_records=1) is None and _file(home) == {}


@pytest.mark.parametrize("then", ["off", "shadow", "on"])
@pytest.mark.parametrize("ending", ["cancelled", "acknowledged"])
def test_a_late_result_of_a_unit_that_off_finished_with_is_not_delivered(home, completions, monkeypatch, ending, then):
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    _switch(home, "off")
    with monkeypatch.context() as patch:
        opened = _count_opens(patch)
        _finished_with(home, ending, attempt)
        assert _bodies(home)["a"]["state"] == "running", "the row is out of date"
        _held_result(home, monkeypatch)
        if then == "off":
            assert _drain(home) == 0 and _file(home) == {}
        assert opened == []
    _switch(home, then)
    assert _drain(home) == 0 == _drain(home) and completions.empty() and _claimed() == []
    assert _file(home) == {} and never_lost._undelivered() == [] and len(never_lost._unclaimed()) == 1


def test_shadow_does_not_trust_an_out_of_date_row_it_cannot_repair(home, completions, monkeypatch):
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    _switch(home, "off")
    _finished_with(home, "cancelled", attempt)
    _held_result(home, monkeypatch)
    _switch(home, "shadow")
    with _locked_database(home, "write"):
        assert _drain(home) == 0
    assert completions.empty() and _file(home) == {} and len(never_lost._unclaimed()) == 1


@pytest.mark.parametrize("then", ["off", "on", "on, new database"])
@pytest.mark.parametrize("ending", ["cancelled", "acknowledged"])
def test_a_held_result_is_not_delivered_once_its_unit_was_finished_with(home, completions, monkeypatch, ending, then):
    """The waiting file has the unit's record from the time of the refusal; the repaired registry then had the unit."""
    _refused_by_an_unstamped_file(home, monkeypatch)
    assert _drain(home) == 0
    waiting = {path: path.read_text(encoding="utf-8") for path in never_lost._undelivered()}
    assert len(waiting) == 2 and all('"running"' in text for text in waiting.values()), "with the unit's record"
    store.registry_path(home).unlink()
    if ending == "cancelled":
        assert store.cancel_matching(all_active=True, include_kanban=True) == 2
    else:
        for did in ("a", "b"):
            assert _finish(did, _bodies(home)[did]["attempt"]["attempt_id"])
            store.acknowledge(f"{did}:terminal:g0", outcome="delivered")
        for path, text in waiting.items():  # as when the process was killed before it removed them
            path.write_text(text, encoding="utf-8")
    assert store.admission_refusal(max_records=1) is None and _file(home) == {}
    _switch(home, then.partition(",")[0])
    if "new" in then:
        (home / "state" / "delegation_units.db").unlink()
    assert _drain(home) == 0 and completions.empty() and _claimed() == [] and _file(home) == {}
    assert never_lost._undelivered() == [] and len(never_lost._unclaimed()) == 2


def test_off_leaves_a_unit_only_the_rows_have_alone(home, completions, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "a")
    store.registry_path(home).unlink()
    _switch(home, "off")
    opened = _count_opens(monkeypatch)
    _held_result(home, monkeypatch)
    assert _drain(home) == 0 and completions.empty() and opened == []
    assert never_lost._undelivered() == [] and len(never_lost._unclaimed()) == 1, "kept 14 days, as without a database"


def _refused_by_an_unstamped_file(home, monkeypatch):
    _switch(home, "on")
    for did in ("a", "b"):
        _dispatch(home, did)
    store.registry_path(home).unlink()
    _switch(home, "off")
    with monkeypatch.context() as patch:
        patch.setattr(units, "stamp_new_file", lambda path, registry: None)  # code from before the rows
        _dispatch(home, "new")
    _switch(home, "on")
    for did in ("a", "b"):
        _held_result(home, monkeypatch, did)


@pytest.mark.parametrize("drained", [True, False], ids=["drained before", "at once"])
@pytest.mark.parametrize("way_out", ["off", "shadow", "move the JSON file", "move the database"])
def test_every_way_out_of_a_refusal_delivers_the_held_results(home, completions, monkeypatch, way_out, drained):
    _refused_by_an_unstamped_file(home, monkeypatch)
    assert not drained or _drain(home) == 0
    assert len(never_lost._undelivered()) == 2
    if way_out.startswith("move"):
        path = store.registry_path(home) if "JSON" in way_out else home / "state" / "delegation_units.db"
        path.rename(path.with_suffix(".moved"))
    else:
        _switch(home, way_out)
    assert _drain(home) == 2 and never_lost._undelivered() == [] == never_lost._unclaimed()
    assert {completions.get_nowait()["summary"] for _ in "ab"} == {"a", "b"}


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
    assert "2 finished background result(s) are held" in out["error"] and "move this file away" in out["error"]


def test_a_dropped_unit_leaves_its_row_for_thirty_days(home, monkeypatch):
    _switch(home, "on")
    assert _finish("a", _dispatch(home, "a", runtime="in_process"))
    store.acknowledge("a:terminal:g0", outcome="delivered")
    now = [time.time() + 8 * DAY]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    _dispatch(home, "b", runtime="in_process")
    assert list(_file(home)) == list(_bodies(home)) == ["b"], "the registry keeps its 7 days"
    ((did, body),) = _sql(home, "SELECT delegation_id, body FROM delegation_units_pruned")
    assert did == "a" and json.loads(body)["outbox"][0]["state"] == "delivered"
    assert _claimed() == [] and _rerun() == ["b"], "it is not read back"
    now[0] += 23 * DAY
    _dispatch(home, "c")
    assert "a" not in dict(_sql(home, "SELECT delegation_id, updated_at FROM delegation_units_pruned"))


def test_a_restored_backup_offers_nothing_again_once_the_database_is_moved_away(home):
    """The order in docs/dev/delegate-background-on-kanban-runtime.md 5.3a."""
    _switch(home, "on")
    assert _finish("a", _dispatch(home, "a"))
    backup = store.registry_path(home).read_bytes()
    _dispatch(home, "b")
    _switch(home, "off")
    store.registry_path(home).write_bytes(backup)
    assert _claimed() == ["a"]
    store.acknowledge("a:terminal:g0", outcome="delivered")
    db = home / "state" / "delegation_units.db"
    db.rename(db.with_suffix(".moved"))
    _switch(home, "on")
    assert _claimed() == [] and _bodies(home) == _file(home)


@pytest.mark.parametrize("newer", ["row", "file"])
def test_the_end_of_an_older_attempt_does_not_replace_a_newer_one(home, newer):
    _switch(home, "on")
    first = _dispatch(home, "a", runtime="in_process")
    copy = store.registry_path(home).read_bytes()
    if newer == "row":
        assert _rerun() == ["a"]
    else:
        _dispatch(home, "b")  # the copy is older now
    store.registry_path(home).write_bytes(copy)
    _switch(home, "off")
    if newer == "file":
        assert _rerun() == ["a"]
        first = _file(home)["a"]["attempt"]["attempt_id"]
    assert _finish("a", first)
    _switch(home, "on")
    with store.locked_registry(write=False) as registry:
        attempt, state = registry["records"]["a"]["attempt"], registry["records"]["a"]["state"]
    assert (attempt["generation"], state) == (1, "running" if newer == "row" else "done")


def test_a_shadow_process_killed_between_the_writes_makes_no_row_look_pruned(home, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "b")
    copy = store.registry_path(home).read_bytes()
    assert _finish("pending", _dispatch(home, "pending"))
    store.registry_path(home).write_bytes(copy)
    _switch(home, "shadow")

    def killed(*_args):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(units, "_replace", killed)
        with store.locked_registry(write=False):
            pass
    _switch(home, "on")
    assert _claimed() == ["pending"] and _bodies(home) == _file(home)


def test_shadow_keeps_a_damaged_database_that_has_more_than_an_older_file(home, caplog):
    path = _every_kind_of_record(home)
    _switch(home, "on")
    with store.locked_registry(write=False):
        pass
    copy = json.loads(path.read_text(encoding="utf-8"))
    del copy["records"]["text"]  # a record imported damaged, which this copy cannot correct
    assert _finish("pending", _dispatch(home, "pending"))
    path.write_text(json.dumps(copy), encoding="utf-8")
    _switch(home, "shadow")
    for _ in range(2):
        with store.locked_registry(write=False) as registry:
            assert "pending" not in registry["records"]
    assert "pending" in _bodies(home) and not (home / "state" / "delegation_units.db.unreadable").exists()
    assert caplog.text.count("delegation_units_shadow_failed") == 1


def test_a_rebuilt_file_keeps_what_the_registry_says_beside_its_records(home):
    _switch(home, "on")
    _dispatch(home, "a")
    with store.locked_registry() as registry:
        registry["operator_note"] = "kept"
    store.registry_path(home).unlink()
    with store.locked_registry(write=False) as registry:
        assert registry["operator_note"] == "kept"
    assert json.loads(store.registry_path(home).read_text(encoding="utf-8"))["operator_note"] == "kept"


def test_a_row_that_went_missing_is_noticed_by_a_process_that_has_read_it(home):
    _switch(home, "on")
    assert _finish("a", _dispatch(home, "a"))
    store.read_registry()
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:
        conn.execute("DELETE FROM delegation_units")
    assert store.admission_refusal() == "registry_error" and "a" in _file(home)


# The faults that were open when the rows shipped switched off (t_db40e837) ─────

def _edit_file(home, did, change, *, copy=None):
    """Damage one record of the JSON file (of ``copy``, an older one): its checksum and the file's stamp stay."""
    path = store.registry_path(home)
    data = json.loads(copy or path.read_text(encoding="utf-8"))
    change(data["records"][did])
    path.write_text(json.dumps(data), encoding="utf-8")


def _locked_read(home):
    with store.locked_registry(home, write=False) as registry:
        return registry


@pytest.mark.parametrize("through", [(), ("shadow",)], ids=["on", "shadow first"])
@pytest.mark.parametrize("state", ["done", "running"])
def test_a_damaged_record_of_an_older_file_replaces_no_healthy_row(home, state, through):
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    copy = store.registry_path(home).read_text(encoding="utf-8")
    assert store.mark_submitted("a", attempt)
    row = _bodies(home)["a"]
    _edit_file(home, "a", lambda record: record.update(state=state, note="damaged"), copy=copy)
    for mode in through:
        _switch(home, mode)
        assert _locked_read(home)["_invalid_record_ids"] == ["a"] and _bodies(home)["a"] == row
    _switch(home, "on")
    with store.locked_registry(home, write=False, snapshot=True) as registry:
        assert registry["records"]["a"]["attempt"] == row["attempt"] and "_invalid_record_ids" not in registry
    registry = _locked_read(home)
    assert registry["records"]["a"] == _file(home)["a"] == _bodies(home)["a"] and "_invalid_record_ids" not in registry
    if through and state == "done":  # after ``shadow`` nothing says that the file was older: it may have ended there
        assert registry["records"]["a"]["state"] == store.SET_ASIDE
    else:
        assert registry["records"]["a"] == row
    assert store.read_registry()["records"]["a"] == registry["records"]["a"], "a strict read has nothing to refuse"
    assert _finish("a", attempt) and _claimed() == ["a"]


@pytest.mark.parametrize("through", [(), ("shadow",)], ids=["on", "shadow first"])
def test_a_damaged_record_of_the_current_file_replaces_no_healthy_row(home, through):
    _switch(home, "on")
    assert _finish("a", _dispatch(home, "a"))
    _dispatch(home, "b")
    row = _bodies(home)["a"]
    _edit_file(home, "a", lambda record: record["terminal"].update(status="edited"))
    for mode in through:
        _switch(home, mode)
        for _ in range(2):
            _locked_read(home)
        assert _bodies(home)["a"] == row
    _switch(home, "on")
    _locked_read(home)
    assert _bodies(home)["a"] == row == _file(home)["a"] and _bodies(home) == _file(home)
    assert _claimed() == ["a"]


@pytest.mark.parametrize("through", [(), ("shadow",)], ids=["on", "shadow first"])
@pytest.mark.parametrize("ended", [False, True], ids=["still running", "ended in off"])
def test_a_unit_behind_a_damaged_record_runs_again_only_if_it_cannot_have_ended(home, ended, through):
    _switch(home, "on")
    attempt = _dispatch(home, "a", runtime="in_process")
    _switch(home, "off")
    if ended:
        assert _finish("a", attempt)
        store.acknowledge("a:terminal:g0", outcome="delivered")
    _edit_file(home, "a", lambda record: record.update(note="damaged"))
    for mode in through:
        _switch(home, mode)
        for _ in range(2):
            _locked_read(home)
    _switch(home, "on")
    assert _rerun() == ([] if ended else ["a"])
    assert _file(home)["a"]["state"] == (store.SET_ASIDE if ended else "running") and _bodies(home) == _file(home)
    assert "_invalid_record_ids" not in _locked_read(home)
    assert _finish("a", _bodies(home)["a"]["attempt"]["attempt_id"]), "a late result is taken"


def test_a_restored_backup_is_not_answered_from_the_rows_read_before_it(home):
    """The order in docs/dev/delegate-background-on-kanban-runtime.md 5.3a, in a process that stays up."""
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    backup = store.registry_path(home).read_bytes()
    assert _finish("a", attempt)
    assert store.read_registry()["records"]["a"]["state"] == "done"
    _switch(home, "off")
    store.registry_path(home).write_bytes(backup)
    db = home / "state" / "delegation_units.db"
    db.rename(db.with_suffix(".moved"))
    _switch(home, "on")
    assert store.mark_submitted("a", attempt), "imports at the revision that was read before"
    assert store.read_registry()["records"]["a"]["state"] == "running" and _claimed() == []
    assert _bodies(home) == _file(home) and _file(home)["a"]["state"] == "running"


def _fail_row_writes(patch):
    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    patch.setattr(units, "_replace", full)


@pytest.mark.parametrize("then", ["on", "shadow", "dropped in off"])
def test_a_failed_row_write_does_not_undo_a_unit_that_came_back(home, completions, monkeypatch, then):
    _switch(home, "on")
    first = _dispatch(home, "a", runtime="in_process")
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _dispatch(home, "new")
    assert _sql(home, "SELECT delegation_id FROM delegation_units WHERE in_file = 0") == [("a",)]
    _switch(home, "on")
    with monkeypatch.context() as patch:
        _fail_row_writes(patch)
        assert (second := store.supersede_attempt("a", first))
    if then == "dropped in off":
        _switch(home, "off")
        assert _finish("a", second)
        store.acknowledge("a:terminal:g0", outcome="delivered")
        with store.locked_registry() as registry:
            del registry["records"]["a"]
        _switch(home, "on")
        assert "a" not in _locked_read(home)["records"] and _claimed() == []
    else:
        _switch(home, then)
        assert _locked_read(home)["records"]["a"]["attempt"]["attempt_id"] == second
        assert _finish("a", second)
    assert _bodies(home) == _file(home)


def test_a_result_that_shadow_took_from_the_rows_is_not_delivered_twice(home, completions, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "a", runtime="in_process")
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _held_result(home, monkeypatch)
    with monkeypatch.context() as patch:
        _fail_row_writes(patch)
        assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a"
    _switch(home, "off")
    store.acknowledge("a:terminal:g0", outcome="delivered")
    with store.locked_registry() as registry:
        del registry["records"]["a"]
    _switch(home, "on")
    assert _rerun() == [] and _claimed() == [] and _bodies(home) == _file(home) == {}


def test_shadow_killed_after_the_file_keeps_the_units_it_lacks(home, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "a")
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _dispatch(home, "new")
    with monkeypatch.context() as patch:
        _fail_row_writes(patch)
        _dispatch(home, "other")
    _switch(home, "on")
    assert set(_locked_read(home)["records"]) == {"a", "new", "other"} and _bodies(home) == _file(home)


def _disk_full(patch):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")
    patch.setattr(spill, "atomic_json_write", full)


def test_a_result_whose_record_could_not_be_saved_is_not_called_safe(home, completions, monkeypatch, caplog):
    _refused_by_an_unstamped_file(home, monkeypatch)
    _forget_records()
    monkeypatch.setattr(held, "_reported", {})
    with monkeypatch.context() as patch:
        _disk_full(patch)
        for _ in range(2):
            assert _drain(home) == 0
    _drain(home)
    lines = [r.message for r in caplog.records if "async_delegation_results_held" in r.message]
    assert len(lines) == 2 and "count=2 need_database=2" in lines[0] and "Do not move delegation_units.db away" in lines[0]
    assert "count=2 need_database=0" in lines[1] and "Do not move" not in lines[1]
    (home / "state" / "delegation_units.db").unlink()
    assert _drain(home) == 2 and never_lost._unclaimed() == []


def test_a_lost_units_result_is_delivered_when_only_its_record_cannot_be_saved(home, completions, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "a")
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _held_result(home, monkeypatch)
    with monkeypatch.context() as patch:
        _disk_full(patch)
        assert _drain(home) == 1
    assert completions.get_nowait()["summary"] == "a" and never_lost._unclaimed() == []


def test_a_result_the_registry_refuses_without_an_error_keeps_its_units_record(home, completions, monkeypatch):
    """``shadow``: the file lost the unit, so the write answers None. The database goes before the first drain."""
    _switch(home, "on")
    _dispatch(home, "a")
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _held_result(home, monkeypatch)
    (home / "state" / "delegation_units.db").unlink()
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a" and never_lost._unclaimed() == []


@pytest.mark.parametrize("in_file", ["an earlier attempt", "damaged", "the same attempt"])
def test_a_held_result_that_the_file_would_refuse_needs_the_database(home, completions, monkeypatch, caplog, in_file):
    _switch(home, "on")
    attempt = _dispatch(home, "a", runtime="in_process")
    copy = json.loads(store.registry_path(home).read_text(encoding="utf-8"))
    if in_file == "an earlier attempt":
        assert store.supersede_attempt("a", attempt)
    else:
        assert store.mark_submitted("a", attempt)
    del copy[units.STAMP]
    if in_file == "damaged":
        copy["records"]["a"]["note"] = "damaged"
    store.registry_path(home).write_text(json.dumps(copy), encoding="utf-8")
    monkeypatch.setattr(held, "_reported", {})
    _held_result(home, monkeypatch)
    assert _drain(home) == 0
    (line,) = [r.message for r in caplog.records if "async_delegation_results_held" in r.message]
    safe = in_file == "the same attempt"
    assert f"count=1 need_database={0 if safe else 1} " in line and ("Do not move" in line) is not safe
    if safe:
        _switch(home, "off")
    else:  # the way out that is left: the rows' units go on
        store.registry_path(home).unlink()
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a" and never_lost._unclaimed() == []


@pytest.mark.parametrize("in_file", ["an earlier attempt", "damaged", "the same attempt", "nothing"])
def test_a_saved_record_does_not_make_a_result_safe_that_the_file_would_refuse(home, completions, monkeypatch, caplog, in_file):
    """The waiting file has the unit's record (``lost_unit``), which counts only while the JSON file lacks the unit."""
    _switch(home, "on")
    _dispatch(home, "a", runtime="in_process")
    earlier = store.registry_path(home).read_text(encoding="utf-8")
    assert _rerun() == ["a"]
    data = json.loads(earlier if in_file == "an earlier attempt" else store.registry_path(home).read_text(encoding="utf-8"))
    assert data["records"]["a"]["attempt"]["generation"] == (0 if in_file == "an earlier attempt" else 1)
    del data[units.STAMP]
    if in_file == "damaged":
        data["records"]["a"]["note"] = "damaged"
    elif in_file == "nothing":
        del data["records"]["a"]
    store.registry_path(home).unlink()
    _switch(home, "shadow")
    _held_result(home, monkeypatch)
    (waiting,) = never_lost._undelivered()
    assert "lost_unit" in json.loads(waiting.read_text(encoding="utf-8"))
    _switch(home, "on")
    if in_file == "the same attempt":  # what makes ``on`` refuse the file is another unit, which it lacks
        _dispatch(home, "b")
    store.registry_path(home).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(held, "_reported", {})
    assert _drain(home) == 0
    (line,) = [r.message for r in caplog.records if "async_delegation_results_held" in r.message]
    safe = in_file in ("the same attempt", "nothing")
    assert f"count=1 need_database={0 if safe else 1} " in line and (waiting.name in line) is not safe
    if safe:
        _switch(home, "off")
    else:
        store.registry_path(home).unlink()
    assert _drain(home) == 1 and completions.get_nowait()["summary"] == "a" and never_lost._unclaimed() == []


@pytest.mark.parametrize("mode, count", [("off", 0), ("on", 1)])
def test_off_never_says_that_an_unreadable_waiting_file_needs_the_database(home, monkeypatch, caplog, mode, count):
    _switch(home, "on")
    _dispatch(home, "a")
    _switch(home, mode)
    path = store.registry_path(home)
    waiting = spill.spill_path(path, "a")
    waiting.parent.mkdir()
    waiting.write_text("half a res", encoding="utf-8")
    monkeypatch.setattr(held, "_reported", {})
    held.report(path, [(waiting, {}, store.RegistryError("refused"))])
    assert f"need_database={count} " in caplog.text and ("do not switch to 'off'" in caplog.text) is bool(count)


def test_only_a_holder_of_the_registry_lock_lets_sqlite_open_the_database(home, monkeypatch):
    """SQLite locks a database to read, open and close it: a process stopped there blocked every writer."""
    _switch(home, "on")
    path = store.registry_path(home)
    store.write_for_tests({"schema_version": 1, "updated_at": 0.0, "records": {"stub": _big_done_record("stub", 600_000)}}, home)
    with store.locked_registry(home) as registry:
        assert store._offload_oversized(registry, path) == 1
    _dispatch(home, "a")
    path.unlink()
    sidecars.sidecar_path(path, "stub").unlink()
    units._CACHE.clear()
    opened, real = [], sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda database, *a, **kw: opened.append(str(database)) or real(database, *a, **kw))
    with store.locked_registry(home, write=False, snapshot=True) as registry:
        assert list(registry["records"]) == list(store.read_registry()["records"]) == ["stub", "a"]
        assert store.canonical_terminal(registry, "stub", path=path)["execution_result"]["summary"] == "x" * 200_000
    assert units.lost_unit(path, "a", store.empty_registry(), store._ROW_RULES)["record"]["state"] == "running"
    assert set(opened) == {":memory:"}


@pytest.mark.parametrize("log", ["delegation_units.db-wal", "delegation_units.db-journal"])
def test_a_reader_without_the_lock_takes_the_file_beside_a_half_written_database(home, log):
    _switch(home, "on")
    _dispatch(home, "a")
    (home / "state" / log).write_bytes(b"")  # a connection that has written nothing
    store.registry_path(home).rename(home / "moved")
    assert list(store.read_registry()["records"]) == ["a"]
    (home / "moved").rename(store.registry_path(home))
    (home / "state" / log).write_bytes(b"half a commit")
    assert list(store.read_registry()["records"]) == ["a"]
    store.registry_path(home).unlink()
    with pytest.raises(store.RegistryError):
        store.read_registry()


@pytest.mark.parametrize("before", ["on", "shadow"])
def test_off_names_once_each_unfinished_unit_that_only_the_rows_know(home, completions, monkeypatch, caplog, before):
    def left():
        return [r for r in caplog.records if "left_behind" in r.message]
    _switch(home, "on")
    attempts = {did: _dispatch(home, did) for did in ("a", "ended")}
    assert _finish("ended", attempts["ended"])
    store.registry_path(home).unlink()
    if before == "shadow":
        _switch(home, "shadow")
        _dispatch(home, "in both")
    _switch(home, "off")
    _dispatch(home, "new")
    for _ in range(2):
        assert _drain(home) == 0
    (line,) = left()
    assert line.levelname == "WARNING" and "delegation_id=a " in line.message
    _held_result(home, monkeypatch)
    assert _drain(home) == 0 and len(left()) == 1
    (unclaimed,) = never_lost._unclaimed()
    assert str(unclaimed) in line.message, "it says where the result will be"
    _switch(home, "on")
    _locked_read(home)
    _switch(home, "off")
    store.registry_path(home).unlink()
    _drain(home)
    assert sorted(re.search(r"delegation_id=(.+?) state", r.message)[1] for r in left()[1:]) == sorted(
        ["a", "new", *(["in both"] if before == "shadow" else [])]), "asked again after the next switch"


def test_off_reads_no_registry_once_the_rows_were_asked(home, monkeypatch):
    _switch(home, "on")
    _dispatch(home, "a")
    _switch(home, "off")
    read, real = [], store._load_json
    monkeypatch.setattr(store, "_load_json", lambda *a, **kw: read.append(a) or real(*a, **kw))
    _drain(home)
    assert len(read) == 1 and units._left_marker(store.registry_path(home)).exists()
    for _ in range(2):
        _drain(home)
    assert len(read) == 1


def test_off_says_when_it_cannot_read_the_rows(home, caplog):
    _switch(home, "on")
    _dispatch(home, "a")
    _damage(home)
    _switch(home, "off")
    for _ in range(2):
        _drain(home)
    assert caplog.text.count("delegation_units_left_behind") == 1 and "cannot be read" in caplog.text


def test_a_record_no_reader_may_use_does_not_stop_the_drain_in_off(home, completions, monkeypatch):
    _switch(home, "on")
    attempt = _dispatch(home, "b")
    path = store.registry_path(home)
    backup = path.read_bytes()
    data = json.loads(backup)
    data["records"]["a"] = {**data["records"]["b"], "delegation_id": "a", "state": []}
    path.write_text(json.dumps(data), encoding="utf-8")
    _switch(home, "shadow")
    _locked_read(home)
    assert _bodies(home)["a"]["state"] == []
    _switch(home, "off")
    path.write_bytes(backup)
    monkeypatch.setattr(store, "LOCK_TIMEOUT_SECONDS", 0.2)
    never_lost._spill("b", attempt, monkeypatch)
    assert _drain(home) == 1 and completions.get_nowait()["delegation_id"] == "b"


def test_off_says_when_a_killed_writer_left_its_log(home, caplog):
    _switch(home, "on")
    _dispatch(home, "a")
    _switch(home, "off")
    log = home / "state" / "delegation_units.db-wal"
    log.write_bytes(b"half a commit")
    _drain(home)
    assert "left_behind" not in caplog.text, "a live writer: asked again"
    os.utime(log, (time.time() - 2 * units.LOG_OF_A_KILLED_WRITER_S,) * 2)
    for _ in range(2):
        _drain(home)
    assert caplog.text.count("delegation_units_left_behind") == 1


@pytest.mark.parametrize("reason", ["registry_cap", "registry_busy"])
def test_a_refusal_that_is_no_registry_fault_reads_no_registry(home, monkeypatch, reason):
    read = []
    for name in ("locked_registry", "_load", "_load_json"):
        monkeypatch.setattr(store, name, lambda *a, _name=name, **kw: read.append(_name))
    assert held.registry_refusal(reason, store.registry_path(home)) == {
        "status": "rejected", "reason": reason, "error": "Durable async delegation registry unavailable; no children started."}
    assert read == []


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("error", [KeyError, AttributeError])
def test_a_failed_refresh_of_the_read_cache_does_not_fail_the_write(home, monkeypatch, mode, error):
    _switch(home, mode)
    attempt = _dispatch(home, "a")
    real = store._load_json

    def refresh_fails(*args, trusted_records=None, **kwargs):
        if trusted_records is not None:
            raise error("refresh")
        return real(*args, **kwargs)
    monkeypatch.setattr(store, "_load_json", refresh_fails)
    assert store.mark_submitted("a", attempt)
    assert _submitted(store.read_registry()["records"]["a"])
