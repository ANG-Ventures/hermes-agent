"""A background delegation unit is not paused while it holds state.db's writer mutex (t_45dbc53f).

40 delegated children failed ``session_persistence_failed:locked`` in 8 days. The units that held the lock run in
macOS's Utility tier: on a busy Mac their long holds lasted 706 s in one hour on 1.9 s of CPU.
"""

import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import nullcontext

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import lockowners, write
from hermes_cli import kanban_lock_priority as klp

UTILITY, LIFTED = 1, 2


class _Kernel:
    """A thread at the Utility ceiling, as far as ``Lift`` asks the kernel about it."""

    policy = UTILITY

    def pthread_self(self):
        return 1

    def pthread_mach_thread_np(self, _thread):
        return 7

    def thread_info(self, _thread, _flavor, words, _count):
        words[5], words[11] = self.policy, klp.UTILITY_CEILING
        return 0

    def thread_policy_set(self, _thread, policy, _words, _count):
        self.policy = policy
        return 0


@pytest.fixture
def db(tmp_path):
    d = StoreHolder(tmp_path / "state.db")
    yield d
    d.close()


@pytest.fixture
def kernel(db, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kernel, words = _Kernel(), (ctypes.c_uint32 * 4)()
    monkeypatch.setattr(klp, "_darwin", lambda: klp._Darwin(kernel, words, words))
    klp._switched_off.cache_clear()
    yield kernel
    klp._switched_off.cache_clear()


class _Lock:
    """The holder's mutex, noting the thread's policy at each release."""

    def __init__(self, lock, kernel):
        self._lock, self._kernel, self.released_at = lock, kernel, []

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self.released_at.append(self._kernel.policy)
        self._lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_exc):
        self.release()


def test_a_write_is_lifted_until_the_mutex_is_free(db, kernel, monkeypatch):
    lock = _Lock(db._lock, kernel)
    monkeypatch.setattr(db, "_lock", lock)
    assert db._execute_write(lambda _conn: kernel.policy) == LIFTED
    assert lock.released_at == [LIFTED] and kernel.policy == UTILITY


@pytest.mark.parametrize("ceiling, lifted", [(klp.UTILITY_CEILING, True), (63, False)])
def test_the_lock_ledger_says_if_the_hold_was_lifted(db, kernel, monkeypatch, ceiling, lifted):
    """The record names no command line, so this is what tells a background process's holds from a gateway's."""
    monkeypatch.setattr(klp, "_info", lambda _lib, _thread: (kernel.policy, ceiling))
    monkeypatch.setattr(lockowners, "_HOLD_RECORD_MIN_S", 0.0)
    db.set_meta("k", "v")
    lockowners._publish_deferred()
    assert lockowners.ledger_history(db.db_path, 0, time.time() + 1)[-1]["lifted"] is lifted


def test_a_failed_write_ends_the_lift_and_the_next_one_has_its_own(db, kernel):
    def fails(_conn):
        raise KeyError

    with pytest.raises(KeyError):
        db._execute_write(fails)
    assert kernel.policy == UTILITY and db._conn.lock_lift is None
    assert db._execute_write(lambda _conn: kernel.policy) == LIFTED


def test_a_write_over_the_cpu_limit_goes_on_in_the_utility_tier(db, kernel, monkeypatch):
    """The kernel drops a lifted thread to priority 0 after 1 s of CPU."""
    def body(conn):
        monkeypatch.setattr(klp, "MAX_CPU_S", 0.0)
        conn.execute("SELECT 1")
        return kernel.policy

    assert db._execute_write(body) == UTILITY


def test_a_signal_kept_while_rows_were_fetched_rolls_the_write_back(db, kernel):
    def body(conn):
        conn.execute("INSERT INTO state_meta (key, value) VALUES ('k', 'v')")
        conn.lock_lift._caught = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        db._execute_write(body)
    assert kernel.policy == UTILITY and db.get_meta("k") is None


def _keep_a_signal_during(conn, statement):
    """A Ctrl-C that the progress handler catches while ``statement`` runs."""
    def trace(sql):
        if sql.startswith(statement):
            conn.set_trace_callback(None)
            conn.lock_lift._caught = KeyboardInterrupt()

    conn.set_trace_callback(trace)


def test_a_signal_kept_during_commit_does_not_leave_foreign_keys_off(db, kernel):
    _keep_a_signal_during(db._conn, "COMMIT")
    with pytest.raises(KeyboardInterrupt):
        db._execute_write(lambda conn: conn.execute("INSERT INTO state_meta (key, value) VALUES ('k', 'v')"),
                          foreign_keys=False)
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.get_meta("k") == "v"


def test_a_signal_kept_during_begin_does_not_leave_the_transaction_open(db, kernel):
    _keep_a_signal_during(db._conn, "BEGIN")
    with pytest.raises(KeyboardInterrupt):
        db._execute_write(lambda _conn: pytest.fail("the write ran"))
    assert not db._conn.in_transaction and not db._lock.locked()
    db.set_meta("k", "v")
    assert db.get_meta("k") == "v"


class _RefusesTheLift(write.WriterConnection):
    @property
    def lock_lift(self):
        return None

    @lock_lift.setter
    def lock_lift(self, _lift):
        raise KeyError


@pytest.mark.parametrize("connect, error", [(sqlite3.Connection, None), (_RefusesTheLift, KeyError)])
def test_the_mutex_is_freed_whatever_the_connection_does_with_the_lift(kernel, monkeypatch, connect, error):
    """``Lift`` lifts no thread without a writer connection; the release does not depend on that."""
    monkeypatch.setattr(write.Lift, "applied", True)
    lock, conn = threading.Lock(), connect(":memory:")
    lock.acquire()
    with pytest.raises(error) if error else nullcontext(), write._released_at_full_speed(lock, conn):
        pass
    assert not lock.locked()
    conn.close()


def test_a_connection_closed_inside_the_block_frees_the_mutex_and_keeps_the_error(db, kernel):
    def closes(conn):
        conn.close()
        raise KeyError

    with pytest.raises(KeyError):
        db._execute_write(closes)
    assert kernel.policy == UTILITY
    assert db._lock.acquire(timeout=1)
    db._lock.release()


_CHILD = """
import json, sys
from pathlib import Path
from persistence.sqlite._holder import StoreHolder
from hermes_cli import kanban_lock_priority as klp
lib = klp._darwin().lib
def now(): return klp._info(lib, lib.pthread_mach_thread_np(lib.pthread_self()))
db = StoreHolder(Path(sys.argv[1]))
print(json.dumps([now(), db._execute_write(lambda _conn: now()), now()]))
db.close()
"""


@pytest.mark.platforms("macos")
def test_a_utility_process_is_lifted_only_while_it_holds_the_mutex(tmp_path):
    done = subprocess.run(
        ["/usr/sbin/taskpolicy", "-c", "utility", sys.executable, "-c", _CHILD, str(tmp_path / "state.db")],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.returncode == 0, done.stderr
    ceiling = klp.UTILITY_CEILING
    assert json.loads(done.stdout.splitlines()[-1]) == [[UTILITY, ceiling], [LIFTED, ceiling], [UTILITY, ceiling]]
