"""Activity stamps share one write: a busy writer mutex holds up one stamping thread, not every turn, and loses none."""

import threading
import time

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.write import WriterMutexTimeout
from persistence.sqlite.conversation._store.sessions import (
    clear_session_activity_labels, create_session, get_session, touch_session_activity,
)
from tests.waiting import wait_until

SESSIONS = [f"s{i}" for i in range(6)]


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    for session_id in SESSIONS:
        create_session(handle, session_id, "test")
    yield handle
    handle.close()


def _labels(db):
    return [get_session(db, session_id)["last_activity_description"] for session_id in SESSIONS]


def _queue_one_writer(db, session_id, at):
    """A thread that waits for the held writer mutex to write *session_id*'s stamp."""
    thread = threading.Thread(target=touch_session_activity, args=(db, session_id, at), kwargs={"description": "first"})
    thread.start()
    wait_until(lambda: db._activity_stamps._writer.locked(), timeout=5)
    return thread


def test_stamps_behind_a_busy_writer_do_not_wait_and_all_land_in_its_write(db, monkeypatch):
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 30.0)
    at = time.time() + 10
    with db._lock:
        writer = _queue_one_writer(db, SESSIONS[0], at)
        writes_before = db._write_count
        for session_id in SESSIONS[1:]:  # on this thread: a stamp that waited for the mutex would never return
            touch_session_activity(db, session_id, at, description="working")
    writer.join(10)
    assert not writer.is_alive()
    assert _labels(db) == ["first"] + ["working"] * 5
    assert db._write_count - writes_before == 1


def test_a_refused_stamp_lands_with_the_next_one(db, monkeypatch):
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 0.05)
    at = time.time() + 10
    with db._lock, pytest.raises(WriterMutexTimeout):
        touch_session_activity(db, SESSIONS[0], at, description="refused")
    touch_session_activity(db, SESSIONS[1], at, description="next")
    assert _labels(db)[:2] == ["refused", "next"]


def test_a_turn_end_clears_a_stamp_still_waiting_to_be_written(db, monkeypatch):
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 0.05)
    with db._lock, pytest.raises(WriterMutexTimeout):
        touch_session_activity(db, SESSIONS[0], time.time() + 10, description="executing tool")
    clear_session_activity_labels(db, SESSIONS[0])
    touch_session_activity(db, SESSIONS[1], time.time() + 10, description="next")
    assert not _labels(db)[0]


def test_a_turn_end_clears_a_stamp_whose_write_is_under_way(db, monkeypatch):
    """The labels still read empty while the stamp's write is open: the clear must not skip itself on that read."""
    monkeypatch.setattr(db, "_ACTIVITY_WRITE_PATIENCE_S", 30.0)
    stamped, finish = threading.Event(), threading.Event()
    execute_write = db._execute_write

    def slow(fn, **kw):
        def held(conn):
            fn(conn)
            stamped.set()
            assert finish.wait(10)
        return execute_write(held if fn.__name__ == "write" else fn, **kw)

    monkeypatch.setattr(db, "_execute_write", slow)
    writer = threading.Thread(target=touch_session_activity, args=(db, SESSIONS[0], time.time() + 10),
                              kwargs={"description": "executing tool"})
    writer.start()
    assert stamped.wait(10)
    clear = threading.Thread(target=clear_session_activity_labels, args=(db, SESSIONS[0]))
    clear.start()
    wait_until(lambda: SESSIONS[0] not in db._activity_stamps._waiting, timeout=5)
    finish.set()
    writer.join(10)
    clear.join(10)
    assert not _labels(db)[0]
