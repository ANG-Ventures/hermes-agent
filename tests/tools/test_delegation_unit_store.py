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
from tests.tools import test_delegation_unit_worker as worker_tests
from tests.tools.test_async_delegation_lock_contention import _big_done_record
from tests.tools.test_delegation_unit_worker import _spec
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw
from tools.delegate_detached import _acquire_session_db
from tools.delegation_store import sidecars, spill, units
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


def _spawn_unit():
    root = Path(duw.__file__).resolve().parents[1]
    return subprocess.Popen([sys.executable, "-c", _UNIT], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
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
            run = _spawn_unit()
            out, _ = run.communicate(timeout=240)
            assert holder.poll() is None, "the lock was held for the unit's whole life"
        finally:
            holder.kill()
            holder.communicate()
            run.kill()
        assert run.returncode == 0, out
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
    assert strays <= {"cache", "schema_columns.json"}, "only the backend's own schema cache sits beside the store"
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


def _dispatch(home, did):
    record, why = store.persist_dispatch(delegation_id=did, durable_spec=_spec(home), boot_id="100:1.0",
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
    path = _every_kind_of_record(home)
    with store.locked_registry(home, write=False) as registry:
        as_before = registry
    _switch(home, "on")
    with caplog.at_level("INFO"):
        for _ in range(2):
            with store.locked_registry(home, write=False) as registry:
                assert registry == as_before
    assert caplog.text.count("delegation_units_imported") == 1 and "delegation_units_repaired" not in caplog.text
    rows, records = _bodies(home), _file(home)
    assert len(rows) == store.MAX_REGISTRY_RECORDS + 5 and list(rows) == list(records)
    for did, record in records.items():
        assert json.dumps(rows[did], sort_keys=True) == json.dumps(record, sort_keys=True), did
    assert set(registry["_invalid_record_ids"]) == {"damaged", "text"}
    units._CACHE.clear()  # another process: from the rows alone
    with store.locked_registry(home, write=False) as registry:
        assert registry == as_before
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
    with closing(sqlite3.connect(home / "state" / "delegation_units.db")) as conn, conn:  # b's row, had it been written
        conn.execute("UPDATE delegation_units SET body = json_set(body, '$.updated_at', 1.0) WHERE delegation_id = 'b'")
    _switch(home, "on")
    assert list(store.read_registry()["records"]) == ["a", "c"]
    with store.locked_registry(write=False) as registry:
        assert registry["records"]["a"]["state"] == "done"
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
    assert store.mark_submitted("a", attempt) and "delegation_units_shadow_failed" in caplog.text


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
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute("BEGIN IMMEDIATE")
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


def test_a_reader_without_the_lock_gets_the_file_while_the_database_is_locked(home):
    _switch(home, "on")
    _dispatch(home, "a")
    with _locked_database(home, "exclusive"):
        assert list(store.read_registry()["records"]) == ["a"]
        store.registry_path(home).unlink()
        with pytest.raises(store.RegistryError):
            store.read_registry()


_DAMAGE = {
    "delegation_units_meta": {
        "head": ["[1]", "5", "null", "{", "", b"\xff\x00", "[" * 200_000, '{"_invalid_record_ids": ["a"], "records": 1}'],
        "rev": ["abc", "", 1.5, -1, 2 ** 63 - 1, b"\xff"], "store_id": [5, b"\xff"], "units": ["x", 0, 7],
        "json_sha256": ["x", 5, b"\xff"], None: ["DELETE FROM delegation_units_meta"]},
    "delegation_units": {
        "body": ["{", "", "[1]", "null", "5", "{}", '"text"', b"\xff\x00", 5, "[" * 200_000,
                 '{"delegation_id": "a", "state": "running"}', '{"delegation_id": "a", "state": 5, "outbox": 5}'],
        "delegation_id": ["zzz", b"\xff"], "rev": ["abc", -5, 1.5, b"\xff"],
        None: ["DELETE FROM delegation_units WHERE delegation_id = 'a'"]},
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


@pytest.mark.parametrize("why", ["retention", "cap"])
def test_a_unit_that_finished_while_the_switch_was_off_does_not_run_again(home, monkeypatch, why):
    """Its row still says ``running``; the file has dropped it since, finished and delivered."""
    _switch(home, "on")
    attempt = _dispatch(home, "a")
    _switch(home, "off")
    store.append_terminal("a", attempt, {"status": "completed", "summary": "x"}, "completed")
    store.acknowledge("a:terminal:g0", outcome="delivered")
    if why == "cap":
        monkeypatch.setattr(store, "MAX_REGISTRY_RECORDS", 2)
        _dispatch(home, "b")
    else:
        later = time.time() + 8 * DAY
        monkeypatch.setattr(store.time, "time", lambda: later)
    _dispatch(home, "c")
    assert "a" not in _file(home) and _bodies(home)["a"]["state"] == "running"
    _switch(home, "on")
    with store.locked_registry() as registry:
        assert "a" not in registry["records"]
    assert "a" not in _bodies(home) and _bodies(home) == _file(home)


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
