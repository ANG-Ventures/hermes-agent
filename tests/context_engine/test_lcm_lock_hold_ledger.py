"""The lcm.db write-lock hold ledger (t_1792b8ac): which holds it records, what it calls them, and that it stays out
of the way: no SQL of its own, no record for a TEMP write, nothing written by the writer's thread, off by config."""

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from persistence.sqlite._state import lockowners
from plugins.context_engine.lcm import config as lcm_config
from plugins.context_engine.lcm.db_bootstrap import check_external_content_fts_integrity
from plugins.context_engine.lcm.sqlite_util import guard_connection
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec
from tests.waiting import wait_until


@pytest.fixture(autouse=True)
def _fast_ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(lockowners, "_HOLD_RECORD_MIN_S", 0.15)
    monkeypatch.setattr(lockowners, "_WATCHDOG_TICK_S", 0.02)


def _hold(seconds: float) -> None:
    time.sleep(seconds)  # health: allow HX013 -- how long a lock is held is what the ledger measures


def _records(db: Path) -> list[dict]:
    lockowners._publish_deferred()
    path = Path(lockowners._ledger_dir(db)) / lockowners._HISTORY_NAME
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _plain(db: Path, **kwargs):
    setup = sqlite3.connect(db)   # not guarded: on a slow disk this commit is a recorded hold of its own
    setup.execute("CREATE TABLE IF NOT EXISTS messages(a)")
    setup.commit()
    setup.close()
    return guard_connection(sqlite3.connect(db, check_same_thread=False, **kwargs))


def test_a_slow_ingest_batch_is_recorded_with_its_writer_name(tmp_path, monkeypatch):
    store = MessageStore(tmp_path / "lcm.db")
    monkeypatch.setattr("plugins.context_engine.lcm.store._coerce_ts", lambda _ts: _hold(0.1) or 1.0)
    store.append_batch("s", [{"role": "user", "content": str(n)} for n in range(4)])
    (rec,) = _records(tmp_path / "lcm.db")
    assert rec["op"] == "store._append_protected_batch"
    assert rec["state"] == "released" and rec["held_s"] >= 0.3 and "commit_s" in rec and "PID" in rec["who"]


def test_a_wait_inside_an_implicit_transaction_is_marked_and_can_be_subtracted(tmp_path):
    holder, waiter = _plain(tmp_path / "lcm.db"), _plain(tmp_path / "lcm.db", timeout=10)
    holder.execute("INSERT INTO messages VALUES (1)")
    release = threading.Timer(0.5, holder.commit)
    release.start()
    waiter.execute("INSERT INTO messages VALUES (2)")
    waiter.commit()
    release.join()
    held, waited = sorted(_records(tmp_path / "lcm.db"), key=lambda r: r["first_stmt_s"])
    assert held["held_s"] >= 0.4 and held["first_stmt_s"] < 0.3
    assert waited["includes_wait"] and waited["held_s"] >= 0.4 and waited["held_s"] - waited["first_stmt_s"] < 0.3


def test_the_wait_of_a_begin_immediate_is_not_counted_as_a_hold(tmp_path):
    holder, waiter = _plain(tmp_path / "lcm.db"), _plain(tmp_path / "lcm.db", timeout=10)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.5, holder.commit)
    release.start()
    waiter.execute("BEGIN IMMEDIATE")
    waiter.commit()
    release.join()
    (rec,) = _records(tmp_path / "lcm.db")
    assert rec["held_s"] >= 0.4 and rec["waited_s"] == 0.0


def test_a_drain_waits_for_the_record_another_thread_took(tmp_path, monkeypatch):
    """The watchdog has taken the last record and not written it yet: the exit drain must not return before it is."""
    conn, real, taken = _plain(tmp_path / "lcm.db"), lockowners._write_record, threading.Event()

    def slow_write(hold, **fields):
        if fields["state"] == "released":
            taken.set()
            _hold(0.3)
        real(hold, **fields)

    monkeypatch.setattr(lockowners, "_write_record", slow_write)
    conn.execute("BEGIN IMMEDIATE")
    _hold(0.2)
    conn.commit()
    watchdog = threading.Thread(target=lockowners._publish_deferred)
    watchdog.start()
    assert taken.wait(5)
    assert len(_records(tmp_path / "lcm.db")) == 1
    watchdog.join()


def test_a_temp_table_write_neither_takes_the_lock_nor_is_recorded(tmp_path):
    conn, other = _plain(tmp_path / "lcm.db"), _plain(tmp_path / "lcm.db", timeout=0.1)
    conn.execute("CREATE TEMP TABLE scratch(a)")
    conn.execute("INSERT INTO scratch VALUES (1)")
    _hold(0.2)
    other.execute("INSERT INTO messages VALUES (1)")  # would raise "database is locked"
    other.commit()
    conn.commit()
    assert _records(tmp_path / "lcm.db") == []


def test_a_check_on_a_shared_connection_keeps_another_writers_open_rows(tmp_path):
    store = MessageStore(tmp_path / "lcm.db")
    store.append("s", {"role": "user", "content": "one"})
    store._conn.execute("INSERT INTO metadata VALUES ('another thread', '1')")
    assert check_external_content_fts_integrity(store._conn, build_message_fts_spec())["status"] == "pass"
    store._conn.commit()
    assert store._conn.execute("SELECT 1 FROM metadata WHERE key = 'another thread'").fetchone()


def test_a_failed_write_does_not_keep_the_lock(tmp_path):
    store = MessageStore(tmp_path / "lcm.db")
    store._conn.execute("DROP TABLE messages_fts")  # its triggers on messages stay, so the INSERT cannot be prepared
    store._conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        store.append("s", {"role": "user", "content": "hello"})
    assert not store._conn.in_transaction
    other = sqlite3.connect(tmp_path / "lcm.db", timeout=0.1)
    other.execute("BEGIN IMMEDIATE")  # would raise "database is locked"
    other.close()


