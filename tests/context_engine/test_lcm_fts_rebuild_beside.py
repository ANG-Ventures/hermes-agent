"""A rebuild of the search index never keeps lcm.db's write lock for its run, and a lock error is no sign of damage.

t_01b29a43. The new index is filled beside the old one in short transactions and swapped in (fts_rebuild.py).
"""

import random
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from plugins.context_engine.lcm import command, fts_integrity, fts_rebuild, maintenance
from plugins.context_engine.lcm import db_bootstrap as B
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.sqlite_util import GuardedConnection
from plugins.context_engine.lcm.store import MessageStore, build_message_fts_spec

SPEC = build_message_fts_spec()
ROWS = 60


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv(B.INTEGRITY_CHECK_INTERVAL_ENV, "-1")
    monkeypatch.setenv(B.PARITY_CHECK_INTERVAL_ENV, "-1")
    monkeypatch.setattr(B, "INLINE_STRUCTURAL_REBUILD_MAX_ROWS", 0)
    monkeypatch.setattr(fts_rebuild, "HOLD_S", 0.0)  # one statement per transaction
    monkeypatch.setattr(fts_rebuild, "_ROWS_PER_STATEMENT", 4)
    monkeypatch.setattr(fts_rebuild, "_BLOCKS_PER_STATEMENT", 1)
    monkeypatch.setattr(fts_rebuild, "_MIN_FREE_BYTES", 0)
    return tmp_path / "lcm.db"


def _store(db):
    store = MessageStore(db)
    store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(ROWS)])
    return store


def _lose_a_row(conn):
    conn.execute("DELETE FROM messages_fts_docsize WHERE id = 7")
    conn.commit()


def _before_each_transaction(monkeypatch, hook):
    """Calls *hook* each time an LCM connection is about to take the write lock."""
    real, busy = GuardedConnection._call, []

    def call(conn, name, *args, **kwargs):
        if args and str(args[0]) == "BEGIN IMMEDIATE" and not busy:
            busy.append(True)
            try:
                hook()
            finally:
                busy.clear()
        return real(conn, name, *args, **kwargs)

    monkeypatch.setattr(GuardedConnection, "_call", call)


def _assert_sound(db):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES('integrity-check', 1)")
        assert not B.external_content_fts_needs_repair(conn, SPEC)
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert not [name for name in names if "_rebuild" in name or "_retired_" in name]
        assert conn.execute("SELECT key FROM metadata WHERE key LIKE 'fts_rebuild%'").fetchall() == []
    conn.close()


def test_other_processes_save_all_through_the_rebuild(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    saved = []

    def save():
        other = sqlite3.connect(db, timeout=0)
        other.execute("INSERT INTO messages(session_id, role, content, search_content, timestamp) "
                      "VALUES('other', 'user', 'zebra', 'zebra', 1)")
        other.commit()
        other.close()
        saved.append(1)

    _before_each_transaction(monkeypatch, lambda: len(saved) < 40 and save())
    assert B.repair_external_content_fts(store._conn, SPEC)["rebuilt"] is True
    assert len(saved) > ROWS / 4
    assert store._conn.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'zebra'"
                               ).fetchone()[0] == len(saved)
    _assert_sound(db)


@pytest.mark.parametrize("seed", range(8))
def test_rows_changed_during_the_rebuild_are_indexed_as_they_end_up(db, monkeypatch, seed):
    store, rnd, changes = _store(db), random.Random(seed), []
    _lose_a_row(store._conn)

    def change():
        if len(changes) >= 60:
            return
        other = sqlite3.connect(db, timeout=0)
        ids = [row[0] for row in other.execute("SELECT store_id FROM messages WHERE store_id != 7")]
        what, row = rnd.choice(["insert", "low id", "update", "update", "delete"]), rnd.choice(ids)
        text = f"changed{len(changes)} " * rnd.randrange(1, 4)
        if what in ("insert", "low id"):
            other.execute("INSERT INTO messages(store_id, session_id, role, content, search_content, timestamp) "
                          "VALUES(?, 'o', 'user', ?, ?, 1)", (min(ids) - 1 if what == "low id" else None, text, text))
        elif what == "update":
            other.execute("UPDATE messages SET search_content = ? WHERE store_id = ?", (text, row))
        else:
            other.execute("DELETE FROM messages WHERE store_id = ?", (row,))
        other.commit()
        other.close()
        changes.append(what)

    _before_each_transaction(monkeypatch, change)
    assert B.repair_external_content_fts(store._conn, SPEC)["rebuilt"] is True
    assert len(changes) > ROWS / 4
    _assert_sound(db)


