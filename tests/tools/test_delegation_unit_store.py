"""``delegation.unit_store: own``: a kanban unit writes its children to its own file (t_ea359681).

The runner is the real one in its own process, with a real ``AIAgent`` child against a loopback model.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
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
from tests.tools import test_delegation_unit_worker as worker_tests
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw
from tools.delegate_detached import _acquire_session_db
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