def _switch(tmp_path, on: bool) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(f"lcm:\n  lock_hold_ledger: {str(on).lower()}\n")
    lcm_config._reset_config_yaml_cache()


def _partial_insert(db: Path):
    """INSERT OR FAIL keeps the rows it wrote before the violation; the caller catches the error and commits."""
    conn = guard_connection(sqlite3.connect(db))
    conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY)")
    with pytest.raises(sqlite3.Error) as err:
        conn.execute("INSERT OR FAIL INTO messages (id) VALUES (1), (1)")
    in_transaction = conn.in_transaction
    conn.commit()
    return conn._ledger, (type(err.value), str(err.value), in_transaction,
                          conn.execute("SELECT id FROM messages").fetchall())


def _two_threads_one_connection(db: Path):
    """Thread B writes on the connection just before thread A's INSERT, which fails, reaches SQLite; then B commits."""

    class Paused(sqlite3.Connection):
        paused = False

        def execute(self, sql, *args):
            if "no_such_column" in sql and not self.paused:  # the guard tries it twice, the schema may be an old one
                self.paused = True
                insert = super().execute
                other = threading.Thread(target=lambda: insert("INSERT INTO metadata VALUES ('B')"))
                other.start()
                other.join()
            return super().execute(sql, *args)

    raw = sqlite3.connect(db, factory=Paused, check_same_thread=False)
    conn = guard_connection(raw)
    conn.execute("CREATE TABLE messages(a)")
    conn.execute("CREATE TABLE metadata(k)")
    with pytest.raises(sqlite3.Error) as err:
        conn.execute("INSERT INTO messages (no_such_column) VALUES (1)")
    in_transaction = conn.in_transaction
    raw.commit()
    return conn._ledger, (type(err.value), str(err.value), in_transaction,
                          conn.execute("SELECT k FROM metadata").fetchall())


@pytest.mark.parametrize("scenario,rows", [(_partial_insert, [(1,)]), (_two_threads_one_connection, [("B",)])])
def test_a_failed_write_leaves_the_same_rows_and_error_with_the_ledger_on_and_off(tmp_path, scenario, rows):
    _switch(tmp_path, False)
    ledger, off = scenario(tmp_path / "off.db")
    assert ledger is None
    _switch(tmp_path, True)
    ledger, on = scenario(tmp_path / "on.db")
    assert ledger is not None
    assert on == off
    assert on[-1] == rows


def test_the_ledger_sends_sqlite_nothing_of_its_own(tmp_path):
    seen = {}
    for on in (False, True):
        _switch(tmp_path, on)
        raw = sqlite3.connect(tmp_path / f"{on}.db")
        conn = guard_connection(raw)
        raw.set_trace_callback(seen.setdefault(on, []).append)
        conn.execute("CREATE TABLE messages(a)")
        conn.execute("CREATE TEMP TABLE scratch(a)")
        conn.execute("INSERT INTO scratch VALUES (1)")
        conn.execute("INSERT INTO messages VALUES (1)")
        conn.commit()
        with conn:
            conn.executemany("INSERT INTO messages VALUES (?)", [(2,), (3,)])
        conn.close()
    assert seen[True] == seen[False] and seen[True]


def test_a_write_that_fails_on_a_constraint_is_a_hold_until_its_transaction_ends(tmp_path):
    conn = guard_connection(sqlite3.connect(tmp_path / "lcm.db"))
    conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO messages VALUES (1), (1)")
    _hold(0.2)
    conn.rollback()
    assert [r["held_s"] >= 0.2 for r in _records(tmp_path / "lcm.db")] == [True]


def test_schema_statements_on_a_hot_table_do_not_wait_for_the_lock(tmp_path):
    other = _plain(tmp_path / "lcm.db")
    conn = guard_connection(sqlite3.connect(tmp_path / "lcm.db", timeout=0.1))
    other.execute("BEGIN IMMEDIATE")
    conn.execute("CREATE TABLE IF NOT EXISTS messages(a)")  # every engine load runs this; would raise if it asked
    other.rollback()


@pytest.mark.parametrize("end", ["commit", "rollback", "close", "with", "sql"])
def test_every_way_out_of_a_transaction_ends_the_hold(tmp_path, end):
    conn = _plain(tmp_path / "lcm.db")
    if end == "with":
        with conn:
            conn.execute("INSERT INTO messages VALUES (1)")
            _hold(0.2)
    else:
        conn.execute("BEGIN IMMEDIATE")
        _hold(0.2)
        conn.execute("COMMIT") if end == "sql" else getattr(conn, end)()
    _hold(0.3)
    (rec,) = _records(tmp_path / "lcm.db")
    assert rec["held_s"] < 0.4


def test_the_writer_thread_writes_no_ledger_file(tmp_path, monkeypatch):
    threads = []
    real = lockowners._append_history
    monkeypatch.setattr(lockowners, "_append_history",
                        lambda *a: (threads.append(threading.current_thread().name), real(*a)))
    conn = _plain(tmp_path / "lcm.db")
    conn.execute("BEGIN IMMEDIATE")
    _hold(0.2)
    conn.commit()
    wait_until(lambda: threads, timeout=5)
    assert threading.current_thread().name not in threads


def test_config_switches_it_off(tmp_path):
    _switch(tmp_path, False)
    conn = _plain(tmp_path / "lcm.db")
    conn.execute("BEGIN IMMEDIATE")
    _hold(0.2)
    conn.commit()
    assert _records(tmp_path / "lcm.db") == []