@pytest.mark.parametrize("damage", [
    *(f"DROP TABLE messages_fts_{part}" for part in ("data", "idx", "docsize", "config")),
    "UPDATE messages_fts_data SET block = x'00'",
    "DROP TABLE messages_fts",
])
def test_any_damage_is_replaced(db, damage):
    _store(db).close()
    with sqlite3.connect(db) as conn:
        conn.execute(damage)
    conn.close()
    repair = B._open_background_connection(str(db))
    assert B.repair_external_content_fts(repair, SPEC)["rebuilt"] is True
    repair.close()
    _assert_sound(db)


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("after", [3, 5, 10, 16, 18, 20])
def test_an_engine_start_finishes_the_rebuild_of_a_dead_process(db, monkeypatch, after):
    store = _store(db)
    _lose_a_row(store._conn)
    seen = []

    def die():
        seen.append(1)
        if len(seen) > after:
            raise _Killed

    with monkeypatch.context() as during:
        _before_each_transaction(during, die)
        with pytest.raises(_Killed):
            B.repair_external_content_fts(store._conn, SPEC)
    cursor = fts_rebuild._cursor(store._conn, SPEC)
    assert store.search("common")  # by the old index, or by the new one
    store.append("s", {"role": "user", "content": "after the crash"})
    store.close()

    MessageStore(db).close()  # too early: that process may be alive
    B.join_background_integrity_scans(30)
    left = sqlite3.connect(db)
    assert fts_rebuild._cursor(left, SPEC) == cursor and fts_rebuild.rebuild_is_running(left, SPEC)
    left.close()

    monkeypatch.setattr(fts_rebuild, "STALE_S", 0.0)
    MessageStore(db).close()
    B.join_background_integrity_scans(30)
    _assert_sound(db)


def test_an_engine_start_discards_a_new_index_that_cannot_be_filled_further(db, monkeypatch):
    store = _store(db)
    conn = B._open_background_connection(str(db))
    fts_rebuild._start(conn, SPEC)
    conn.execute("DROP TRIGGER messages_fts_rebuild_insert")  # so it may have missed rows
    conn.commit()
    conn.close()
    store.close()
    monkeypatch.setattr(fts_rebuild, "STALE_S", 0.0)
    MessageStore(db).close()
    B.join_background_integrity_scans(30)
    _assert_sound(db)


