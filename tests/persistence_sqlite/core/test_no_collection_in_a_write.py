"""t_ab37987a: a garbage collection that falls due inside a state.db write runs after it, not under the lock."""

import gc
import os
import threading

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.gc_hold import automatic_collection_held


@pytest.fixture
def db(tmp_path):
    d = StoreHolder(tmp_path / "state.db")
    yield d
    d.close()


@pytest.fixture
def collections():
    """Every automatic collection from here on; the collector is due after 50 new objects."""
    seen, before, was_on = [], gc.get_threshold(), gc.isenabled()

    def note(phase, info):
        if phase == "start":
            seen.append(info["generation"])
    gc.enable()
    gc.set_threshold(50, 2, 2)
    gc.callbacks.append(note)
    yield seen
    gc.callbacks.remove(note)
    gc.set_threshold(*before)
    if not was_on:
        gc.disable()


def _allocate():
    return [[i] for i in range(5000)]


def test_a_collection_due_in_a_write_runs_after_the_commit(db, collections):
    def write(conn):
        collections.clear()
        kept = _allocate()
        other = threading.Thread(target=_allocate)  # the collector stops every thread, whoever sets it off
        other.start()
        other.join()
        conn.execute("INSERT INTO state_meta(key, value) VALUES ('k', ?)", (str(len(kept)),))
        return list(collections)

    assert db._execute_write(write) == []
    _allocate()
    assert collections


def test_overlapping_writes_and_a_failed_one_leave_collection_on(db, collections):
    def fail(conn):
        raise ValueError("no")

    with automatic_collection_held():
        with pytest.raises(ValueError):
            db._execute_write(fail)
        assert not gc.isenabled()  # the outer hold is still open
    assert gc.isenabled()


def test_a_process_that_runs_without_collection_keeps_it_off(db, collections):
    gc.disable()
    db._execute_write(lambda conn: None)
    assert not gc.isenabled()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_fork_child_collects_again(collections):
    with automatic_collection_held():
        pid = os.fork()
        if pid == 0:
            os._exit(0 if gc.isenabled() else 1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
