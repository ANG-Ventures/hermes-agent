"""Fork store behaviour that parity slice 3 carried into ``persistence/`` with no test (the ledger's NO-GUARD lines
07, 08, 23 and 44; card t_b61ffeec). Each case names the edit that turns it red."""

import json
import logging
import sqlite3
import time

import pytest

from gateway.routing_identity import SessionKeyConflict
from persistence.conversation.messages import DelegationDelivery, TranscriptRead
from persistence.sqlite.admin import _backup
from persistence.sqlite.conversation._store.sessions import update_system_prompt
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.fixture()
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as handle:
        yield handle


def _cell(store, sql, *params):
    return raw_holder(store)._read_all(sql, params)[0][0]


# RED: _append_detached_result: delete the ``_bump_effective_last_active_for_message`` call.
def test_a_detached_result_moves_its_conversation_up_the_recent_list(store):
    seed_session(store, "root", "discord", end_reason="compression")
    seed_session(store, "tip", "discord", parent_session_id="root")
    raw_holder(store)._execute_write(lambda conn: conn.execute("UPDATE sessions SET effective_last_active = 5"))
    before = time.time()
    store.messages.append_delegation_delivery("tip", DelegationDelivery("done", {"delegation_id": "d1"}))
    assert _cell(store, "SELECT effective_last_active FROM sessions WHERE id = 'root'") >= before


# RED: _row_to_message_dict or read_transcript stops passing ``preserve_unparseable_tool_calls``: the auto-resume gate
# would read a damaged tool call as "this turn called nothing".
def test_a_damaged_tool_call_is_told_apart_from_no_tool_call(store):
    seed_session(store, "s", "discord")
    seed_messages(store, "s", {"role": "assistant", "content": "x", "tool_calls": [{"id": "c1"}]})
    raw_holder(store)._execute_write(lambda conn: conn.execute("UPDATE messages SET tool_calls = '[{broken'"))
    (row,) = store.messages.read_transcript("s", TranscriptRead(preserve_unparseable_tool_calls=True))
    assert row.as_wire_row()["tool_calls"] == {"unparseable": True}
    (row,) = store.messages.read_transcript("s")
    assert not row.as_wire_row().get("tool_calls")


# RED: sweep_desktop_auto_resume_state: either DELETE removed, or its comparison reversed.
def test_the_desktop_resume_sweep_drops_only_what_expired(store):
    for sid in ("old", "live"):
        seed_session(store, sid, "desktop")

    def seed(conn):
        for table, column in (("desktop_resume_markers", "expires_at"), ("desktop_resume_breakers", "updated_at")):
            required = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                        if (row[3] or row[5]) and row[1] not in ("session_id", column)]
            for sid, at in (("old", 100.0), ("live", 9_000.0)):
                names = ["session_id", column, *required]
                conn.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                             (sid, at, *[1] * len(required)))
    raw_holder(store)._execute_write(seed)
    assert store.fork.sweep_desktop_auto_resume_state(ttl_seconds=1_000, now=8_000.0) == 2
    for table in ("desktop_resume_markers", "desktop_resume_breakers"):
        assert [row[0] for row in raw_holder(store)._read_all(f"SELECT session_id FROM {table}")] == ["live"]


# RED: update_system_prompt: delete the warning.
def test_clearing_a_stored_system_prompt_is_logged_with_its_caller(store, caplog):
    seed_session(store, "s", "discord")
    with caplog.at_level(logging.WARNING):
        update_system_prompt(raw_holder(store), "s", "prompt")
        assert not caplog.records
        update_system_prompt(raw_holder(store), "s", None)
    (record,) = [r for r in caplog.records if "system_prompt=NULL" in r.getMessage()]
    assert "session s" in record.getMessage() and record.stack_info


def _route(session_id, chat="c1"):
    return json.dumps({"session_id": session_id, "origin": {"platform": "discord", "chat_id": chat}})


OLD_KEY, NEW_KEY = "agent:main:discord:group:c1", "agent:main:discord:channel:c1"


# RED: replace_routing_entries: ``retired_keys`` not passed to ``_assert_unique_gateway_routes``.
def test_only_a_named_alias_may_be_replaced_by_another_key_of_its_chat(store):
    store.routing.upsert_routing_entry(OLD_KEY, _route("s"))
    with pytest.raises(SessionKeyConflict):
        store.routing.replace_routing_entries({NEW_KEY: _route("s")})
    assert set(store.routing.load_routing_entries()) == {OLD_KEY}
    store.routing.replace_routing_entries({NEW_KEY: _route("s")}, retired_keys=[OLD_KEY])
    assert set(store.routing.load_routing_entries()) == {NEW_KEY}


# RED: _gateway_route_snapshot_current returning True without comparing (a route saved between the check outside the
# writer and the write is missed), or the timings no longer written.
def test_a_route_saved_after_the_precheck_is_still_a_conflict(store, monkeypatch):
    from persistence.sqlite.gateway import routing

    timings = {}
    store.routing.upsert_routing_entry("agent:main:discord:group:c2", _route("t", "c2"), timings=timings)
    assert timings["route_check_mode"] == "snapshot"
    assert {"route_precheck_s", "route_check_s", "route_sql_s"} <= timings.keys()

    precheck = routing._prevalidate_gateway_route

    def then_another_process_saves(holder, entries, scope):
        snapshot = precheck(holder, entries, scope)
        holder._execute_write(lambda conn: conn.execute(
            "INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) VALUES ('', ?, ?, 0)",
            (OLD_KEY, _route("s"))))
        return snapshot
    monkeypatch.setattr(routing, "_prevalidate_gateway_route", then_another_process_saves)
    with pytest.raises(SessionKeyConflict):
        store.routing.upsert_routing_entry(NEW_KEY, _route("s"))
    assert NEW_KEY not in store.routing.load_routing_entries()


# RED: _safe_copy_db built without ``_copy_progress_guard``.
def test_a_store_copy_stops_when_the_progress_guard_gives_up(tmp_path, monkeypatch):
    source = tmp_path / "state.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 4000,)] * 500)
    conn.close()

    def guard(src, timeout_seconds):
        assert (src, timeout_seconds) == (source, 7.0)

        def give_up(*_progress):
            raise TimeoutError("stalled")
        return give_up
    monkeypatch.setattr(_backup, "_copy_progress_guard", guard)
    target = tmp_path / "copy.db"
    assert _backup._safe_copy_db(source, target, timeout_seconds=7.0) is False
    assert not target.exists()


# RED: _restore_db_pages: either macOS durability call removed.
def test_a_restore_writes_through_the_macos_barrier(tmp_path, monkeypatch):
    called = []
    for name in ("_apply_macos_checkpoint_barrier", "_enforce_macos_synchronous_full"):
        monkeypatch.setattr(_backup, name, lambda conn, name=name: called.append(name))
    for name, value in (("state.db", 1), ("snap.db", 2)):
        with sqlite3.connect(tmp_path / name) as conn:
            conn.execute("CREATE TABLE t (x)")
            conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.close()
    assert _backup._restore_db_pages(tmp_path / "snap.db", tmp_path / "state.db")
    assert called == ["_apply_macos_checkpoint_barrier", "_enforce_macos_synchronous_full"]
    with sqlite3.connect(tmp_path / "state.db") as conn:
        assert conn.execute("SELECT x FROM t").fetchall() == [(2,)]
    conn.close()
