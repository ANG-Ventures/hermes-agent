"""A transcript write refused on a busy ``state.db``: it waits the transcript patience first, and its error names that
write and who held the lock, not the last lock timeout of the process (an activity stamp's, on 2026-12-26)."""

import sqlite3
import threading

import pytest

from persistence import StoreContention
from persistence.conversation.messages import NewMessage
from persistence.sqlite._state import lockowners
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle

CALL = {"id": "call-1", "type": "function", "function": {"name": "f", "arguments": "{}"}}


@pytest.fixture
def store(tmp_path):
    handle = storage_handle(tmp_path)
    seed_session(handle, "s", "cli")
    handle.messages.append_batch("s", [NewMessage(
        role="assistant", content="", tool_calls=(CALL,), message_uid="req", tool_call_uids={"call-1": "uid"})])
    assert handle.coordination.try_acquire_turn_lease(session_id="s", holder="turn", ttl_seconds=300.0)
    yield handle
    handle.close()


def _start_tool(store):
    return store.messages.record_tool_attempt(
        "s", message_uid="req", call_id="call-1", call_uid="uid", attempt_uid="a", turn_lease_holder="turn")


def test_a_tool_start_outlasts_a_lock_held_past_the_ordinary_patience(store, tmp_path):
    """1/100 scale: ordinary writes give up after 0.2 s (20 s); the lock is held for 0.6 s."""
    holder = raw_holder(store)
    holder._WRITE_PATIENCE_S = 0.2
    holder._conn.execute("PRAGMA busy_timeout=10")  # else one BEGIN waits 1 s inside SQLite, past the patience
    other = sqlite3.connect(tmp_path / "state.db", isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.6, lambda: other.execute("ROLLBACK"))
    release.start()
    try:
        assert _start_tool(store)
    finally:
        release.join()
        other.close()


def test_a_refused_write_names_itself_and_its_holder_not_an_earlier_timeout(store, tmp_path, monkeypatch):
    holder = raw_holder(store)
    holder._TRANSCRIPT_WRITE_PATIENCE_S = 0.2
    who = ["PID 1 (held the heartbeat up)"]
    monkeypatch.setattr(lockowners, "state_db_write_lock_holders", lambda _path: list(who))
    other = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            holder._write_sql("UPDATE sessions SET title = title", patience_s=0.05)
        who[:] = ["PID 2 (held the tool start up)"]
        with pytest.raises(StoreContention) as refused:
            _start_tool(store)
    finally:
        other.close()
    wait = refused.value.lock_wait
    assert wait.write == "record_tool_attempt" and wait.waited_s >= 0.2
    assert "PID 2" in wait.holder and "PID 1" not in wait.holder


def test_a_write_refused_by_this_process_names_the_thread_that_held_it(store):
    holder = raw_holder(store)
    holder._TRANSCRIPT_WRITE_PATIENCE_S = 0.2
    held, release = threading.Event(), threading.Event()

    def slow_write(_conn):
        held.set()
        release.wait(10)

    sibling = threading.Thread(target=lambda: holder._execute_write(slow_write), name="sibling-child")
    sibling.start()
    try:
        assert held.wait(5)
        with pytest.raises(StoreContention) as refused:
            _start_tool(store)
    finally:
        release.set()
        sibling.join(5)
    wait = refused.value.lock_wait
    assert wait.write == "record_tool_attempt"
    assert "sibling-child" in wait.holder and "slow_write" in wait.holder
