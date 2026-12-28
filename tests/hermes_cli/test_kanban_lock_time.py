"""The board's one write lock is not held while the disk is slow (t_5f2a0f7b)."""
import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_journal
from hermes_cli.kanban_lock_time import heartbeat_txn

SLOW_FSYNC = 0.15


def _running_card(conn, claimer="w"):
    tid = kb.create_task(conn, title="card", assignee="alpha")
    assert kb.claim_task(conn, tid, claimer=claimer)
    return tid


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        yield conn, _running_card(conn)


@pytest.fixture
def slow_disk(board, monkeypatch):
    """Every fsync Python makes takes ``SLOW_FSYNC``; yields the board connection's ``in_transaction`` at each one."""
    seen, real = [], os.fsync

    def fsync(fd):
        seen.append(board[0].in_transaction)
        threading.Event().wait(SLOW_FSYNC)      # health: allow HX013 -- the slow disk is the condition under test
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return seen


def _entries(conn):
    return list(kanban_journal.read_entries(kb._journal_board_slug(conn)))


def _settings(conn):
    return [conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("synchronous", "wal_autocheckpoint")]


@pytest.mark.requires_wal
def test_heartbeats_on_a_loaded_board_make_no_fsync_under_the_lock(board, monkeypatch):
    conn, _ = board
    cards = [_running_card(conn, f"w{i}") for i in range(8)]
    here = threading.local()        # the connection whose transaction this thread has open
    commits, under_lock, failed = [], [], []
    boundary, fsync = kbc._execute_boundary_with_retry, os.fsync

    def at_boundary(own, sql):
        if sql == "COMMIT":
            commits.append(_settings(own))      # what decides whether SQLite syncs inside this COMMIT
        boundary(own, sql)
        here.conn = own

    def counted(fd):
        if here.conn.in_transaction:
            under_lock.append(fd)
        fsync(fd)

    monkeypatch.setattr(kbc, "_execute_boundary_with_retry", at_boundary)
    monkeypatch.setattr(os, "fsync", counted)

    def beat(i):
        for _ in range(13):
            with kbc.connect_closing() as own:
                here.conn = own
                if not (kb.heartbeat_claim(own, cards[i], claimer=f"w{i}") and kbd.heartbeat_worker(own, cards[i])):
                    failed.append(i)

    threads = [threading.Thread(target=beat, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert not failed and under_lock == []
    assert commits == [[1, 0]] * (8 * 13 * 2)       # NORMAL and no checkpoint: no WAL sync


@pytest.mark.requires_wal
def test_a_heartbeat_commits_without_an_fsync_and_the_next_write_has_one_again(board):
    conn, tid = board
    before = _settings(conn)
    assert before == [2, 100]                   # FULL
    with heartbeat_txn(conn):
        assert _settings(conn) == [1, 0]        # NORMAL, and never the one that checkpoints
    assert _settings(conn) == before
    with pytest.raises(KeyError):
        with heartbeat_txn(conn):
            raise KeyError(tid)
    assert _settings(conn) == before


@pytest.mark.requires_wal
# From SQLite 3.51 an ordinary commit runs its checkpoint itself, after COMMIT (kanban_lock_time.commit).
@pytest.mark.parametrize("note, at_commit", [
    (None, [1, 0]), ("checkpoint reached", [2, 0 if sqlite3.sqlite_version_info >= (3, 51, 0) else 100])])
def test_only_a_heartbeat_without_a_note_skips_the_commit_fsync(board, monkeypatch, note, at_commit):
    conn, tid = board
    seen, boundary = [], kbc._execute_boundary_with_retry

    def at_boundary(own, sql):
        if sql == "COMMIT":
            seen.append(_settings(own))
        boundary(own, sql)

    monkeypatch.setattr(kbc, "_execute_boundary_with_retry", at_boundary)
    assert kbd.heartbeat_worker(conn, tid, note=note)
    assert seen == [at_commit]


class _Faulty(sqlite3.Connection):
    """Raises ``fault[1]`` once, right after running a statement equal to ``fault[0]`` (before it, for a sqlite error)."""
    fault = None

    def execute(self, sql, *args):
        if self.fault is None or sql != self.fault[0]:
            return super().execute(sql, *args)
        (_, exc), self.fault = self.fault, None
        if not isinstance(exc, sqlite3.Error):
            super().execute(sql, *args)
        raise exc


@pytest.fixture
def wal_conn(tmp_path):
    conn = sqlite3.connect(tmp_path / "kanban.db", isolation_level=None, factory=_Faulty)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=100")
    conn.execute("CREATE TABLE beats (n)")
    yield conn
    conn.close()


@pytest.mark.parametrize("sql", ["PRAGMA synchronous=NORMAL", "PRAGMA wal_autocheckpoint=0", "BEGIN IMMEDIATE",
                                 "INSERT INTO beats VALUES (1)", "COMMIT"])
def test_an_interrupted_heartbeat_leaves_the_connection_as_it_was(wal_conn, sql):
    wal_conn.fault = (sql, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        with heartbeat_txn(wal_conn):
            wal_conn.execute("INSERT INTO beats VALUES (1)")
    assert not wal_conn.in_transaction and _settings(wal_conn) == [2, 100]


@pytest.mark.parametrize("sql", ["PRAGMA synchronous=2", "PRAGMA wal_autocheckpoint=100"])
@pytest.mark.parametrize("exc", [sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()])
def test_a_connection_that_cannot_be_restored_is_closed(wal_conn, sql, exc):
    wal_conn.fault = (sql, exc)
    with pytest.raises(type(exc)):
        with heartbeat_txn(wal_conn):
            wal_conn.execute("INSERT INTO beats VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        wal_conn.execute("SELECT 1")


def test_a_heartbeat_gives_back_the_settings_it_found(wal_conn):
    wal_conn.execute("PRAGMA synchronous=EXTRA")
    wal_conn.execute("PRAGMA wal_autocheckpoint=7")
    with heartbeat_txn(wal_conn):
        assert _settings(wal_conn) == [1, 0]
    assert _settings(wal_conn) == [3, 7]


def test_a_rollback_journal_board_keeps_its_fsync(tmp_path):
    conn = sqlite3.connect(tmp_path / "kanban.db", isolation_level=None)
    conn.execute("PRAGMA journal_mode=DELETE")
    with heartbeat_txn(conn):
        assert _settings(conn)[0] == 2
    conn.close()


def test_the_dispatcher_sees_the_heartbeat_at_once_and_keeps_the_claim(board):
    conn, tid = board
    conn.execute("UPDATE tasks SET claim_expires = 1, last_heartbeat_at = 1 WHERE id = ?", (tid,))
    now = int(time.time())
    assert kb.heartbeat_claim(conn, tid, claimer="w") and kbd.heartbeat_worker(conn, tid, progress_at=now)
    with kbc.connect_closing() as dispatcher:
        assert kb.release_stale_claims(dispatcher) == 0
        row = dispatcher.execute("SELECT status, last_heartbeat_at, claim_expires, current_run_id FROM tasks "
                                 "WHERE id = ?", (tid,)).fetchone()
        assert row["status"] == "running" and row["last_heartbeat_at"] >= now < row["claim_expires"]
        assert dispatcher.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND run_id = ? "
                                  "AND kind = 'heartbeat'", (tid, row["current_run_id"])).fetchone()[0] == 1


@pytest.mark.parametrize("mode, synced_under_lock", [
    ("wal", [False]),               # one fsync for both lines, before add_comment returned
    ("delete", [True, True]),       # each before COMMIT: a power loss can still undo a commit there
])
def test_a_comment_is_journaled_under_the_lock_and_synced_by_journal_mode(
        board, slow_disk, monkeypatch, mode, synced_under_lock):
    conn, tid = board
    assert conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0] == mode
    appended, real = [], kanban_journal.append

    def append(*args, **kw):
        appended.append(conn.in_transaction)
        return real(*args, **kw)

    monkeypatch.setattr(kanban_journal, "append", append)
    kb.add_comment(conn, tid, "ace", "hello")
    assert appended == [True, True]     # the event and the body, in commit order
    assert slow_disk == synced_under_lock
    assert [e["kind"] for e in kanban_journal.read_entries(kb._journal_board_slug(conn))][-2:] == [
        "commented", "comment_body"]


@pytest.fixture
def journal_fds(board, monkeypatch):
    """``(name, inode)`` of every open, fsync and close of a journal file."""
    calls, fds = [], {}
    real_open, real_fsync, real_close = os.open, os.fsync, os.close

    def opened(path, *args, **kw):
        fd = real_open(path, *args, **kw)
        if str(path).endswith(".jsonl"):
            fds[fd] = os.fstat(fd).st_ino
            calls.append(("open", fds[fd]))
        return fd

    def synced(fd):
        if fd in fds:
            calls.append(("fsync", fds[fd]))
        real_fsync(fd)

    def closed(fd):
        if fd in fds:
            calls.append(("close", fds.pop(fd)))
        real_close(fd)

    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "close", closed)
    return calls


@pytest.mark.requires_wal
@pytest.mark.platforms("posix")
def test_the_fsync_reaches_the_file_that_got_the_lines_after_a_rename(board, journal_fds):
    conn, tid = board
    path = kanban_journal.journal_path(kb._journal_board_slug(conn))
    written = path.stat().st_ino

    def moved():
        path.rename(path.with_suffix(".old"))
        path.write_text("")

    with kb.write_txn(conn):
        kbc.on_commit(conn, moved)      # runs between the write and the fsync of the lines
        kb._journal_append(conn, tid, "one", {})
        kb._journal_append(conn, tid, "two", {})
        assert journal_fds == []
    assert journal_fds == [("open", written), ("fsync", written), ("close", written)]
    assert [json.loads(line)["kind"] for line in path.with_suffix(".old").read_text().splitlines()[-2:]] == ["one", "two"]


@pytest.mark.requires_wal
@pytest.mark.parametrize("nested", [False, True])
def test_a_rollback_leaves_no_line(board, journal_fds, nested):
    conn, tid = board

    def refused():
        with pytest.raises(KeyError):
            with kb.write_txn(conn, allow_nested=nested):
                kb._journal_append(conn, tid, "undone", {})
                raise KeyError(tid)
        assert journal_fds == []

    if not nested:
        refused()
        return
    with kb.write_txn(conn):
        refused()
        kb._journal_append(conn, tid, "kept", {})
    assert [name for name, _ in journal_fds] == ["open", "fsync", "close"]
    assert [e["kind"] for e in _entries(conn)][-1:] == ["kept"] and "undone" not in [e["kind"] for e in _entries(conn)]


@pytest.mark.requires_wal
def test_a_caught_savepoint_rollback_drops_its_lines_only(board, journal_fds):
    conn, tid = board
    before = len(_entries(conn))
    with kb.write_txn(conn):
        kb.add_comment(conn, tid, "ace", "kept 1")
        with pytest.raises(KeyError):
            with kb.write_txn(conn, allow_nested=True):
                kb.add_comment(conn, tid, "ace", "undone")
                raise KeyError(tid)
        with kb.write_txn(conn, allow_nested=True):
            kb.add_comment(conn, tid, "ace", "kept 2")
    said = [e["payload"]["body"] for e in _entries(conn)[before:] if e["kind"] == "comment_body"]
    assert said == ["kept 1", "kept 2"] == [r[0] for r in conn.execute("SELECT body FROM task_comments ORDER BY id")]
    assert [name for name, _ in journal_fds] == ["open", "fsync", "close"]      # still one per transaction


def _cut_first_write(monkeypatch, path, cut, then=lambda: None, full=False):
    """The disk takes ``cut(data)`` bytes of the first write to ``path``, then ``then`` runs; ``full``: no more after."""
    calls, real = [], os.write

    def write(fd, data):
        if os.fstat(fd).st_ino != path.stat().st_ino:
            return real(fd, data)
        calls.append(data)
        if len(calls) == 1:
            taken = real(fd, data[:cut(data)])
            then()
            return taken
        if full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(os, "write", write)


@pytest.mark.requires_wal
@pytest.mark.parametrize("full", [False, True])
def test_a_short_write_loses_no_line_or_says_how_many(board, monkeypatch, caplog, full):
    """The disk takes the first line and a part of the second; then the rest, or no more (a full disk)."""
    conn, tid = board
    before, health = len(_entries(conn)), kanban_journal.journal_health()
    _cut_first_write(monkeypatch, kanban_journal.journal_path(kb._journal_board_slug(conn)),
                     lambda data: data.index(b"\n", 1) + 20, full=full)
    with kb.write_txn(conn):
        for kind in ("one", "two", "three"):
            kb._journal_append(conn, tid, kind, {})
    now, lost = kanban_journal.journal_health(), 2 if full else 0
    assert [e["kind"] for e in _entries(conn)[before:]] == ["one", "two", "three"][:3 - lost]
    assert (now["written"] - health["written"], now["failed"] - health["failed"]) == (3 - lost, lost)
    assert ("2 line(s) lost" in caplog.text) == full


@pytest.mark.parametrize("left", [1, 2, 60, 10**6], ids=["no-newline", "no-brace", "inside", "nothing"])
def test_a_line_that_lands_behind_a_torn_one_is_kept_and_so_is_the_torn_one(board, monkeypatch, left):
    """``left``: how many bytes of the record the disk did not take before another process wrote its line."""
    conn, _ = board
    slug = kb._journal_board_slug(conn)
    before = len(_entries(conn))
    other = kanban_journal.OpenJournal(slug)
    kanban_journal.append(slug, "t_b", "theirs", {}, into=other)
    _cut_first_write(monkeypatch, kanban_journal.journal_path(slug), lambda data: max(0, len(data) - left), other)
    assert kanban_journal.append(slug, "t_a", "ours", {"body": "x" * 80})
    assert sorted(e["kind"] for e in _entries(conn)[before:]) == ["ours", "theirs"]


def test_a_disk_that_takes_no_whole_line_ends_the_write(board, monkeypatch):
    conn, _ = board
    slug, real = kb._journal_board_slug(conn), os.write
    before = len(_entries(conn))
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, data[:9]))
    assert kanban_journal.append(slug, "t_a", "lost", {}) is False
    monkeypatch.setattr(os, "write", real)
    assert kanban_journal.append(slug, "t_a", "next", {})
    assert [e["kind"] for e in _entries(conn)[before:]] == ["next"]