def test_two_rebuilds_of_one_index_share_the_work(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    seen = []

    def second():
        seen.append(1)
        if len(seen) == 6:
            conn = B._open_background_connection(str(db))
            B._rebuild_beside(conn, SPEC, now=None)
            conn.close()

    _before_each_transaction(monkeypatch, second)
    assert B.repair_external_content_fts(store._conn, SPEC)["rebuilt"] is True
    _assert_sound(db)


def test_a_filling_disk_ends_the_rebuild_and_keeps_the_old_index(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    seen = []
    _before_each_transaction(monkeypatch, lambda: seen.append(1) or (
        len(seen) == 6 and monkeypatch.setattr(fts_rebuild, "_MIN_FREE_BYTES", 1 << 62)))
    with pytest.raises(sqlite3.OperationalError, match="old index is kept"):
        B.repair_external_content_fts(store._conn, SPEC)
    names = {row[0] for row in store._conn.execute("SELECT name FROM sqlite_master")}
    assert "messages_fts" in names and not [n for n in names if "_rebuild" in n or "_retired_" in n]
    assert store.search("common")
    store.append("s", {"role": "user", "content": "still saves"})


def test_an_outdated_trigger_does_not_refuse_saves_during_the_rebuild(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    store._conn.execute("DROP TRIGGER msg_fts_insert")
    store._conn.execute("CREATE TRIGGER msg_fts_insert AFTER INSERT ON messages BEGIN "
                        "INSERT INTO messages_fts(rowid, content) VALUES (new.store_id, new.content); END")
    store._conn.commit()
    saved, refused = [], []

    def save():
        with closing(sqlite3.connect(db, timeout=0)) as other:
            if len(saved) == 10 or not fts_rebuild.rebuild_was_started(other, SPEC):
                return
            try:
                other.execute("INSERT INTO messages(session_id, role, content, timestamp) "
                              "VALUES('o', 'user', 'zebra', 1)")
                other.commit()
                saved.append(1)
            except sqlite3.Error as exc:
                refused.append(str(exc))

    _before_each_transaction(monkeypatch, save)
    assert B.repair_external_content_fts(store._conn, SPEC)["rebuilt"] is True
    assert (len(saved), refused) == (10, [])
    assert len(store.search("zebra", limit=50)) == 10
    _assert_sound(db)


@pytest.mark.parametrize("damage, live_index_is_kept_current", [
    ("DROP TRIGGER msg_fts_insert; CREATE TRIGGER msg_fts_insert AFTER INSERT ON messages BEGIN "
     "INSERT INTO messages_fts(rowid, content) VALUES (new.store_id, new.content); END", True),
    # Still answers a MATCH, so only the flag keeps search from trusting it.
    ("DROP TABLE messages_fts; CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', "
     "content_rowid='store_id'); INSERT INTO messages_fts(messages_fts) VALUES('rebuild')", False),
])
def test_search_finds_what_is_saved_during_and_after_a_rebuild_that_is_given_up(
        db, monkeypatch, damage, live_index_is_kept_current):
    store = _store(db)
    _lose_a_row(store._conn)
    store._conn.executescript(damage)
    real, found = fts_rebuild._index_next_rows, []

    def next_rows(conn, *args):
        if len(found) == 2:
            full = sqlite3.OperationalError("database or disk is full")
            full.sqlite_errorcode = sqlite3.SQLITE_FULL
            raise full
        found.append(len(store.search("zebra")))
        conn.execute("INSERT INTO messages(session_id, role, content, search_content, timestamp) "
                     "VALUES('o', 'user', 'zebra', 'zebra', 1)")
        return real(conn, *args)

    monkeypatch.setattr(fts_rebuild, "_index_next_rows", next_rows)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        B.repair_external_content_fts(store._conn, SPEC)
    store.append("s", {"role": "user", "content": "zebra after the disk was full"})
    assert found == [0, 1]  # each search runs before that batch's own row is committed
    assert len(store.search("zebra")) == 3
    assert (B.load_integrity_failed(store._conn, SPEC) is None) == live_index_is_kept_current
    store.close()


@pytest.mark.parametrize("save", ["append", "append_batch"])
@pytest.mark.parametrize("last_use", ["search during the rebuild", "outdated trigger"])
def test_the_first_save_of_an_open_session_after_the_swap_is_not_refused(db, monkeypatch, last_use, save):
    """Its connection still knows the triggers from before, and they write to a table or column that is gone."""
    session = _store(db)
    if last_use == "outdated trigger":
        session._conn.executescript(
            "DROP TRIGGER msg_fts_insert; CREATE TRIGGER msg_fts_insert AFTER INSERT ON messages "
            "BEGIN INSERT INTO messages_fts(rowid, content) VALUES (new.store_id, new.content); END")
    else:
        real = fts_rebuild._index_next_rows
        monkeypatch.setattr(fts_rebuild, "_index_next_rows", lambda *args: session.search("common") and real(*args))
    with closing(B._open_background_connection(str(db))) as other:
        B._rebuild_beside(other, SPEC, now=None)
    message = {"role": "user", "content": "zebra"}
    session.append("s", message) if save == "append" else session.append_batch("s", [message])
    assert len(session.search("zebra")) == 1
    _assert_sound(db)


def test_an_engine_start_leaves_tables_alone_that_no_rebuild_made(db, monkeypatch):
    names = ("messages_fts_retired_backup", "messages_fts_retired_data", "messages_fts_rebuild")
    store = _store(db)
    for name in names:
        store._conn.execute(f"CREATE TABLE {name}(x)")
        store._conn.execute(f"INSERT INTO {name} VALUES(1)")
    store._conn.commit()
    store.close()
    monkeypatch.setattr(fts_rebuild, "STALE_S", 0.0)
    MessageStore(db).close()
    B.join_background_integrity_scans(30)
    with sqlite3.connect(db) as conn:
        assert [conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in names] == [1, 1, 1]
    conn.close()


def test_a_cleanup_keeps_the_rebuild_that_another_process_starts_meanwhile(db, monkeypatch):
    store = _store(db)
    conn, other = B._open_background_connection(str(db)), B._open_background_connection(str(db))
    fts_rebuild._start(conn, SPEC)
    conn.execute("DROP TRIGGER messages_fts_rebuild_insert")
    conn.commit()
    real, started = fts_rebuild._paced, []

    def paced(on, step):
        if not started:  # the other process is faster
            started.append(1)
            real(other, lambda: fts_rebuild._start(other, SPEC))
            real(other, lambda: fts_rebuild._index_next_rows(other, SPEC, lambda: None))
        return real(on, step)

    monkeypatch.setattr(fts_rebuild, "_paced", paced)
    fts_rebuild.delete_leftovers(conn, SPEC)
    assert fts_rebuild.rebuild_was_started(conn, SPEC) and fts_rebuild._cursor(conn, SPEC) > 0
    assert fts_rebuild.rebuild_is_running(conn, SPEC)
    for each in (conn, other, store):
        each.close()


def test_a_rebuild_that_another_process_gave_up_is_no_success(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    real, seen = fts_rebuild._index_next_rows, []

    def next_rows(*args):
        seen.append(1)
        if len(seen) == 3:
            fts_rebuild._forget(args[0], SPEC)  # as the other process does it
        return real(*args)

    monkeypatch.setattr(fts_rebuild, "_index_next_rows", next_rows)
    with pytest.raises(sqlite3.OperationalError, match="gave up.*old index is kept"):
        B.repair_external_content_fts(store._conn, SPEC)
    assert B.external_content_fts_needs_repair(store._conn, SPEC)


def test_a_batch_that_finds_the_disk_full_removes_the_new_index(db, monkeypatch):
    store = _store(db)
    _lose_a_row(store._conn)
    real, seen = fts_rebuild._index_next_rows, []

    def next_rows(conn, *args):
        seen.append(1)
        if len(seen) == 3:  # SQLite's own error, with its code
            conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
            try:
                conn.execute("CREATE TABLE filler AS SELECT zeroblob(1000000) AS x")
            finally:
                conn.execute("PRAGMA max_page_count = 1000000")
        return real(conn, *args)

    monkeypatch.setattr(fts_rebuild, "_index_next_rows", next_rows)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        B.repair_external_content_fts(store._conn, SPEC)
    names = {row[0] for row in store._conn.execute("SELECT name FROM sqlite_master")}
    assert "messages_fts" in names and not [n for n in names if "_rebuild" in n or "_retired_" in n]
    assert store.search("common")


def test_an_engine_start_that_saw_the_damage_too_late_keeps_the_new_triggers(db):
    store = _store(db)  # sound again: another process has just swapped
    B._mark_structural_rebuild_pending(store._conn, SPEC, now=time.time())
    assert not B._fts_missing_triggers(store._conn, SPEC)
    assert B.load_integrity_failed(store._conn, SPEC) is None
    store.close()


def test_repair_apply_is_not_part_of_another_threads_open_ingest(db, monkeypatch):
    """On the shared connection it was, and the whole rebuild then ran inside that one transaction."""
    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(db.parent))
    engine._store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(ROWS)])
    _lose_a_row(engine._store._conn)
    shared, join = engine._store._conn, command.join_background_integrity_scans

    def ingest_opens():
        join()
        shared.execute("INSERT INTO messages(session_id, role, content, search_content, timestamp) "
                       "VALUES('s', 'user', 'mid ingest', 'mid ingest', 1)")
        threading.Timer(0.3, shared.commit).start()

    monkeypatch.setattr(command, "join_background_integrity_scans", ingest_opens)
    text = handle_lcm_command("doctor repair apply", engine)
    assert not shared.in_transaction
    assert "status: ok" in text and "messages_fts_rebuilt: yes" in text
    engine.shutdown()
    _assert_sound(db)


class _Now:
    @staticmethod
    def now():
        return _Now

    @staticmethod
    def strftime(_format):
        return "now"


def test_a_save_does_not_wait_for_the_backup_that_repair_apply_makes(db, tmp_path, monkeypatch):
    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(db.parent))
    store = engine._store
    store.append("s", {"role": "user", "content": "before the backup"})
    holder = sqlite3.connect(tmp_path / "lcm-now.sqlite3", check_same_thread=False)
    holder.execute("CREATE TABLE t(x)")
    holder.execute("BEGIN EXCLUSIVE")  # the backup cannot end before this does

    monkeypatch.setattr(maintenance, "datetime", _Now)
    monkeypatch.setattr(engine, "backup_dir", lambda: tmp_path)
    backup, save = threading.Thread(target=maintenance.backup_database, args=(engine,)), threading.Thread(
        target=lambda: store.append("s", {"role": "user", "content": "during the backup"}))
    backup.start()
    backup.join(0.5)
    save.start()
    save.join(5)
    saved_meanwhile = not save.is_alive() and backup.is_alive()
    holder.rollback()
    holder.close()
    backup.join(10)
    save.join(10)
    assert saved_meanwhile
    engine.shutdown()
    copy = sqlite3.connect(tmp_path / "lcm-now.sqlite3")
    assert copy.execute("SELECT count(*) FROM messages").fetchone()[0] >= 1
    copy.close()


