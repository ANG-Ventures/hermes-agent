"""The deep check of the search index runs on a private copy of lcm.db and never holds the live file's write lock.

t_18e89bb6. The clone tests need a file system that can clone (XFS, Btrfs, APFS) and are skipped elsewhere.
"""

import os
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from plugins.context_engine.lcm import db_bootstrap, fts_integrity
from plugins.context_engine.lcm.db_bootstrap import repair_external_content_fts
from plugins.context_engine.lcm.fts_integrity import NoSnapshot, check_external_content_fts_integrity
from plugins.context_engine.lcm.sqlite_util import GuardedConnection
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec

SPEC = build_message_fts_spec()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv(db_bootstrap.INTEGRITY_CHECK_INTERVAL_ENV, "-1")
    monkeypatch.setenv(db_bootstrap.PARITY_CHECK_INTERVAL_ENV, "-1")
    return tmp_path / "lcm.db"


@pytest.fixture
def clones(tmp_path, monkeypatch):
    probe = tmp_path / "probe"
    probe.write_bytes(b"x" * 8192)
    try:
        fts_integrity._clone_file(str(probe), str(tmp_path / "probe2"))
    except NoSnapshot as exc:
        pytest.skip(str(exc))
    monkeypatch.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0)


@pytest.fixture
def no_clones(monkeypatch):
    def refuse(_source, _target):
        raise NoSnapshot("this file system cannot clone files")

    monkeypatch.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0)
    monkeypatch.setattr(fts_integrity, "_clone_file", refuse)


def _store(db, rows=20):
    store = MessageStore(db)
    store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(rows)])
    return store


def _drift(store):
    """Same row count, wrong text: only the deep check sees it."""
    store._conn.execute("DROP TRIGGER msg_fts_update")
    store._conn.execute("UPDATE messages SET search_content = 'changed behind the index' WHERE store_id = 3")
    store._conn.commit()


class _DuringCheck:
    """Calls *hook* right after the check's INSERT, outside every lock, whichever connection the check uses."""

    def __init__(self, monkeypatch, hook):
        guarded, real_call, real_connect = threading.local(), GuardedConnection._call, sqlite3.connect

        def call(conn, name, *args, **kwargs):
            guarded.on = True
            try:
                result = real_call(conn, name, *args, **kwargs)
            finally:
                guarded.on = False
            if args and "'integrity-check'" in str(args[0]):
                hook()
            return result

        class Raw(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if "'integrity-check'" in sql and not getattr(guarded, "on", False):
                    hook()
                return result

        monkeypatch.setattr(GuardedConnection, "_call", call)
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, **{"factory": Raw, **k}))


def test_another_process_can_write_while_the_check_runs(db, monkeypatch):
    seen = []

    def write():
        other = sqlite3.Connection(str(db), timeout=0)
        try:
            other.execute("INSERT INTO metadata VALUES ('during the check', '1')")
            other.commit()
            seen.append("written")
        except sqlite3.OperationalError as exc:
            seen.append(str(exc))
        other.close()

    _DuringCheck(monkeypatch, write)
    store = _store(db)
    assert check_external_content_fts_integrity(store._conn, SPEC)["status"] == "pass"
    assert seen == ["written"]


def test_the_check_does_not_erase_another_threads_ingest(db, monkeypatch):
    """Prism d9a5ade808df: append() inserted between the check's INSERT and its rollback on the shared connection."""
    inserted, checked, row = threading.Event(), threading.Event(), []
    armed = []

    def append():
        row.append(store.append("s", {"role": "user", "content": "from the other thread"}))

    def pause():
        if armed:
            writer.start()
            assert inserted.wait(10)

    _DuringCheck(monkeypatch, pause)
    hooked = GuardedConnection._call

    def call(conn, name, *args, **kwargs):
        result = hooked(conn, name, *args, **kwargs)
        if armed and args and str(args[0]).startswith("INSERT INTO messages"):
            inserted.set()
            assert checked.wait(10)
        return result

    monkeypatch.setattr(GuardedConnection, "_call", call)
    store = _store(db)
    writer = threading.Thread(target=append)
    armed.append(True)
    try:
        result = check_external_content_fts_integrity(store._conn, SPEC)
    finally:
        checked.set()
        writer.join(10)
    assert result["status"] == "pass"
    assert store.get(row[0])["content"] == "from the other thread"


