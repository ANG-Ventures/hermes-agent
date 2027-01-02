"""Write patience bounds the holder's in-process writer mutex wait without losing a write.

A write that cannot take ``StoreHolder._lock`` within its patience is refused before BEGIN with
:class:`WriterMutexTimeout`, which callers already treat as lock contention (retry or defer, never
damage). The cases pin it end to end:

* best-effort activity and lease-shaped writes give up inside their patience while the mutex is held;
* the refusal is classified as in-process contention, not a foreign SQLite writer;
* the refusal names the in-process holder (thread, call site, held-for) without SQL or values;
* queued token accounting that hits the refusal keeps the delta and applies it once the mutex frees.
"""

import logging
import os
import sqlite3
import threading
import time

import pytest

import process_identity
from persistence.sqlite._state import write as write_module
from persistence.sqlite._state.errors import classify_persistence_error
from persistence.sqlite._state.write import WriterMutexTimeout
from storage_errors import is_sqlite_lock_error
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session, get_session, touch_session_activity
from tests.waiting import wait_until


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, "owned", "test")
    yield handle
    handle.close()


def _hold_writer_mutex(db, hold_s):
    """Hold the writer mutex from a named thread through the real write path (a slow callback)."""
    held, release = threading.Event(), threading.Event()

    def slow_write(conn):
        held.set()
        release.wait(hold_s)
        conn.execute("UPDATE sessions SET title = ? WHERE id = ?", ("kept", "owned"))

    holder = threading.Thread(target=lambda: db._execute_write(slow_write), name="slow-transcript-writer")
    holder.start()
    assert held.wait(5), "holder never took the writer mutex"
    return holder, release


def _refresh_shaped_write(db):
    """A lease refresh's shape: one UPDATE through ``_execute_write`` with a short patience."""
    return db._execute_write(
        lambda conn: conn.execute("UPDATE sessions SET title = title WHERE id = ?", ("owned",)).rowcount > 0,
        patience_s=0.05,
    )


@pytest.mark.parametrize("operation", ["activity", "lease"])
def test_write_patience_bounds_local_mutex_wait(db, operation):
    entered = threading.Event()
    done = threading.Event()
    errors = []

    def write():
        entered.set()
        try:
            if operation == "activity":
                touch_session_activity(db, "owned", 123.0, description="receiving stream response")
            else:
                _refresh_shaped_write(db)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    db._lock.acquire()
    worker = threading.Thread(target=write, daemon=True)
    try:
        worker.start()
        assert entered.wait(5), "writer thread never started"
        completed_while_mutex_held = done.wait(2)
    finally:
        db._lock.release()
        worker.join(5)
    assert not worker.is_alive(), "test writer did not settle after releasing the mutex"
    assert completed_while_mutex_held, "observation/lease write ignored its patience while the Python mutex stayed held"
    assert len(errors) == 1 and isinstance(errors[0], sqlite3.OperationalError)
    assert "locked" in str(errors[0]).lower()


def test_refused_within_patience_and_classified_as_in_process_contention(db):
    holder, release = _hold_writer_mutex(db, hold_s=5)
    try:
        started = time.monotonic()
        with pytest.raises(WriterMutexTimeout) as raised:
            db._write_sql("UPDATE sessions SET title = ? WHERE id = ?", ("never", "owned"), patience_s=0.05)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        holder.join(5)
    assert elapsed < 0.25, f"a 0.05 s write waited {elapsed:.3f}s for the writer mutex"
    exc = raised.value
    # Existing callers retry/defer on the lock class: the refusal must stay inside it.
    assert isinstance(exc, sqlite3.OperationalError) and is_sqlite_lock_error(exc)
    assert classify_persistence_error(exc) == "locked"
    # ... but it is told apart from a foreign SQLite writer.
    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert "in-process" in str(exc)
    assert "another Hermes process" not in str(exc)
    assert get_session(db, "owned")["title"] == "kept"  # the refused write never ran


