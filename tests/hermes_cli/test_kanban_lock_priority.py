"""A Utility-tier worker is not paused while it holds the board's write lock (t_6ed5ec48)."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_lock_priority as klp
from hermes_cli import kanban_slow_write


@pytest.fixture
def conn(tmp_path):
    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None, factory=kanban_slow_write.TimedConnection)
    conn.execute("CREATE TABLE t (n)")
    yield conn
    conn.close()


@pytest.fixture
def lifts(conn, monkeypatch):
    """``(what, was a transaction open)`` for every start and end of a lift."""
    seen = []

    class Recorder:
        def __init__(self):
            self.on = True
            seen.append(("start", conn.in_transaction))

        def check(self):
            pass

        def end(self):
            if self.on:
                seen.append(("end", conn.in_transaction))
            self.on = False

    monkeypatch.setattr(kanban_slow_write, "Lift", Recorder)
    return seen


def test_the_lift_covers_the_lock_and_nothing_after_it(conn, lifts):
    with kbc.write_txn(conn):
        conn.execute("INSERT INTO t VALUES (1)")
        kbc.on_commit(conn, lambda: lifts.append(("post-commit", conn.in_transaction)))
    assert lifts == [("start", False), ("end", False), ("post-commit", False)]


@pytest.mark.parametrize("exc, still_open", [(KeyError, False), (KeyboardInterrupt, True)])
def test_the_lift_ends_when_the_write_fails(conn, lifts, exc, still_open):
    with pytest.raises(exc):
        with kbc.write_txn(conn):
            raise exc()
    assert lifts == [("start", False), ("end", still_open)]


def test_the_lift_ends_when_the_lock_is_not_granted(conn, lifts, monkeypatch):
    def refused(_conn, _sql):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kbc, "_execute_boundary_with_retry", refused)
    with pytest.raises(sqlite3.OperationalError):
        with kbc.write_txn(conn):
            pass
    assert lifts == [("start", False), ("end", False)]


@pytest.mark.platforms("not macos")
def test_nothing_is_touched_off_macos():
    assert klp._darwin() is None
    lift = klp.Lift()
    lift.check()
    lift.end()


# Prints [policy, highest allowed priority] of the thread at each point; policy 2 is the time-constraint policy.
_CHILD = """
import json, sqlite3, sys, time
from hermes_cli import kanban_db_connect as kbc, kanban_lock_priority as klp
from hermes_cli.kanban_slow_write import TimedConnection
lib = klp._darwin().lib
def now(): return klp._info(lib, lib.pthread_mach_thread_np(lib.pthread_self()))
def board(name):
    conn = sqlite3.connect(sys.argv[1] + name, isolation_level=None, factory=TimedConnection)
    conn.execute("CREATE TABLE t (n)")
    return conn
a, b = board("a"), board("b")
out = {"before": now()}
with kbc.write_txn(a):
    a.execute("INSERT INTO t VALUES (1)")
    out["held"] = now()
    with kbc.write_txn(b):
        b.execute("INSERT INTO t VALUES (1)")
    out["held, after a write on another board"] = now()
out["committed"] = now()
with kbc.write_txn(a):
    end = time.thread_time() + klp.MAX_CPU_S * 1.2
    while time.thread_time() < end: pass
    a.execute("INSERT INTO t VALUES (1)")
    out["held, over the CPU limit"] = now()
print(json.dumps(out))
"""


def _states(tmp_path, *prefix):
    done = subprocess.run([*prefix, sys.executable, "-c", _CHILD, str(tmp_path / "x")], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.returncode == 0, done.stderr
    return {point: tuple(state) for point, state in json.loads(done.stdout).items()}


@pytest.mark.platforms("macos")
def test_a_utility_process_is_lifted_only_while_it_holds_the_lock(tmp_path):
    utility, lifted = (1, klp.UTILITY_CEILING), (2, klp.UTILITY_CEILING)
    assert _states(tmp_path, kb.WORKER_DARWIN_TASKPOLICY, "-c", "utility") == {
        "before": utility, "held": lifted, "held, after a write on another board": lifted, "committed": utility,
        "held, over the CPU limit": utility}


_REVIEW = """
import sys
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
with kbc.connect_closing() as conn:
    tid = kb.create_task(conn, title="[milestone] card", assignee="alpha")
    run = kb.claim_task(conn, tid, claimer="w").current_run_id
    loaded, real = [], kbc._execute_boundary_with_retry
    def boundary(own, sql):
        real(own, sql) if sql != "COMMIT" else None
        loaded.append(set(sys.modules))
        real(own, sql) if sql == "COMMIT" else None
    kbc._execute_boundary_with_retry = boundary
    assert kb.request_review(conn, tid, summary="done", metadata={"changed_files": ["a.py"]}, reviewer="human",
                             expected_run_id=run)
    late = [sorted(m for m in after - before if m.startswith("hermes_cli"))
            for before, after in zip(loaded[::2], loaded[1::2])]
assert late and not any(late), late
"""


def test_a_review_request_imports_nothing_under_the_lock(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_KANBAN")}
    done = subprocess.run([sys.executable, "-c", _REVIEW], capture_output=True, text=True, timeout=120,
                          env={**env, "HERMES_HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.returncode == 0, done.stderr