@pytest.mark.requires_wal
def test_another_writer_gets_the_lock_while_the_journal_write_is_stuck(board, monkeypatch):
    """macOS stops a write that makes a file longer for up to a second (t_da0ad835): nobody else may wait for it."""
    conn, tid = board
    stuck, go_on, real = threading.Event(), threading.Event(), os.write

    def write(fd, data):
        if b'"first"' in data:
            stuck.set()
            assert go_on.wait(60)
        return real(fd, data)

    monkeypatch.setattr(os, "write", write)

    def first():
        with kbc.connect_closing() as own, kb.write_txn(own):
            kb._journal_append(own, tid, "first", {})

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert stuck.wait(60)
        conn.execute("PRAGMA busy_timeout=0")
        with kb.write_txn(conn):
            kb._journal_append(conn, tid, "second", {})
    finally:
        go_on.set()
        thread.join(60)
    in_file = kanban_journal.journal_path(kb._journal_board_slug(conn)).read_text().splitlines()
    assert [json.loads(line)["kind"] for line in in_file if line][-2:] == ["second", "first"]
    assert [e["kind"] for e in _entries(conn)][-2:] == ["first", "second"]      # replay reads the commit order


@pytest.mark.requires_wal
@pytest.mark.platforms("posix")
def test_a_process_killed_after_the_board_call_returned_or_in_its_checkpoint_loses_no_line(board):
    """The journal's promise: a line is there for every write whose call returned. Also for one that was committed and
    then killed in the checkpoint, which can take seconds."""
    conn, tid = board
    child = """
import os, signal, sys
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
def die(sql=""):
    if sql.startswith(sys.argv[2]):
        os.kill(os.getpid(), signal.SIGKILL)
with kbc.connect_closing() as conn:
    if sys.argv[2]:
        conn.execute("PRAGMA wal_autocheckpoint=1")
        conn.set_trace_callback(die)
    kb.add_comment(conn, sys.argv[1], "ace", "said" + sys.argv[2])
    die()
"""
    wanted = ["said"]
    if sqlite3.sqlite_version_info >= (3, 51, 0):
        wanted.append("saidPRAGMA wal_checkpoint(PASSIVE)")
    for body in wanted:
        run = subprocess.run([sys.executable, "-c", child, tid, body[4:]], capture_output=True, text=True, timeout=120)
        assert run.returncode == -signal.SIGKILL, run.stderr
    in_db = [r[0] for r in conn.execute("SELECT body FROM task_comments WHERE task_id = ? ORDER BY id", (tid,))]
    assert in_db == wanted
    assert [e["payload"]["body"] for e in _entries(conn) if e["kind"] == "comment_body"] == wanted


def test_a_line_outside_write_txn_is_synced_at_once(board, slow_disk):
    conn, tid = board
    conn.execute("BEGIN IMMEDIATE")
    kb._journal_append(conn, tid, "note", {})
    assert slow_disk == [True]
    conn.execute("ROLLBACK")
