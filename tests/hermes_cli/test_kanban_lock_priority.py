"""A Utility-tier worker is not paused while it holds the board's write lock (t_6ed5ec48)."""
import contextlib
import ctypes
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading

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
        applied = ended_early = False

        def __init__(self, _conn):
            self.on = False

        def start(self):
            self.on = True
            seen.append(("start", conn.in_transaction))

        def check(self):
            pass

        def raise_caught(self):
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
    lift = klp.Lift(None)
    lift.check()
    lift.end()


class _Kernel:
    """A thread at the Utility ceiling, as far as ``Lift`` asks the kernel about it."""

    policy = 1

    def pthread_self(self):
        return 1

    pthread_mach_thread_np = staticmethod(lambda _thread: 7)

    def thread_info(self, _thread, _flavor, words, _count):
        words[5], words[11] = self.policy, klp.UTILITY_CEILING
        return 0

    def thread_policy_set(self, _thread, policy, _words, _count):
        self.policy = policy
        return 0


@pytest.fixture
def kernel(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kernel, words = _Kernel(), (ctypes.c_uint32 * 4)()
    monkeypatch.setattr(klp, "_darwin", lambda: klp._Darwin(kernel, words, words))
    klp._switched_off.cache_clear()
    yield kernel
    klp._switched_off.cache_clear()


LONG = "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 300000) SELECT count(*) FROM r"


def test_the_switch_file_turns_the_lift_off_for_a_process_that_starts_after_it(conn, kernel, tmp_path):
    def held():
        with kbc.write_txn(conn):
            return kernel.policy

    assert held() == 2
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "kanban-lock-lift.off").touch()
    assert held() == 2                      # looked at once per process
    klp._switched_off.cache_clear()         # the next process
    assert held() == 1


def test_a_long_statement_ends_the_lift_while_it_runs(conn, kernel, monkeypatch):
    monkeypatch.setattr(klp, "MAX_CPU_S", 0.0)
    seen = []
    conn.create_function("policy", 0, lambda: seen.append(kernel.policy))
    with kbc.write_txn(conn):
        # The BEGIN is over the limit of 0 too, so start this statement lifted.
        clock = conn.txn_clock
        clock._lift.end()
        clock._lift = klp.Lift(conn)
        clock._lift.start()
        conn.execute(f"SELECT policy(), ({LONG}), policy()").fetchall()
    assert seen == [2, 1]


@pytest.mark.parametrize("where", ["right after the policy call", "after BEGIN"])
def test_an_interrupt_while_the_write_is_set_up_ends_the_lift(conn, kernel, monkeypatch, where):
    def policy_set(*args):
        _Kernel.thread_policy_set(kernel, *args)
        if kernel.policy == 2:
            raise KeyboardInterrupt

    def interrupted(_conn):
        assert kernel.policy == 2
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if where == "after BEGIN":
            patch.setattr(kbc, "_post_commit_open", interrupted)
        else:
            patch.setattr(kernel, "thread_policy_set", policy_set)
        with pytest.raises(KeyboardInterrupt):
            with kbc.write_txn(conn):
                pass
    assert kernel.policy == 1
    conn.rollback()
    with kbc.write_txn(conn):       # the next write has its own lift, and ends it
        assert kernel.policy == 2
    assert kernel.policy == 1


def test_a_connection_that_cannot_check_the_limit_is_not_lifted(kernel, tmp_path):
    plain = sqlite3.connect(tmp_path / "plain.db", isolation_level=None)
    with kbc.write_txn(plain):
        assert kernel.policy == 1
    plain.close()


def test_a_write_on_another_board_keeps_to_the_outer_limit_and_leaves_the_lift_to_it(conn, kernel, monkeypatch):
    other = sqlite3.connect(":memory:", isolation_level=None, factory=kanban_slow_write.TimedConnection)
    with kbc.write_txn(conn):
        with kbc.write_txn(other):
            other.execute("SELECT 1")
        assert kernel.policy == 2
        with kbc.write_txn(other):
            monkeypatch.setattr(klp, "MAX_CPU_S", 0.0)
            other.execute("SELECT 1")
            assert kernel.policy == 1
    other.close()


def test_the_progress_handler_is_gone_after_the_write(conn, kernel, monkeypatch):
    calls = []
    monkeypatch.setattr(klp.Lift, "check", lambda self: calls.append(1) and None)
    with kbc.write_txn(conn):
        calls.clear()
        conn.execute(LONG).fetchall()
        assert len(calls) > 1
    calls.clear()
    conn.execute(LONG).fetchall()
    assert calls == []


@pytest.fixture
def ctrl_c_soon():
    if not hasattr(signal, "setitimer"):
        pytest.skip("needs an interval timer")

    def pressed(*_):
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGALRM, pressed)
    yield lambda: signal.setitimer(signal.ITIMER_REAL, 0.05)
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, before)


LONGER = LONG.replace("300000", "5000000")