def test_drift_is_found_on_the_copy(db):
    store = _store(db)
    _drift(store)
    result = check_external_content_fts_integrity(store._conn, SPEC)
    assert result["status"] == "fail"


def test_drift_is_found_on_a_clone_and_nothing_is_left(db, clones, tmp_path):
    store = _store(db)
    assert check_external_content_fts_integrity(store._conn, SPEC)["status"] == "pass"
    _drift(store)
    assert check_external_content_fts_integrity(store._conn, SPEC)["status"] == "fail"
    assert not list(tmp_path.glob("lcm.db.check-*"))


def test_the_clone_has_no_files_while_it_is_checked_and_old_leftovers_go(db, clones, tmp_path, monkeypatch):
    store = _store(db)
    old, fresh = tmp_path / "lcm.db.check-old", tmp_path / "lcm.db.check-fresh"
    old.mkdir()
    (old / "lcm.db").write_bytes(b"x")
    os.utime(old, (1, 1))
    fresh.mkdir()  # another process between its clone and its unlink
    seen = []
    _DuringCheck(monkeypatch, lambda: seen.append(sorted(p.name for p in tmp_path.glob("lcm.db.check-*"))))
    assert check_external_content_fts_integrity(store._conn, SPEC)["status"] == "pass"
    assert seen == [["lcm.db.check-fresh"]]