@pytest.mark.parametrize("message", ["database is locked", "database table is locked"])
@pytest.mark.parametrize("statement", ['"messages_fts_docsize"', 'PRAGMA table_info("messages_fts")'])
def test_a_lock_error_is_never_damage_where_nothing_can_be_cloned(db, monkeypatch, statement, message):
    def refuse(_source, _target):
        raise fts_integrity._clone_refused("Operation not supported")

    engine = LCMEngine(config=LCMConfig(database_path=str(db)), hermes_home=str(db.parent))
    engine._store.append_batch("s", [{"role": "user", "content": f"word{n} common"} for n in range(ROWS)])
    monkeypatch.setattr(fts_integrity, "COPY_IN_MEMORY_MAX_BYTES", 0)
    monkeypatch.setattr(fts_integrity, "_clone_file", refuse)
    real = GuardedConnection._call

    def call(conn, name, *args, **kwargs):
        if args and statement in str(args[0]):
            raise sqlite3.OperationalError(message)
        return real(conn, name, *args, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(GuardedConnection, "_call", call)
        preview = handle_lcm_command("doctor repair", engine)
        applied = handle_lcm_command("doctor repair apply", engine)
        B._run_background_integrity_scan(str(db), SPEC, time.time())
    assert f"messages_fts: unchecked: {message}" in preview and "repair-needed" not in preview
    assert message in applied and "rebuilt: yes" not in applied and "status: ok" not in applied
    assert B.load_integrity_failed(engine._store._conn, SPEC) is None
    assert "status: ok" in handle_lcm_command("doctor repair", engine)
    engine.shutdown()