def test_ctrl_c_in_a_long_statement_reaches_the_caller_and_nothing_is_written(conn, kernel, ctrl_c_soon):
    with pytest.raises(KeyboardInterrupt):
        with kbc.write_txn(conn):
            conn.execute("INSERT INTO t VALUES (1)")
            ctrl_c_soon()
            with contextlib.suppress(sqlite3.Error):        # best-effort SQL must not swallow it
                conn.execute(f"INSERT INTO t {LONGER}")
            conn.execute("INSERT INTO t VALUES (2)")
    assert kernel.policy == 1
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM t").fetchone() == (0,)


@pytest.mark.parametrize("then", ["another statement", "the end of the write", "an error"])
def test_ctrl_c_while_rows_are_fetched_stops_the_write(conn, kernel, ctrl_c_soon, then):
    with pytest.raises(KeyboardInterrupt):
        with kbc.write_txn(conn):
            conn.execute("INSERT INTO t VALUES (1)")
            rows = conn.execute(f"SELECT 0 UNION ALL SELECT * FROM ({LONGER})")
            ctrl_c_soon()
            assert len(rows.fetchall()) == 2
            if then == "another statement":
                conn.execute("INSERT INTO t VALUES (2)")
            elif then == "an error":
                raise KeyError
    assert kernel.policy == 1
    assert conn.in_transaction == (then != "an error")
    # Not even the next statement ran: with an older SQLite it can be the COMMIT.
    assert conn.execute("SELECT count(*) FROM t").fetchone() == (0 if then == "an error" else 1,)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM t").fetchone() == (0,)


def test_a_statement_that_another_thread_cancels_is_not_a_ctrl_c(conn, kernel):
    cancel = threading.Timer(0.05, conn.interrupt)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        with kbc.write_txn(conn):
            assert kernel.policy == 2
            cancel.start()
            conn.execute(LONGER).fetchall()
    cancel.join()
    assert kernel.policy == 1 and not conn.in_transaction


@pytest.mark.parametrize("ceiling, max_cpu_s, found", [
    (klp.UTILITY_CEILING, 60.0, "lifted=1"), (klp.UTILITY_CEILING, 0.0, "lifted=1 lift_ended_early=1"),
    (63, 60.0, "lifted=0")])
def test_the_slow_write_line_says_if_the_hold_was_lifted(conn, kernel, monkeypatch, caplog, ceiling, max_cpu_s, found):
    monkeypatch.setattr(kanban_slow_write, "SLOW_S", 0.0)
    monkeypatch.setattr(klp, "MAX_CPU_S", max_cpu_s)
    monkeypatch.setattr(klp, "_info", lambda _lib, _thread: (kernel.policy, ceiling))
    caplog.set_level(logging.INFO, logger=kanban_slow_write.logger.name)
    with kbc.write_txn(conn):
        conn.execute("INSERT INTO t VALUES (1)")
    assert caplog.messages[-1].endswith(" " + found)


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
opened = kbc._post_commit_open
def interrupted(_conn): raise KeyboardInterrupt
kbc._post_commit_open = interrupted
try:
    with kbc.write_txn(a): pass
except KeyboardInterrupt: a.rollback()
kbc._post_commit_open = opened
out["after an interrupt during setup"] = now()
with kbc.write_txn(a):
    out["held, in the write after that"] = now()
with kbc.write_txn(a):
    end = time.thread_time() + klp.MAX_CPU_S * 1.2
    while time.thread_time() < end: pass
    a.execute("INSERT INTO t VALUES (1)")
    out["held, over the CPU limit"] = now()
with kbc.write_txn(a):
    a.create_function("seen", 0, lambda: out.__setitem__("inside a long statement", now()))
    a.execute("SELECT (WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 30000000)"
              " SELECT count(*) FROM r), seen()").fetchall()
print(json.dumps(out))
"""


def _states(tmp_path, *prefix, home):
    done = subprocess.run([*prefix, sys.executable, "-c", _CHILD, str(tmp_path / "x")], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "HERMES_HOME": str(home), "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.returncode == 0, done.stderr
    return {point: tuple(state) for point, state in json.loads(done.stdout).items()}


@pytest.mark.platforms("macos")
def test_a_utility_process_is_lifted_only_while_it_holds_the_lock(tmp_path):
    utility, lifted = (1, klp.UTILITY_CEILING), (2, klp.UTILITY_CEILING)
    assert _states(tmp_path, kb.WORKER_DARWIN_TASKPOLICY, "-c", "utility", home=tmp_path) == {
        "before": utility, "held": lifted, "held, after a write on another board": lifted, "committed": utility,
        "after an interrupt during setup": utility, "held, in the write after that": lifted,
        "held, over the CPU limit": utility, "inside a long statement": utility}


@pytest.mark.platforms("macos")
def test_a_utility_process_is_not_lifted_when_the_switch_file_is_there(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "kanban-lock-lift.off").touch()
    states = _states(tmp_path, kb.WORKER_DARWIN_TASKPOLICY, "-c", "utility", home=tmp_path)
    assert set(states.values()) == {(1, klp.UTILITY_CEILING)}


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