def test_refusal_names_the_in_process_holder_without_sql_or_values(db, caplog):
    holder, release = _hold_writer_mutex(db, hold_s=5)
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"), pytest.raises(WriterMutexTimeout):
            db._write_sql("UPDATE sessions SET title = ? WHERE id = ?", ("secret-title-value", "owned"),
                          patience_s=0.05)
    finally:
        release.set()
        holder.join(5)
    lines = [r.getMessage() for r in caplog.records if "writer mutex" in r.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    assert "slow-transcript-writer" in line  # holder thread
    assert "slow_write" in line  # holder call site (function name, not source text)
    assert "state.db" in line
    assert "held for" in line
    assert "secret-title-value" not in line and "UPDATE" not in line


def test_holder_record_is_cleared_after_release(db):
    holder, release = _hold_writer_mutex(db, hold_s=5)
    release.set()
    holder.join(5)
    db._write_sql("UPDATE sessions SET title = ? WHERE id = ?", ("after", "owned"), patience_s=0.05)
    assert get_session(db, "owned")["title"] == "after"
    assert getattr(db, "_writer_owner", None) is None


def test_queued_token_delta_survives_a_mutex_refusal(db, monkeypatch, caplog):
    """The token writer applies queued deltas with routine patience; a refusal must requeue, not drop."""
    caplog.set_level(logging.DEBUG, logger="hermes_state")
    for name in ("_WRITE_PATIENCE_S", "_TRANSCRIPT_WRITE_PATIENCE_S"):
        monkeypatch.setattr(db, name, 0.05)  # the holder sets its transcript patience per instance
    holder, release = _hold_writer_mutex(db, hold_s=5)
    try:
        db.queue_token_counts("owned", input_tokens=7, output_tokens=3, model="m")
        # Several 0.05 s attempts are refused while the mutex is held: wait for the first refusal to land.
        wait_until(lambda: any("requeued" in r.getMessage() for r in caplog.records), timeout=5.0,
                   what="a token-writer requeue")
        assert db._token_queue or db._token_writer_busy, "the refused delta left the queue"
    finally:
        release.set()
        holder.join(5)
    assert db.flush_token_counts(timeout=10.0)
    row = get_session(db, "owned")
    assert (row["input_tokens"], row["output_tokens"]) == (7, 3), "queued token delta was lost"


def test_a_refused_heartbeat_logs_nothing_and_does_not_use_up_the_warning_of_a_write_that_costs(db, caplog, monkeypatch):
    """A refused activity stamp waits for the next one. It was 275 of the 300 warnings of 2027-01-01, and each took
    the one line per 30 s from a refusal that delayed a turn."""
    monkeypatch.setattr(write_module, "_owner_logged_at", {})
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 0.05)
    at = time.time() + 10
    holder, release = _hold_writer_mutex(db, hold_s=5)
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            with pytest.raises(WriterMutexTimeout):
                touch_session_activity(db, "owned", at, description="working")
            after_heartbeat = [r.getMessage() for r in caplog.records if "writer mutex" in r.getMessage()]
            with pytest.raises(WriterMutexTimeout):
                _refresh_shaped_write(db)
    finally:
        release.set()
        holder.join(5)
    assert after_heartbeat == []
    assert len([r for r in caplog.records if "writer mutex" in r.getMessage()]) == 1
    create_session(db, "other", "test")
    touch_session_activity(db, "other", at, description="next")
    assert get_session(db, "owned")["last_activity_at"] == at  # kept, and written with the next stamp


@pytest.fixture()
def file_lock_held(db):
    """Another connection holds state.db's write lock, as another process would."""
    other = sqlite3.connect(db.db_path, isolation_level=None)
    db._conn.execute("PRAGMA busy_timeout=10")
    other.execute("BEGIN IMMEDIATE")
    yield other
    other.close()


def test_a_heartbeat_refused_by_the_file_lock_logs_nothing_and_is_written_with_the_next(
        db, file_lock_held, caplog, monkeypatch):
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 0.05)
    at = time.time() + 10
    with caplog.at_level(logging.WARNING):
        with pytest.raises(sqlite3.OperationalError, match="another Hermes process"):
            touch_session_activity(db, "owned", at, description="working")
        assert [r.getMessage() for r in caplog.records if "write lock" in r.getMessage()] == []
        with pytest.raises(sqlite3.OperationalError, match="another Hermes process"):
            _refresh_shaped_write(db)
    assert len([r for r in caplog.records if "write lock unavailable" in r.getMessage()]) == 1
    file_lock_held.execute("ROLLBACK")
    create_session(db, "other", "test")
    touch_session_activity(db, "other", at, description="next")
    assert get_session(db, "owned")["last_activity_at"] == at


@pytest.mark.parametrize("unit", ["", "deleg_0a1b2c3d"])
def test_both_writer_warnings_name_the_write_the_process_and_its_delegation_unit(db, file_lock_held, caplog, monkeypatch, unit):
    """The gateway and its delegation units write one agent.log."""
    monkeypatch.setattr(write_module, "_owner_logged_at", {})
    monkeypatch.setattr(process_identity, "_DELEGATION_ID", "")
    process_identity.name_delegation_unit(unit)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(sqlite3.OperationalError):
            _refresh_shaped_write(db)
        file_lock_held.execute("ROLLBACK")
        holder, release = _hold_writer_mutex(db, hold_s=5)
        try:
            with pytest.raises(WriterMutexTimeout):
                _refresh_shaped_write(db)
        finally:
            release.set()
            holder.join(5)
    lines = [r.getMessage() for r in caplog.records if "unavailable" in r.getMessage()]
    assert len(lines) == 2, lines
    who = f"pid {os.getpid()}, {unit})" if unit else f"pid {os.getpid()})"
    assert all(who in line for line in lines), lines
    assert all(" for test_writer_mutex_patience:_refresh_shaped_write" in line for line in lines), lines
