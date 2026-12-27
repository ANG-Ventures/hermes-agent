"""The lcm.db write-lock hold ledger (t_1792b8ac): which holds it records, what it calls them, and that it stays out
of the way: no record for a waiter or a TEMP write, nothing written by the writer's thread, off by config."""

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
    conn = guard_connection(sqlite3.connect(db, check_same_thread=False, **kwargs))
    conn.execute("CREATE TABLE IF NOT EXISTS messages(a)")
    conn.commit()
    return conn


def test_a_slow_ingest_batch_is_recorded_with_its_writer_name(tmp_path, monkeypatch):
    store = MessageStore(tmp_path / "lcm.db")
    monkeypatch.setattr("plugins.context_engine.lcm.store._coerce_ts", lambda _ts: _hold(0.1) or 1.0)
    store.append_batch("s", [{"role": "user", "content": str(n)} for n in range(4)])
    (rec,) = _records(tmp_path / "lcm.db")
    assert rec["op"] == "store._append_protected_batch"
    assert rec["state"] == "released" and rec["held_s"] >= 0.3 and "commit_s" in rec and "PID" in rec["who"]


def test_the_wait_for_the_lock_is_not_counted_as_a_hold(tmp_path):
    holder, waiter = _plain(tmp_path / "lcm.db"), _plain(tmp_path / "lcm.db", timeout=10)
    holder.execute("INSERT INTO messages VALUES (1)")
    release = threading.Timer(0.5, holder.commit)
    release.start()
    waiter.execute("INSERT INTO messages VALUES (2)")
    waiter.commit()
    release.join()
    (rec,) = _records(tmp_path / "lcm.db")  # the holder's; the waiter waited 0.5 s and held for nothing
    assert rec["held_s"] >= 0.4 and rec["waited_s"] == 0.0


def test_the_integrity_check_is_recorded_and_leaves_no_transaction_open(tmp_path, monkeypatch):
    store = MessageStore(tmp_path / "lcm.db")
    store.append("s", {"role": "user", "content": "hello"})
    monkeypatch.setattr(lockowners, "_HOLD_RECORD_MIN_S", 0.0)
    assert check_external_content_fts_integrity(
        store._conn, build_message_fts_spec(), private_conn=True)["status"] == "pass"
    assert not store._conn.in_transaction
    assert "db_bootstrap.check_external_content_fts_integrity" in {r["op"] for r in _records(tmp_path / "lcm.db")}


def test_a_busy_integrity_check_is_unchecked_not_corrupt(tmp_path):
    store = MessageStore(tmp_path / "lcm.db")
    other = _plain(tmp_path / "lcm.db")
    store._conn.execute("PRAGMA busy_timeout=50")
    other.execute("BEGIN IMMEDIATE")
    assert check_external_content_fts_integrity(
        store._conn, build_message_fts_spec(), private_conn=True)["status"] == "unchecked"
    other.rollback()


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
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("lcm:\n  lock_hold_ledger: false\n")
    lcm_config._reset_config_yaml_cache()
    conn = _plain(tmp_path / "lcm.db")
    conn.execute("BEGIN IMMEDIATE")
    _hold(0.2)
    conn.commit()
    assert _records(tmp_path / "lcm.db") == []