_WRITER = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], timeout=30, isolation_level=None)
c.execute("PRAGMA synchronous=OFF"); c.execute("PRAGMA wal_autocheckpoint=20")
n = c.execute("SELECT count(*) FROM messages").fetchone()[0]
print("ready", flush=True)
while True:
    c.execute("BEGIN IMMEDIATE")
    for _ in range(3):
        n += 1
        c.execute("INSERT INTO messages(session_id, role, content, search_content, timestamp) VALUES('w','user',?,?,1)",
                  (f"row {n} " + "x" * (n % 900), f"row {n} " + "x" * (n % 900)))
    c.execute("UPDATE messages SET search_content = 'again ' || store_id WHERE store_id = ?", (n // 2,))
    c.execute("INSERT INTO metadata VALUES('rows', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (n,))
    c.execute("COMMIT")
    if n % 30 == 0:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    time.sleep(0.002)
"""


def test_a_clone_taken_while_another_process_writes_and_checkpoints_is_consistent(db, clones, tmp_path):
    store = _store(db)
    script = tmp_path / "writer.py"
    script.write_text(_WRITER)
    writer = subprocess.Popen([sys.executable, str(script), str(db)], stdout=subprocess.PIPE, text=True)
    try:
        assert writer.stdout.readline() == "ready\n"
        counts = []
        for _ in range(8):
            with fts_integrity._private_copy(store._conn) as copy:
                assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                rows = copy.execute("SELECT count(*) FROM messages").fetchone()[0]
                recorded = copy.execute("SELECT value FROM metadata WHERE key = 'rows'").fetchone()
                assert recorded is None or int(recorded[0]) == rows  # a whole transaction or none of it
                assert fts_integrity._run_check(copy, SPEC)["status"] == "pass"
                counts.append(rows)
        assert writer.poll() is None and counts[-1] > counts[0]
    finally:
        writer.kill()
        writer.wait()


def test_a_large_database_that_cannot_be_cloned_is_left_alone(db, no_clones, tmp_path):
    store = _store(db)
    result = check_external_content_fts_integrity(store._conn, SPEC)
    assert result["status"] == "unchecked" and "cannot clone" in result["detail"]
    assert not list(tmp_path.glob("lcm.db.check-*"))


def test_repair_rebuilds_there_when_the_idle_check_flagged_the_index(db, no_clones):
    store = _store(db)
    _drift(store)
    assert not repair_external_content_fts(store._conn, SPEC)["rebuilt"]
    db_bootstrap._record_integrity_failed(store._conn, SPEC, detail="checksum mismatch")
    store._conn.commit()
    assert repair_external_content_fts(store._conn, SPEC)["rebuilt"]
    assert db_bootstrap.load_integrity_failed(store._conn, SPEC) is None


def _scan(db, **kwargs):
    thread = threading.Thread(target=db_bootstrap._run_background_integrity_scan, args=(str(db), SPEC, time.time()),
                              kwargs=kwargs, daemon=True)
    thread.start()
    return thread


def _forget_checks(store):
    store._conn.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity%'")
    store._conn.commit()


def _checked_at(store):
    return db_bootstrap._load_integrity_checked_at(store._conn, SPEC)


def test_without_clones_the_live_check_waits_for_the_turn_and_the_idle_time(db, no_clones, monkeypatch):
    from persistence_assembly import open_persistence, profile_scope

    monkeypatch.setattr(fts_integrity, "_IDLE_POLL_S", 0.02)
    store = _store(db)
    _forget_checks(store)
    with open_persistence(profile_scope(home=db.parent)) as state:
        assert state.coordination.try_acquire_turn_lease(session_id="s", holder=f"pid={os.getpid()}", ttl_seconds=60)
        thread = _scan(db, idle_minutes=0)
        thread.join(1)
        assert thread.is_alive() and _checked_at(store) is None  # a turn is in flight
        state.coordination.release_turn_lease(session_id="s", holder=f"pid={os.getpid()}")
        thread.join(20)
        assert not thread.is_alive() and _checked_at(store) is not None

        # Checked less than a week ago: not again, whatever the daily interval says.
        again = _scan(db, idle_minutes=0)
        again.join(20)
        assert not again.is_alive()

        _forget_checks(store)
        recent = _scan(db, idle_minutes=30)
        recent.join(1)
        assert recent.is_alive() and _checked_at(store) is None  # the last write is seconds old
        db_bootstrap._record_integrity_checked(store._conn, SPEC)
        store._conn.commit()
        recent.join(20)
        assert not recent.is_alive()


def test_a_turn_that_starts_interrupts_the_live_check(db, monkeypatch):
    store = _store(db, rows=60_000)
    monkeypatch.setattr(fts_integrity, "_TURN_POLL_S", 0.01)
    result = fts_integrity._check_live(str(db), SPEC, lambda: True)
    assert result == {"status": "unchecked", "detail": "interrupted"}
    store.append("s", {"role": "user", "content": "the turn's save"})
    assert fts_integrity._check_live(str(db), SPEC, lambda: False)["status"] == "pass"


def test_a_long_scan_keeps_its_claim_fresh(db, monkeypatch):
    store = _store(db)
    stamps = []

    def slow(conn, spec):
        time.sleep(0.4)  # health: allow HX013 -- the scan has to outlast its refresh interval
        stamps.append(db_bootstrap._load_scan_started_at(store._conn, spec))
        return {"status": "pass", "detail": "ok"}

    monkeypatch.setattr(db_bootstrap, "check_external_content_fts_integrity", slow)
    monkeypatch.setattr(db_bootstrap, "INTEGRITY_SCAN_STALE_SECONDS", 0.3)
    started = time.time()
    db_bootstrap._run_background_integrity_scan(str(db), SPEC, started)
    assert stamps[0] > started
    assert db_bootstrap._load_scan_started_at(store._conn, SPEC) is None and _checked_at(store) == started
