"""Step 2c of session files (card t_b3219f37): ``state.db`` refuses a write to a heated session, a file is named by
its generation, a fold writes home in bounded transactions under the file's write lock, and there is one way out of a
fold that refuses."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from persistence import PersistenceError
from persistence.core.admin import SESSION_ID_BLOCK
from persistence.core.errors import SessionFileDamaged, SessionFileRefused
from persistence.sqlite._schema_ddl import SESSION_FILE_GUARD, has_session_file_home
from persistence.sqlite.admin import session_file, session_move
from tests.fixtures.storage_seed import seed_messages
from tests.persistence_sqlite.admin.test_session_files import _digests, _files, _home, _pool, _registry, _seeded
from tests.persistence_sqlite.conftest import store_for
from tests.waiting import wait_until

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"
HOME_WRITES = {
    "a new message": "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('one', 'user', 'late', 9.0)",
    "a rewind": "UPDATE messages SET active = 0 WHERE session_id = 'one'",
    "an edit": "UPDATE messages SET content = 'edited' WHERE session_id = 'one'",
    "a cleared transcript": "DELETE FROM messages WHERE session_id = 'one'",
    "a row moved in": "UPDATE messages SET session_id = 'one' WHERE session_id = 'two'",
    "a new prompt": "UPDATE sessions SET system_prompt = 'another' WHERE id = 'one'",
    "usage": "UPDATE sessions SET input_tokens = input_tokens + 5, title = 't' WHERE id = 'one'",
    "a usage row": "UPDATE session_model_usage SET input_tokens = 50 WHERE session_id = 'one'",
    "a tool attempt": "INSERT INTO tool_attempts SELECT MIN(id), 'call', 'attempt' FROM messages WHERE session_id = 'one'",
    "the session row": "DELETE FROM sessions WHERE id = 'one'",
}


def _trash(scope) -> list[str]:
    return sorted(entry.name for entry in (_home(scope) / "sessions" / ".trash").iterdir()
                  if not entry.name.endswith(("-wal", "-shm")))


def _drop_guards(scope) -> None:
    """A store that lost its guard triggers: what the fold-time checks are still there for."""
    with closing(sqlite3.connect(store_for(scope))) as conn:
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE ?",
                                    (f"{SESSION_FILE_GUARD}%",)).fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        conn.commit()


def _as_another_process(monkeypatch) -> None:
    """Let this process trash a file its pool still has open, as another process would."""
    monkeypatch.setattr(session_file, "has_live_connection", lambda path: False)


# ── A: state.db refuses a write to a heated session ──


@pytest.mark.parametrize("sql", HOME_WRITES.values(), ids=list(HOME_WRITES))
def test_state_db_refuses_a_write_to_a_heated_session_so_a_fold_has_nothing_to_undo(backend, scope_a, sql):
    """Each of these, made on ``state.db`` after the heat, was put back by the fold while it answered ``folded``
    (reader's item 2, Prism 525337e3097a and 12528b9cac8a). It is refused when it is made."""
    admin = _seeded(backend, scope_a, "one", "two")
    before = _digests(scope_a)
    admin.heat_session("one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        with pytest.raises(sqlite3.IntegrityError, match=SESSION_FILE_GUARD):
            conn.execute(sql)
        conn.rollback()
        # What the file does not own stays writable, and a turn-owned column that is named but keeps its value.
        conn.execute("UPDATE sessions SET title = 'renamed', input_tokens = input_tokens WHERE id = 'one'")
        conn.execute("UPDATE messages SET content = content WHERE session_id = 'two'")
        conn.rollback()
    assert _digests(scope_a) == before
    assert admin.fold_session("one").status == "folded" and _digests(scope_a) == before
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session_file_pass").fetchone()[0] == 0
        conn.execute(sql)  # the home file holds the session again


def test_a_turn_on_a_heated_session_fails_at_its_first_store_write(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    before = _digests(scope_a)
    admin.heat_session("one")
    with pytest.raises(PersistenceError, match=SESSION_FILE_GUARD):
        seed_messages(backend.open(scope_a), "one", {"role": "user", "content": "written at home"})
    assert admin.fold_session("one").status == "folded" and _digests(scope_a) == before
    seed_messages(backend.open(scope_a), "one", {"role": "user", "content": "written at home"})


def test_a_heated_session_refuses_its_own_activity_stamp_and_no_other(backend, scope_a):
    """The stamps of one process share a statement, which the guard of one session aborts for all."""
    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    sessions = backend.open(scope_a).sessions
    at = time.time() + 10
    with pytest.raises(SessionFileRefused):
        sessions.touch_activity("one", at, description="working")
    sessions.touch_activity("two", at, description="working")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT last_activity_at FROM sessions WHERE id = 'two'").fetchone()[0] == at


def test_a_store_that_lost_a_guard_is_not_prepared_until_prepare_makes_it_again(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    _drop_guards(scope_a)
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert not has_session_file_home(conn)
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("one")
    assert refused.value.reason == "unprepared"
    admin.prepare_session_files()
    admin.heat_session("one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(HOME_WRITES["an edit"])


def test_no_statement_replaces_a_message_row():
    """Operator ruling of 12-27 on the rule for fault A, point (e): ``INSERT OR REPLACE`` deletes the row it
    collides with without firing a delete trigger, so no guard sees it. None may be written against ``messages``."""
    import re
    from pathlib import Path

    import persistence

    found = [str(path) for path in Path(persistence.__file__).parent.rglob("*.py")
             if re.search(r"REPLACE\s+INTO\s+messages\b", path.read_text(encoding="utf-8"), re.IGNORECASE)]
    assert not found


# ── B, C: a file is named by its generation ──


def test_a_writer_the_pool_kept_does_not_write_the_file_of_an_earlier_heat(backend, scope_a, monkeypatch):
    """Another process folds the session and heats it again behind a connection the pool kept: the write was
    acknowledged and went into the old file, by then in the trash (reader's item 1)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        conn.execute(INSERT, ("before", "u0"))
    _as_another_process(monkeypatch)
    assert admin.fold_session("one").status == "folded" and admin.heat_session("one").status == "heated"
    with pytest.raises(SessionFileRefused) as refused, pool.use("one") as conn:
        conn.execute(INSERT, ("lost", "u1"))
    assert refused.value.reason == "state" and pool.open_ids() == []
    with pool.use("one") as conn:  # the next entry opens the file the registry names
        assert session_file.block_of(conn) == 2 * SESSION_ID_BLOCK
        conn.execute(INSERT, ("kept", "u2"))
    pool.close()
    assert admin.fold_session("one").status == "folded"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages WHERE id >= ? ORDER BY id",
                                               (SESSION_ID_BLOCK,))] == ["before", "kept"]


def test_a_faithful_copy_of_the_file_folds_and_the_file_of_an_earlier_heat_does_not(backend, scope_a, tmp_path):
    """Prism 7ac17cf49193: a copy or restore of a profile gives every file a new device and inode. The registry names
    a file by the generation the file itself records, so the copy folds; a file an earlier heat made is refused."""
    admin = _seeded(backend, scope_a, "one")
    before = _digests(scope_a)
    path = session_file.path_for(_home(scope_a), "one")
    admin.heat_session("one")
    (tmp_path / "first.db").write_bytes(path.read_bytes())
    copy = path.with_suffix(".copy")
    copy.write_bytes(path.read_bytes())
    os.replace(copy, path)  # every byte, another inode
    assert _registry(scope_a, "one")[1] != (path.stat().st_dev, path.stat().st_ino)
    assert admin.fold_session("one").status == "folded" and _digests(scope_a) == before
    admin.heat_session("one")
    os.replace(tmp_path / "first.db", path)  # the file of the first heat, where the second heat's was
    pool = _pool(admin, scope_a)
    for attempt in (lambda: admin.fold_session("one"), lambda: pool.use("one").__enter__()):
        with pytest.raises(SessionFileRefused) as refused:
            attempt()
        assert refused.value.reason == "state"
    assert _registry(scope_a, "one")[0] == "file" and not session_file.retired(path, "one")


def test_an_older_copy_of_the_file_is_not_folded_over_what_a_later_version_brought_home(backend, scope_a):
    """Prism de228b443075: a generation names a heat, and an older copy of the file has it too. Folded after a
    later version had come home, it deleted that version's rows from ``state.db`` and answered ``folded``."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    older = path.read_bytes()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("late", "u1"))
        conn.commit()

    def dies_once_home(step: str) -> None:
        if step == "fold:2":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        admin.fold_session("one", on_step=dies_once_home)
    _restored(path, older)  # the file as it was before the turn
    held = _digests(scope_a)
    with pytest.raises(SessionFileRefused, match="release one --discard-file") as refused:
        admin.fold_session("one")
    assert refused.value.reason == "stale" and _registry(scope_a, "one")[0] == "file" and _digests(scope_a) == held
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'late'").fetchone()[0] == 1


def _restored(path, older: bytes) -> None:
    for side in ("-wal", "-shm"):
        path.with_name(path.name + side).unlink(missing_ok=True)
    path.write_bytes(older)


def test_an_older_copy_is_refused_after_a_fold_that_died_with_its_first_rows_home(backend, scope_a, monkeypatch):
    """Prism e7ae5d80bbe3, ac4c1ea5e86f: the version the stale check reads was written by the fold's LAST
    transaction, so after a fold that died before it an older copy passed, and its fold deleted the rows the dead
    fold had brought home and answered ``folded``."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    older = path.read_bytes()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("late", "u1"))
        conn.commit()
    with monkeypatch.context() as dying, pytest.raises(KeyboardInterrupt):
        dying.setattr(session_move._Fold, "_rest", lambda self, conn: (_ for _ in ()).throw(KeyboardInterrupt))
        admin.fold_session("one")
    _restored(path, older)
    held = _digests(scope_a)
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "stale" and _registry(scope_a, "one")[0] == "file" and _digests(scope_a) == held
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'late'").fetchone()[0] == 1


def test_an_older_copy_written_again_up_to_the_same_version_is_refused(backend, scope_a):
    """Prism 1b2406bd22f5: a restored copy that is written again reaches the version ``state.db`` was brought up to
    on another history. Its fold put ``replacement`` over ``original`` at home and answered ``folded``."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    older = path.read_bytes()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("original", "u1"))
        conn.commit()

    def dies_once_home(step: str) -> None:
        if step == "fold:2":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        admin.fold_session("one", on_step=dies_once_home)
    _restored(path, older)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("replacement", "u1"))
        conn.commit()
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "stale"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages WHERE message_uid = 'u1'")] == ["original"]


# ── D: the one way out of a fold that refuses ──


def test_a_fold_that_refuses_names_the_release_that_takes_the_session_out(backend, scope_a):
    """After ``home_written`` fold refused and release refused too (reader's item 3). ``release --discard-file`` says
    what each side holds and gives the session back with what ``state.db`` holds; the file is kept."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("only in the file", "u1"))
        conn.commit()
    _drop_guards(scope_a)
    seed_messages(backend.open(scope_a), "one", {"role": "user", "content": "written at home"})
    held = _digests(scope_a)
    for verb in (admin.fold_session, admin.release_session_file):
        with pytest.raises(SessionFileRefused, match="release one --discard-file") as refused:
            verb("one")
        assert refused.value.reason in ("home_written", "present")
    assert _digests(scope_a) == held  # a refused fold wrote nothing
    told = admin.release_session_file("one", dry_run=True, discard_file=True)
    assert (told.rows, told.file_rows, told.only_in_file, told.only_in_store) == (4, 4, 1, 1)
    assert _registry(scope_a, "one")[0] == "file"
    assert admin.release_session_file("one", discard_file=True) == told
    assert _registry(scope_a, "one") == (None, None) and _files(scope_a) == [] and _digests(scope_a) == held
    kept = _trash(scope_a)
    assert len(kept) == 1 and kept[0].endswith(".released")
    admin.sweep_session_files(now=time.time() + 10 * session_file.TRASH_KEEP_S)
    assert _trash(scope_a) == kept  # the only copy of what the file held: never swept
    with closing(sqlite3.connect(_home(scope_a) / "sessions" / ".trash" / kept[0])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'only in the file'").fetchone()[0] == 1


def test_a_row_written_at_home_while_a_fold_runs_is_not_deleted_by_it(backend, scope_a, monkeypatch):
    """Prism 1945e4eab04d: in a store that lost its guards a row committed to ``state.db`` after the fold's first
    look was taken as one the file no longer had, deleted, and the fold answered ``folded``."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        conn.execute(INSERT, ("only in the file", "u1"))
        conn.commit()
    _drop_guards(scope_a)
    write, writes = session_move._Fold.write, []

    def written_at_home_first(self, step, **kwargs):
        if not writes:  # after the fold's first look, before it reads what the file no longer has
            seed_messages(backend.open(scope_a), "one", {"role": "user", "content": "written at home"})
        writes.append(step)
        return write(self, step, **kwargs)

    monkeypatch.setattr(session_move._Fold, "write", written_at_home_first)
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "home_written" and _registry(scope_a, "one")[0] == "file"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'written at home'").fetchone()[0] == 1


def test_a_release_that_stops_halfway_has_kept_the_file_and_is_run_again(backend, scope_a, monkeypatch):
    """Prism 5f0a380ad971, f98c0abe6e46: the registry gave the session back first, so a release that stopped before
    the file was put aside (no ``.trash/``, a kill) left the only copy of the file's rows where the sweep deletes
    it, and no second release could keep it."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("only in the file", "u1"))
        conn.commit()
    trash = _home(scope_a) / "sessions" / ".trash"
    trash.rmdir()
    with pytest.raises(SessionFileRefused) as refused:
        admin.release_session_file("one", discard_file=True)
    assert refused.value.reason == "unprepared" and _registry(scope_a, "one")[0] == "file" and path.exists()
    trash.mkdir()

    def killed(*args, **kwargs):  # after the registry's statements, before their commit
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(session_move, "SessionFileRelease", killed)
        admin.release_session_file("one", discard_file=True)
    kept = _trash(scope_a)
    assert _registry(scope_a, "one")[0] == "file" and len(kept) == 1 and kept[0].endswith(".released")
    admin.sweep_session_files(now=time.time() + 10 * session_file.TRASH_KEEP_S)
    assert _trash(scope_a) == kept
    assert admin.release_session_file("one").rows == 3 and _registry(scope_a, "one") == (None, None)
    with closing(sqlite3.connect(trash / kept[0])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'only in the file'").fetchone()[0] == 1


def test_an_id_of_the_file_that_is_another_sessions_at_home_stops_the_fold_before_anything_hangs_on_it(backend, scope_a):
    """Prism 71d04b3fef60: the row was skipped and its tool attempt was still written, onto the other session's
    message, before the fold answered ``differs``."""
    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        row_id = conn.execute(INSERT, ("late", "u1")).lastrowid
        conn.execute("INSERT INTO tool_attempts VALUES (?, 'call', 'attempt')", (row_id,))
        conn.commit()
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, 'two', 'user', 'x', 9.0)",
                     (row_id,))
        conn.commit()
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "differs" and str(row_id) in str(refused.value)
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tool_attempts").fetchone()[0] == 0
        assert conn.execute("SELECT session_id, content FROM messages WHERE id = ?", (row_id,)).fetchone() == ("two", "x")


# ── E: a fold holds the file's write lock, offline too ──


@pytest.mark.parametrize("offline", [False, True])
def test_a_fold_is_busy_while_a_writer_holds_a_row_it_has_not_committed(backend, scope_a, offline):
    """Prism d2752fc1d8fc: an offline fold read the file through a read-only connection, so a writer that committed
    after the fold's snapshot left its row in a file the registry no longer named."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"), isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(INSERT, ("late", "u1"))
        assert admin.fold_session("one", offline=offline).status == "busy" and _registry(scope_a, "one")[0] == "file"
        writer.execute("COMMIT")
    assert admin.fold_session("one", offline=offline).status == "folded"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'late'").fetchone()[0] == 1


# ── H: a fold writes home in bounded transactions ──


def test_a_fold_that_dies_between_two_of_its_transactions_is_run_again(backend, scope_a, monkeypatch):
    """A fold of many rows is many short home transactions, the registry's the last: one that dies after the first
    leaves those rows at home, the session in its file, and the next fold finishes."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        for index in range(7):
            conn.execute(INSERT, (f"row {index}", f"u{index}"))
        expected = [tuple(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")]
    pool.close()
    monkeypatch.setattr(session_move, "FOLD_BATCH_ROWS", 4)
    write, writes = session_move._Fold.write, []

    def dies_at_the_second(self, step, **kwargs):
        if len(writes) == 1:
            raise KeyboardInterrupt
        writes.append(step)
        return write(self, step, **kwargs)

    monkeypatch.setattr(session_move._Fold, "write", dies_at_the_second)
    with pytest.raises(KeyboardInterrupt):
        admin.fold_session("one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE id >= ?", (SESSION_ID_BLOCK,)).fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM session_file_pass").fetchone()[0] == 0
    assert _registry(scope_a, "one")[0] == "file"
    monkeypatch.setattr(session_move._Fold, "write", write)
    done = admin.fold_session("one")
    assert (done.status, done.rows) == ("folded", 3) and done.longest_hold_s > 0
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT * FROM messages WHERE session_id = 'one' ORDER BY id").fetchall() == expected


# ── I: a row of a file stays in the file's block ──


def test_a_file_refuses_a_row_moved_to_an_id_outside_its_block(backend, scope_a):
    """Reader's S5: the block trigger was on INSERT only."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        row_id = conn.execute(INSERT, ("in the block", "u1")).lastrowid
        conn.execute("UPDATE messages SET id = ? WHERE id = ?", (row_id + 5, row_id))
    for outside in (2 * SESSION_ID_BLOCK, SESSION_ID_BLOCK - 1):
        with pytest.raises(sqlite3.IntegrityError, match="session_file_block"), pool.use("one") as conn:
            conn.execute("UPDATE messages SET id = ? WHERE id = ?", (outside, row_id + 5))
    with pool.use("one") as conn:
        assert conn.execute("SELECT MAX(id) FROM messages").fetchone()[0] == row_id + 5
    pool.close()


# ── the pool's lock ──


def test_a_file_that_is_slow_to_open_does_not_hold_up_another_sessions_entry(backend, scope_a, monkeypatch):
    """Operator's read of 12-27: the file was opened (a BEGIN IMMEDIATE that waits up to a second, and a registry
    read) while the pool's lock was held, so one slow file stalled every other session's entry."""
    admin = _seeded(backend, scope_a, "slow", "fast")
    admin.heat_session("slow")
    admin.heat_session("fast")
    pool, opening, let_go, open_writer = _pool(admin, scope_a), threading.Event(), threading.Event(), session_file.open_writer

    def held_up(path, session_id, **kwargs):
        if session_id == "slow":
            opening.set()
            assert let_go.wait(30)
        return open_writer(path, session_id, **kwargs)

    monkeypatch.setattr(session_file, "open_writer", held_up)
    entered = []

    def use_slow():
        with pool.use("slow"):
            entered.append("slow")

    thread = threading.Thread(target=use_slow)
    thread.start()
    try:
        assert opening.wait(30)
        with pool.use("fast") as conn:  # would wait on the pool's lock for as long as the slow open takes
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
        assert entered == [] and pool.open_ids() == ["slow", "fast"]
    finally:
        let_go.set()
        thread.join(30)
    assert wait_until(lambda: entered == ["slow"])
    pool.close()


# ── Prism's round on #1860 ──


def test_a_fold_gives_up_only_the_damaged_file_it_read(backend, scope_a):
    """Prism 2f9cfbe84ef5: a damaged fold cleared the registry and then moved whatever was at the path. A file that
    took the damaged one's place (another heat's) keeps its registry row and stays where it is."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    damaged = os.stat(path)
    copy = path.with_suffix(".copy")
    copy.write_bytes(path.read_bytes())
    os.replace(copy, path)  # what a heat that ran in between leaves at the path
    session_move._give_up(admin, "one", path, damaged)
    assert _registry(scope_a, "one")[0] == "file" and _files(scope_a) == ["one.db"] and _trash(scope_a) == []
    assert admin.fold_session("one").status == "folded"


def test_a_damaged_file_is_not_given_up_when_there_is_no_trash_to_keep_it_in(backend, scope_a):
    """Prism 6ccc8bcc8c4c: with ``.trash/`` gone the fold said the file was kept and left it in its shard with no
    registry row, where the sweep deletes it."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    os.truncate(path, path.stat().st_size // 2)
    os.rmdir(_home(scope_a) / "sessions" / ".trash")
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "unprepared" and _registry(scope_a, "one")[0] == "file" and _files(scope_a) == ["one.db"]
    with pytest.raises(SessionFileRefused):
        session_file.to_trash(path)
    admin.prepare_session_files()
    with pytest.raises(SessionFileDamaged):
        admin.fold_session("one")
    assert _registry(scope_a, "one") == (None, None) and len(_trash(scope_a)) == 1


def test_two_ids_that_differ_in_case_only_do_not_share_a_file(backend, scope_a):
    """Prism 0c36cfc06d26: on a volume that folds case the two ids are one path, and the second heat trashed the
    first session's live file."""
    def shard(name: str) -> str:
        return hashlib.sha256(name.encode()).hexdigest()[:2]

    lower = next(f"s{index}" for index in range(100_000) if shard(f"s{index}") == shard(f"S{index}"))
    admin = _seeded(backend, scope_a, lower, lower.upper())
    admin.heat_session(lower)
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session(lower.upper())
    assert refused.value.reason == "name" and _files(scope_a) == [f"{lower}.db"] and _trash(scope_a) == []
    assert admin.fold_session(lower).status == "folded" and admin.heat_session(lower.upper()).status == "heated"


def test_a_file_missing_from_a_directory_on_another_volume_is_not_taken_as_lost(backend, scope_a):
    """Prism 40106864386b: a volume that is not mounted shows the empty directory under its mount point, and release
    gave the session up on it."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    path.rename(path.with_suffix(".elsewhere"))
    with closing(sqlite3.connect(store_for(scope_a))) as conn:  # the file was made on another volume than this one
        conn.execute("UPDATE session_file_positions SET device = device + 1")
        conn.commit()
    for dry_run in (True, False):
        with pytest.raises(SessionFileRefused, match="--discard-file") as refused:
            admin.release_session_file("one", dry_run=dry_run)
        assert refused.value.reason == "unknown" and _registry(scope_a, "one")[0] == "file"
    assert admin.release_session_file("one", discard_file=True).rows == 3  # a home that was copied to another volume
    assert _registry(scope_a, "one") == (None, None)


def test_prepare_leaves_a_file_that_is_at_the_name_its_probe_used_to_take(backend, scope_a):
    """Prism 6e3edc539373: the WAL probe opened ``sessions/.probe-<pid>.db`` whoever had made it and unlinked it."""
    admin = _seeded(backend, scope_a)
    theirs = _home(scope_a) / "sessions" / f".probe-{os.getpid()}.db"
    theirs.write_bytes(b"not the probe's")
    admin.prepare_session_files()
    assert theirs.read_bytes() == b"not the probe's"
    assert [entry.name for entry in (_home(scope_a) / "sessions").glob(".probe-*")] == [theirs.name]


# ── a recovery of a store with a session in a file ──


def test_a_recovery_reads_the_registry_whatever_else_the_store_lost_and_keeps_the_positions(backend, scope_a, tmp_path):
    """Prism e66421b18666: with ``session_id_blocks`` gone the output had no ``file_state`` column, so the session
    in a file was copied as one the store held whole and the report said complete. Prism 8de9c18cf7c1: the output
    had no ``session_file_positions`` row, so put back beside the files it could neither fold nor release."""
    from persistence.sqlite.admin import SQLiteStoreAdmin

    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("only in the file", "u1"))
        conn.commit()
    backend.close()
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        positions = conn.execute("SELECT * FROM session_file_positions").fetchall()
        generation = conn.execute("SELECT generation FROM session_file_positions").fetchone()[0]
        conn.execute("DROP TABLE session_id_blocks")
        # Prism 88119500cab5: a damaged timestamp cell of the session's stale home rows, which the recovery rewrites.
        conn.execute("INSERT INTO session_file_pass VALUES ('one')")
        conn.execute("UPDATE messages SET timestamp = 5.49e+246 WHERE session_id = 'one'")
        conn.execute("DELETE FROM session_file_pass")
        conn.commit()
    report = SQLiteStoreAdmin.recover_transcripts(store_for(scope_a), tmp_path / "recovered.db")
    assert report["complete"] is False and report["verification"]["sessions_in_files"] == ["one"]
    with closing(sqlite3.connect(tmp_path / "recovered.db")) as conn:
        assert conn.execute("SELECT * FROM session_file_positions").fetchall() == positions and positions
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'one'").fetchone()[0] == 3
        assert has_session_file_home(conn)  # with the guards, made after the rows were copied in
    # Put back beside the file, the recovered store checks the session in.
    os.replace(tmp_path / "recovered.db", store_for(scope_a))
    for side in ("-wal", "-shm"):
        store_for(scope_a).with_name(store_for(scope_a).name + side).unlink(missing_ok=True)
    admin = backend.open_profile_repair(scope_a, read_only=False)
    # Prism e166fad66551: the block of the file the registry still names is not handed to the next heat.
    admin.heat_session("two")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "two"))) as conn:
        assert session_file.block_of(conn) > generation
    assert admin.fold_session("one").status == "folded" and admin.fold_session("two").status == "folded"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'only in the file'").fetchone()[0] == 1


# ── step 2d (card t_9efd679a): what the reader's reverts left green ──


def _fold_transactions(admin, scope, monkeypatch, *, slow_from: int) -> list[int]:
    """Fold session ``one`` after its file was given 2,500 new messages; how many message rows each home
    transaction brought. From the ``slow_from``-th on, every transaction counts as one that held the lock too long."""
    with closing(sqlite3.connect(session_file.path_for(_home(scope), "one"))) as conn:
        conn.executemany(INSERT, [(f"row {index}", f"p{index}") for index in range(2500)])
        conn.commit()
    write, counts, home = session_move._Fold.write, [], sqlite3.connect(store_for(scope))

    def counted(self, step, **kwargs):
        monkeypatch.setattr(session_move, "FOLD_HOLD_S", 0.0 if len(counts) >= slow_from else 1e9)
        before = home.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'one'").fetchone()[0]
        try:
            return write(self, step, **kwargs)
        finally:
            counts.append(home.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'one'").fetchone()[0] - before)

    monkeypatch.setattr(session_move._Fold, "write", counted)
    with closing(home):
        assert admin.fold_session("one").status == "folded"
    return [count for count in counts if count]


def test_a_fold_never_brings_more_than_500_message_rows_in_one_home_transaction(backend, scope_a, monkeypatch):
    """The reader changed 500 to 5,000,000 and every test stayed green. It starts small and doubles while each
    transaction is quick."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    assert _fold_transactions(admin, scope_a, monkeypatch, slow_from=10 ** 6) == [100, 200, 400, 500, 500, 500, 300]


def test_a_fold_halves_its_transactions_after_one_that_held_the_lock_too_long(backend, scope_a, monkeypatch):
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    counts = _fold_transactions(admin, scope_a, monkeypatch, slow_from=3)
    assert counts[:7] == [100, 200, 400, 500, 250, 125, 100] and set(counts[7:-1]) == {100} and sum(counts) == 2500


def test_a_fold_stays_off_the_home_lock_after_each_transaction_for_as_long_as_it_held_it(backend, scope_a, monkeypatch):
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        conn.executemany(INSERT, [(f"row {index}", f"p{index}") for index in range(300)])
        conn.commit()
    write, held, slept = session_move._Fold.write, [], []

    def timed(self, step, **kwargs):
        try:
            return write(self, step, **kwargs)
        finally:
            held.append(self.longest_hold_s)

    monkeypatch.setattr(session_move._Fold, "write", timed)
    monkeypatch.setattr(session_move.time, "sleep", slept.append)
    done = admin.fold_session("one")
    # One pause per home transaction, none of them longer than the longest hold, and that one among them.
    assert len(slept) == len(held) >= 3 and max(slept) == done.longest_hold_s == held[-1] > 0


def test_a_file_that_opens_and_fails_its_check_is_given_up_and_kept(backend, scope_a):
    """The reader's revert of the call that gives the file up raised TypeError and no test saw it: every damaged
    file a test made failed to open. This one opens, holds its session, and fails ``quick_check``."""
    admin = _seeded(backend, scope_a, "one")
    before = _digests(scope_a)
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with open(path, "r+b") as file:  # the count of free pages in the header: the file has none
        file.seek(36)
        file.write((5).to_bytes(4, "big"))
    with pytest.raises(SessionFileDamaged, match="Freelist"):
        admin.fold_session("one")
    assert _registry(scope_a, "one") == (None, None) and _digests(scope_a) == before and _files(scope_a) == []
    assert [name.rsplit(".", 1)[1] for name in _trash(scope_a)] == ["damaged"]
    admin.sweep_session_files(now=time.time() + 10 * session_file.TRASH_KEEP_S)
    assert len(_trash(scope_a)) == 1
