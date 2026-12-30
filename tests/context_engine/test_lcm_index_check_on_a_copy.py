"""The deep check of the search index runs on a private copy of lcm.db and never holds the live file's write lock.

t_18e89bb6. The clone tests need a file system that can clone (XFS, Btrfs, APFS) and are skipped elsewhere.
"""

import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from plugins.context_engine.lcm import command, db_bootstrap, fts_integrity, maintenance
from plugins.context_engine.lcm import tools as lcm_tools
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import INTEGRITY_CHECK_INTERVAL_ENV, LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.fts_integrity import NoSnapshot, check_external_content_fts_integrity
from plugins.context_engine.lcm.sqlite_util import GuardedConnection
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec

SPEC = build_message_fts_spec()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv(INTEGRITY_CHECK_INTERVAL_ENV, "-1")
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
        raise fts_integrity._clone_refused("Operation not supported")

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


def _engine(db):
    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(db.parent))
    engine._store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(20)])
    return engine


def _live_lock_takers(monkeypatch):
    """The operations that ran the check on a guarded (live) connection; the private copies are not guarded."""
    seen, real_call = [], GuardedConnection._call

    def call(conn, name, *args, **kwargs):
        if args and "'integrity-check'" in str(args[0]):
            seen.append(str(args[0]))
        return real_call(conn, name, *args, **kwargs)

    monkeypatch.setattr(GuardedConnection, "_call", call)
    return seen


def test_a_large_database_that_cannot_be_cloned_is_not_checked_and_the_doctors_say_so(db, no_clones, monkeypatch):
    engine = _engine(db)
    on_live = _live_lock_takers(monkeypatch)
    text = handle_lcm_command("doctor deep", engine)
    assert "messages_fts: unchecked: this file system cannot snapshot" in text
    assert "nodes_fts: unchecked: this file system cannot snapshot" in text

    engine._store._conn.execute("DELETE FROM metadata WHERE key LIKE 'fts_integrity%'")
    engine._store._conn.commit()
    checks = {c["check"]: c for c in json.loads(lcm_tools.lcm_doctor({}, engine=engine))["checks"]}
    assert checks["messages_fts_integrity"]["status"] == "warn"
    assert "last check-copy: none on record" in checks["messages_fts_integrity"]["detail"]["detail"]
    db_bootstrap._run_background_integrity_scan(str(db), SPEC, time.time())
    assert db_bootstrap._load_integrity_checked_at(engine._store._conn, SPEC) is None
    assert db_bootstrap.load_integrity_failed(engine._store._conn, SPEC) is None
    assert on_live == [] and not list(db.parent.glob("lcm.db.check-*"))
    engine.shutdown()


def test_repair_by_hand_checks_the_live_file_where_nothing_can_be_cloned(db, no_clones):
    engine = _engine(db)
    assert "status: ok" in handle_lcm_command("doctor repair", engine)
    _drift(engine._store)
    assert "messages_fts: repair-needed" in handle_lcm_command("doctor repair", engine)
    assert "messages_fts_rebuilt: yes" in handle_lcm_command("doctor repair apply", engine)
    assert "status: ok" in handle_lcm_command("doctor repair", engine)
    engine.shutdown()


def _full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _refuse_for_space(_source, _target):
    raise fts_integrity._clone_refused("cp: error writing: No space left on device")


def _sqlite_full(*_args):
    raise sqlite3.OperationalError("database or disk is full")


@pytest.mark.parametrize("where, broken", [
    ("tempfile.mkdtemp", _full),
    ("_clone_file", _refuse_for_space),
    ("_run_check", _sqlite_full),
    ("shutil.disk_usage", lambda _path: shutil._ntuple_diskusage(1, 1, 0)),
])
def test_a_full_disk_is_unchecked_and_never_repair_needed(db, monkeypatch, where, broken):
    engine = _engine(db)
    monkeypatch.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0 if where != "_run_check" else 1 << 40)
    on_live = _live_lock_takers(monkeypatch)
    module, _, name = where.rpartition(".")
    monkeypatch.setattr(getattr(fts_integrity, module) if module else fts_integrity, name, broken)
    assert "messages_fts: unchecked: no space" in handle_lcm_command("doctor deep", engine)
    text = handle_lcm_command("doctor repair", engine)
    assert "status: unchecked" in text and "messages_fts: unchecked: no space" in text
    assert "repair-needed" not in text and on_live == []
    assert not list(db.parent.glob("lcm.db.check-*"))
    engine.shutdown()


def test_repair_apply_never_says_ok_for_an_index_it_could_not_check(db, monkeypatch):
    """Prism 2d501315712d: its own backup used up the space, and it said ok over damage a scan had recorded."""
    engine = _engine(db)
    _drift(engine._store)
    db_bootstrap._run_background_integrity_scan(str(db), SPEC, time.time())
    found = db_bootstrap.load_integrity_failed(engine._store._conn, SPEC)
    assert found is not None

    def backup_then_full(engine):
        result = maintenance.backup_database(engine)
        during.setattr(fts_integrity.shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(1, 1, 0))
        return result

    with monkeypatch.context() as during:
        during.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0)
        during.setattr(command, "backup_database", backup_then_full)
        text = handle_lcm_command("doctor repair apply", engine)
    assert "status: unchecked" in text and "status: ok" not in text
    assert "messages_fts: unchecked: no space" in text and "nodes_fts: unchecked: no space" in text
    assert f"messages_fts_known_damage: {found['detail']}" in text and "the index was NOT rebuilt" in text
    assert "nodes_fts_known_damage" not in text and "messages_fts_rebuilt: no" in text
    assert db_bootstrap.load_integrity_failed(engine._store._conn, SPEC) == found

    text = handle_lcm_command("doctor repair apply", engine)
    assert "status: ok" in text and "messages_fts_rebuilt: yes" in text
    engine.shutdown()


def test_an_engine_start_removes_the_clones_of_a_dead_process(db):
    old, fresh = db.parent / "lcm.db.check-old", db.parent / "lcm.db.check-fresh"
    for directory in (old, fresh):
        directory.mkdir()
        (directory / "lcm.db").write_bytes(b"x")
    os.utime(old, (1, 1))
    engine = _engine(db)
    for thread in threading.enumerate():
        if thread.name == "lcm-fts-check-leftovers":
            thread.join(10)
    assert not old.exists() and fresh.exists()
    engine.shutdown()


@pytest.mark.parametrize("seconds, level", [(0.0, "INFO"), (6.0, "WARNING")])
def test_the_time_of_a_clone_is_logged_and_a_slow_one_warns(db, clones, monkeypatch, caplog, seconds, level):
    store, real, ahead = _store(db), time.monotonic, [0.0]
    clone = fts_integrity._clone_file

    def slow(source, target):
        clone(source, target)
        ahead[0] = seconds

    monkeypatch.setattr(fts_integrity, "_clone_file", slow)
    monkeypatch.setattr(fts_integrity.time, "monotonic", lambda: real() + ahead[0])
    with caplog.at_level("INFO", logger=fts_integrity.__name__):
        assert check_external_content_fts_integrity(store._conn, SPEC)["status"] == "pass"
    assert [r.levelname for r in caplog.records if "cloning" in r.message] == [level]


def _checked_at(store):
    return db_bootstrap._load_integrity_checked_at(store._conn, SPEC)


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
