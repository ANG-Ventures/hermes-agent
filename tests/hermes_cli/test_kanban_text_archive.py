"""t_881a366b: ``hermes kanban text-archive`` moves the comments and body text of long-closed cards that Linear does not
hold to ``kanban-archive.db``, and any write that needs them again puts them back first. Synthetic, offline, the fake
provider only."""
from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sqlite3
import sys
import time
import zipfile

import pytest

from hermes_cli import backup, kanban_archive_read as kar, kanban_db as kb, kanban_linear_checkpoint as cp
from hermes_cli import kanban_linear_out as lo, kanban_text_archive as ta, kanban_transfer as kt
from hermes_cli.kanban_status_move import _set_status_direct
from tests.hermes_cli.test_kanban_linear_split_index import _board, _cold
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
A, B = "t_00000000", "t_00000001"                      # open, in Linear
OLD, UP, LONE, FRESH = "t_0000a001", "t_0000a002", "t_0000a003", "t_0000a004"
NOW = int(time.time())
AGO = NOW - 40 * 86400
BODY = "origin: x\n\nWhat the card said. ünï ✓ \x00 'q' \"d\"\r\n" + "line of the body\n" * 200
BELOW = 2**62
SWITCHES = "        checkpoint_as_of: true\n        withheld_texts: true\n"
ON = "        local_text_archive: true\n"


def _short(body, head="What the card said."):
    return {"sha256": ta.digest(body), "stub": f"{head}\n{ta.STUB_MARK}: {len(body)} chars archived]"}


STUBS = {card: _short(BODY) for card in (OLD, UP, LONE, FRESH, A, B)}


def _seed_closed():
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for card, at in ((OLD, AGO), (UP, AGO), (LONE, AGO), (FRESH, NOW - 3 * 86400)):
            conn.execute("INSERT INTO tasks (id, title, body, status, created_at, completed_at) VALUES (?, ?, ?, 'done', ?, ?)",
                         (card, f"closed {card}", BODY, at, at))
            for n in range(2):
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at, session_ref) "
                             "VALUES (?, 'lane-a', ?, ?, ?)", (card, f"comment {n} ✓\n\x00 of {card}", at + n, None if n else "s"))
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'blocks')", (UP, OLD))


def _make(tmp_path, monkeypatch, extra=SWITCHES + ON):
    fake = _board(tmp_path, monkeypatch, [1, 2], extra=extra)
    _seed_closed()
    first = cli("linear-sync")
    assert first["exit"] == 0 and "checkpoint: confirmed" in first["stdout"], first
    return fake


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    return _make(tmp_path, monkeypatch)


@contextlib.contextmanager
def _conn():
    with contextlib.closing(kb.connect()) as conn:
        yield conn


def _run(**kwargs):
    with _conn() as conn:
        return ta.run(conn, **{"comments_below": BELOW, "stubs": STUBS, **kwargs})


def _all(sql, *args):
    with _conn() as conn:
        return [tuple(r) for r in conn.execute(sql, args)]


def _text():
    """Every body and comment of the board, all columns."""
    return _all("SELECT id, title, body, status, completed_at FROM tasks ORDER BY id"), \
        _all("SELECT * FROM task_comments ORDER BY id")


def _held():
    return [r[0] for r in _all(f"SELECT task_id FROM {ta.TABLE} ORDER BY 1")]


def _witness():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))


def _digest():
    """The checkpoint of the board as it is now, whatever its serial."""
    done = cli("linear-sync")
    assert done["exit"] == 0 and "checkpoint: confirmed" in done["stdout"], done
    return {k: v for k, v in _witness().items() if k not in ("serial", "generation", "digest", cp.AS_OF)}


def test_archive_and_restore_are_exact_and_touch_no_other_card(fake):
    tasks, comments = _text()
    got = _run()
    assert (got["cards"], got["comments"], got["bodies"], got["skipped"]) == (3, 6, 3, 0) and _held() == [OLD, UP, LONE]
    short, left = _text()
    assert [r for r in short if r[0] not in _held()] == [r for r in tasks if r[0] not in _held()]
    assert {r[0]: r[2] for r in short if r[0] in _held()} == {c: STUBS[c]["stub"] for c in (OLD, UP, LONE)}
    assert left == [r for r in comments if r[1] not in _held()]
    assert not _all("SELECT * FROM kanban_capture_retained")   # the capture trigger's copy would keep the file as large
    assert _run()["cards"] == 0
    with _conn() as conn:
        assert kb.get_task(conn, OLD).body == BODY
        assert [c.body for c in kar.comments_with_archive(conn, OLD)] == [f"comment {n} ✓\n\x00 of {OLD}" for n in (0, 1)]
    shown = json.loads(cli("show", OLD, "--json")["stdout"])
    assert shown["task"]["body"] == BODY and len(shown["archived"]["comments"]) == 2
    assert json.loads(cli("text-archive", "restore", OLD)["stdout"])["restored"] == [OLD]
    assert json.loads(cli("text-archive", "restore", "--all")["stdout"])["restored"] == [UP, LONE]
    assert _text() == (tasks, comments)
    assert not _all("SELECT name FROM sqlite_master WHERE name LIKE 'kanban_text_archived%'")


def test_off_without_the_switch(tmp_path, monkeypatch, all_assignees_spawnable):
    _make(tmp_path, monkeypatch, extra=SWITCHES)
    before = _text()
    for action in ("plan", "run"):
        out = cli("text-archive", action, "--comments-below", str(BELOW))
        assert out["exit"] == 2 and "local_text_archive is not true" in out["stderr"] and _text() == before


# Each makes OLD ineligible, and nothing else about it.
HOLDS = {
    "sent earlier": "INSERT INTO kanban_linear_out_sent VALUES ('card', '{c}', 'r')",
    "a comment is in Linear": "INSERT INTO kanban_linear_out_sent SELECT 'comment', CAST(MIN(id) AS TEXT), 'r' "
                              "FROM task_comments WHERE task_id = '{c}'",
    "a removed link is in Linear": "INSERT INTO kanban_linear_out_confirmed VALUES ('link', 't_0000ffff>{c}', 1)",
    "a conflict": "INSERT INTO kanban_linear_out_conflict VALUES ('card', '{c}', 1, 'x', NULL)",
    "a person's relation names it": "CREATE TABLE IF NOT EXISTS linear_in_relations (child, blocker, name);"
                                    "INSERT INTO linear_in_relations VALUES ('%s', '{c}', 'x')" % A,
    "not excluded": "DELETE FROM kanban_linear_out_excluded WHERE card = '{c}'",
    "open child, any kind": "INSERT INTO task_links VALUES ('{c}', '%s', 'derived-from')" % A,
    "open parent": "INSERT INTO task_links VALUES ('%s', '{c}', 'blocks')" % A,
    "missing neighbour": "INSERT INTO task_links VALUES ('{c}', 't_0000ffff', 'blocks')",
    "its workspace is in use": "UPDATE tasks SET workspace_of = '{c}' WHERE id = '%s'" % A,
    "claimed": "UPDATE tasks SET claim_lock = 'x' WHERE id = '{c}'",
    "open run": "INSERT INTO task_runs (task_id, status, started_at) VALUES ('{c}', 'running', 1)",
    "unread event": "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, created_at) VALUES ('{c}', 'cli', 'c', 1);"
                    "INSERT INTO task_events (task_id, kind, created_at) VALUES ('{c}', 'completed', 1)",
    "a late comment": f"UPDATE task_comments SET created_at = {NOW} WHERE task_id = '{{c}}'",
    "closed too lately": f"UPDATE tasks SET completed_at = {NOW - 13 * 86400} WHERE id = '{{c}}'",
    "no close time": "UPDATE tasks SET completed_at = NULL WHERE id = '{c}'",
    "open": "UPDATE tasks SET status = 'blocked' WHERE id = '{c}'",
    "an earlier enrollment had it": f"CREATE TABLE kanban_linear_out_unenrolled_{'0' * 32}_confirmed (kind, key, generation);"
                                    f"INSERT INTO kanban_linear_out_unenrolled_{'0' * 32}_confirmed VALUES ('card', '{{c}}', 1)",
}


@pytest.mark.parametrize("why", HOLDS)
@pytest.mark.parametrize("when", ["before", "after the copy"])
def test_a_card_that_is_not_provably_local_and_idle_stays_whole(fake, monkeypatch, why, when):
    before = _all("SELECT body FROM tasks WHERE id = ?", LONE), _all("SELECT id, body FROM task_comments WHERE task_id = ?", LONE)

    def change():
        with _conn() as conn, kb.write_txn(conn):
            for sql in HOLDS[why].format(c=LONE).split(";"):
                conn.execute(sql)
    if when == "before":
        change()
    else:   # the write lock is what decides: another writer came between the copy and the delete
        real = ta._store
        monkeypatch.setattr(ta, "_store", lambda *a: (real(*a), change()))
    _run()
    assert LONE not in _held() and OLD in _held()
    assert before == (_all("SELECT body FROM tasks WHERE id = ?", LONE),
                      _all("SELECT id, body FROM task_comments WHERE task_id = ?", LONE))


def _edit_after_copy(monkeypatch, sql):
    real = ta._store

    def store(*args):
        real(*args)
        with _conn() as conn, kb.write_txn(conn):
            conn.execute(sql, (LONE,))
    monkeypatch.setattr(ta, "_store", store)


def test_a_comment_edited_after_its_copy_stops_the_run(fake, monkeypatch):
    _edit_after_copy(monkeypatch, "UPDATE task_comments SET body = 'edited' WHERE task_id = ?")
    with pytest.raises(ta.TextArchiveRefused, match="a comment changed after it was copied"):
        _run()
    assert _all("SELECT body FROM task_comments WHERE task_id = ?", LONE) == [("edited",)] * 2


def test_a_body_edited_after_its_copy_stays(fake, monkeypatch):
    _edit_after_copy(monkeypatch, "UPDATE tasks SET body = 'edited' WHERE id = ?")
    _run()
    assert _all("SELECT body FROM tasks WHERE id = ?", LONE) == [("edited",)]


def test_a_comment_no_reader_has_seen_keeps_its_card(fake):
    first = _all("SELECT MIN(id) FROM task_comments WHERE task_id = ?", LONE)[0][0]
    _run(comments_below=first + 1)
    assert LONE not in _held() and OLD in _held()


@pytest.mark.parametrize("sql, why", [
    ("CREATE TABLE kanban_linear_out_new (thing TEXT)", "unknown Linear table kanban_linear_out_new"),
    ("ALTER TABLE owed_wakes RENAME TO owed_wakes_x", "the board has no owed_wakes"),
])
def test_an_unknown_board_layout_refuses_the_run(fake, sql, why):
    before = _text()
    with _conn() as conn:
        conn.execute(sql)
        with pytest.raises(ta.TextArchiveRefused, match=why):
            ta.run(conn, comments_below=BELOW, stubs=STUBS)
        if "owed" in sql:
            conn.execute("ALTER TABLE owed_wakes_x RENAME TO owed_wakes")
    assert _text() == before


@pytest.mark.parametrize("state", ["pending", "as of no moment"])
def test_a_checkpoint_that_is_not_clean_refuses_the_run(fake, state):
    path = cp._path(kb.kanban_db_path().resolve())
    if state == "pending":
        cp._mark_pending(path, cp.read(path))
    else:
        cp._store(path, {k: v for k, v in cp.read(path).items() if k != cp.AS_OF})
    with pytest.raises(ta.TextArchiveRefused, match="not clean"):
        _run()
    assert _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY,)]


@pytest.mark.parametrize("stub", [_short(BODY + "edited"), {"sha256": ta.digest(BODY), "stub": "no mark"},
                                  {"sha256": ta.digest(BODY), "stub": BODY + ta.STUB_MARK}, None])
def test_a_body_with_no_fitting_short_form_stays(fake, stub):
    _run(stubs={} if stub is None else {OLD: stub})
    assert _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY,)]
    assert not _all("SELECT 1 FROM task_comments WHERE task_id = ?", OLD)


@pytest.mark.parametrize("at", ["_store", "_take", "commit"])
def test_an_interruption_loses_nothing(fake, monkeypatch, at):
    before = _text()

    class Killed(BaseException):
        pass

    def die(*_a, **_k):
        raise Killed
    if at == "commit":
        real = ta._take
        monkeypatch.setattr(ta, "_take", lambda *a: (real(*a), die()))
    else:
        monkeypatch.setattr(ta, at, die)
    with pytest.raises(Killed):
        _run()
    assert _text() == before
    monkeypatch.undo()


def test_a_second_run_after_an_interruption_finishes(fake, monkeypatch):
    before = _text()
    with monkeypatch.context() as m:
        m.setattr(ta, "_take", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            _run()
    assert _run()["cards"] == 3
    cli("text-archive", "restore", "--all")
    assert _text() == before


def test_a_later_comment_joins_the_archived_ones(fake):
    _run()
    with _conn() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'b', 'late', ?)", (OLD, AGO + 9))
    whole = _all("SELECT * FROM task_comments WHERE body = 'late'")
    assert _run()["comments"] == 1
    cli("text-archive", "restore", OLD)
    assert [r[3] for r in _all("SELECT * FROM task_comments WHERE task_id = ? ORDER BY id", OLD)][-1] == "late"
    assert _all("SELECT * FROM task_comments WHERE body = 'late'") == whole
    assert _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY,)]


# --- what needs the text again gets it first ----------------------------------------------------------------------------
def _reopen(conn):
    assert kb.reopen_task(conn, OLD, actor="lane-a", reason="needed again")[0]


def _direct(conn):
    assert _set_status_direct(conn, OLD, "todo")


def _child(conn):
    kb.create_task(conn, title="a follow-up", assignee="lane-a", parents=[OLD], session_id="s")


def _link(conn):
    kb.link_tasks(conn, OLD, A)


@pytest.mark.parametrize("act", [_reopen, _direct, _link, _child])
def test_a_card_that_comes_back_is_whole_with_its_ancestors_and_so_is_what_linear_gets(fake, act):
    before = _text()
    _run()
    with _conn() as conn:
        act(conn)
    assert _held() == [LONE]
    tasks, comments = _text()
    assert {r[0]: r[2] for r in tasks if r[0] in (OLD, UP)} == {OLD: BODY, UP: BODY}
    assert [r for r in comments if r[1] in (OLD, UP)] == [r for r in before[1] if r[1] in (OLD, UP)]
    with _conn() as conn:
        assert lo.included(conn, OLD) and lo.included(conn, UP)
    assert cli("linear-sync")["exit"] in (0, 3)
    sent = json.dumps(list(fake.issues.values()), default=str)
    assert "line of the body" in sent and ta.STUB_MARK not in sent


def test_an_edit_replaces_the_whole_body_and_a_blind_one_is_refused(fake):
    _run()
    with _conn() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="is archived"), kb.write_txn(conn):
            conn.execute("UPDATE tasks SET body = body || 'x' WHERE id = ?", (OLD,))
        assert kb.edit_task(conn, OLD, body="the new body")
        assert kb.get_task(conn, OLD).body == "the new body"
    assert OLD not in _held() and len(_all("SELECT 1 FROM task_comments WHERE task_id = ?", OLD)) == 2


@pytest.mark.parametrize("damage", ["UPDATE task_bodies SET body = 'other'", "UPDATE task_comments SET body = 'other'",
                                    "DELETE FROM task_comments", None])
def test_an_archive_that_lost_the_text_refuses_the_write_and_is_named(fake, damage):
    _run()
    path = kb.kanban_db_path().with_name(kar.ARCHIVE_NAME)
    if damage is None:
        path.unlink()
    else:
        with contextlib.closing(sqlite3.connect(path)) as arch, arch:
            arch.execute(damage)
    with _conn() as conn:
        with pytest.raises(sqlite3.OperationalError, match="archived text of " + OLD):
            _set_status_direct(conn, OLD, "todo")
        if damage is None or "bodies" in damage:   # never other text as the card's own
            assert kb.get_task(conn, OLD).body.startswith(STUBS[OLD]["stub"] + "\n[archived body unreadable:")
    assert _all("SELECT status FROM tasks WHERE id = ?", OLD) == [("done",)] and OLD in _held()


def test_a_writer_without_the_runtime_is_refused_only_on_an_archived_card(fake):
    """SQLite compiles all a statement could fire: one function call behind a status write stops it for every card."""
    before = _text()
    _run()
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path(), isolation_level=None)) as raw:
        capture = [r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'kanban_%' "
                                             "AND name NOT LIKE ? || '%'", (ta.TABLE,))]
        for name in capture:   # Linear's own refuse a raw writer by design; the archive's are what is tested
            raw.execute(f'DROP TRIGGER "{name}"')
        raw.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (A,))
        raw.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (A,))
        raw.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (FRESH,))
        raw.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (A, FRESH))
        raw.execute("DELETE FROM tasks WHERE id = 't_none'")
        for sql in ("UPDATE tasks SET status = 'todo' WHERE id = '%s'" % OLD,
                    "INSERT INTO task_links (parent_id, child_id) VALUES ('%s', '%s')" % (OLD, A),
                    "UPDATE task_links SET child_id = '%s' WHERE parent_id = '%s'" % (A, UP)):
            with pytest.raises(sqlite3.IntegrityError, match="archived text: hermes kanban text-archive restore"):
                raw.execute(sql)
    assert _held() == [OLD, UP, LONE]
    with _conn() as conn:
        _reopen(conn)
    assert [r[2] for r in _text()[0] if r[0] == OLD] == [r[2] for r in before[0] if r[0] == OLD]


def test_an_open_card_below_an_archived_one_is_continued_and_its_link_released(fake):
    """OLD (archived), then MID (closed, whole), then an open card: neither runtime write under OLD may be refused."""
    _run()
    with _conn() as conn:
        with kb.write_txn(conn):
            for name in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE ? || '_link'",
                                                    (ta.TABLE,))]:
                sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
                conn.execute(f"DROP TRIGGER {name}")   # as when the links were there before the archive run
            conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'blocks')", (OLD, FRESH))
            conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'after-merge')", (FRESH, A))
            conn.execute("UPDATE tasks SET workspace_path = '/tmp/w', workspace_kind = 'scratch' WHERE id = ?", (A,))
            conn.execute(sql)
        assert OLD in _held()
        with kb.write_txn(conn):
            conn.execute("UPDATE task_links SET kind = 'derived-from' WHERE parent_id = ?", (FRESH,))
        assert OLD in _held()
        kb.create_task(conn, title="goes on", assignee="lane-a", continues=A, session_id="s")
    assert OLD not in _held() and _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY,)]


# --- the copy is exact or the card stays ----------------------------------------------------------------------------------
@pytest.mark.parametrize("sql", ["UPDATE tasks SET body = CAST(x'61ff62' || body AS TEXT) WHERE id = ?",
                                 "UPDATE task_comments SET body = CAST(x'61ff62' AS TEXT) WHERE task_id = ?",
                                 "UPDATE task_comments SET author = x'6161' WHERE task_id = ?"])
def test_a_card_with_text_that_is_not_utf_8_stays_whole(fake, sql):
    with _conn() as conn, kb.write_txn(conn):
        conn.execute(sql, (LONE,))
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:
        def cells():
            return raw.execute("SELECT CAST(t.body AS BLOB), CAST(c.body AS BLOB), CAST(c.author AS BLOB) FROM tasks t JOIN "
                               "task_comments c ON c.task_id = t.id WHERE t.id = ?", (LONE,)).fetchall()
        before = cells()
        got = _run(stubs={**STUBS, LONE: _short("a\ufffdb" + BODY)})
        assert cells() == before and got["cards"] == 2 and _held() == [OLD, UP]


def test_a_second_pass_does_not_sign_a_damaged_copy(fake):
    _run()
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path().with_name(kar.ARCHIVE_NAME))) as arch, arch:
        arch.execute("UPDATE task_comments SET body = 'other' WHERE task_id = ?", (OLD,))
    with _conn() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'b', 'late', ?)", (OLD, AGO + 9))
    marks = _all(f"SELECT * FROM {ta.TABLE} ORDER BY 1")
    assert _run()["damaged"] == 1 and _all(f"SELECT * FROM {ta.TABLE} ORDER BY 1") == marks
    assert _all("SELECT body FROM task_comments WHERE task_id = ?", OLD) == [("late",)]


@pytest.mark.parametrize("card", [LONE, OLD])
def test_a_reused_comment_id_never_replaces_the_archived_comment(fake, card):
    before = _text()
    first = _all("SELECT MIN(id) FROM task_comments WHERE task_id = ?", OLD)[0][0]
    _run()
    cli("text-archive", "restore", LONE)
    with _conn() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, 'b', 'x', ?)", (first, card, AGO))
    got = _run()
    assert got["id_taken"] == 1 and _all("SELECT body FROM task_comments WHERE id = ?", first) == [("x",)]
    with _conn() as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id = ?", (first,))
    cli("text-archive", "restore", "--all")
    assert _text() == before


def test_an_older_archive_file_does_not_end_the_restore_of_a_newer_body(fake):
    path, older = kb.kanban_db_path().with_name(kar.ARCHIVE_NAME), kb.kanban_db_path().with_name("older.db")
    _run()
    shutil.copy(path, older)
    with _conn() as conn:
        assert kb.edit_task(conn, OLD, body=BODY + "second")
    _run(stubs={OLD: _short(BODY + "second", head="Second.")})
    newer = path.read_bytes()
    shutil.copy(older, path)
    with _conn() as conn:
        assert "[archived body unreadable:" in kb.get_task(conn, OLD).body
    out = cli("text-archive", "restore", OLD)
    assert out["exit"] == 2 and "exact body" in out["stderr"] and OLD in _held()
    path.write_bytes(newer)
    assert cli("text-archive", "restore", OLD)["exit"] == 0
    assert _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY + "second",)]


def test_a_restore_onto_a_used_comment_id_changes_nothing(fake):
    first = _all("SELECT MIN(id) FROM task_comments WHERE task_id = ?", OLD)[0][0]
    _run()
    with _conn() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, 'b', 'x', 1)", (first, A))
    out = cli("text-archive", "restore", OLD)
    assert out["exit"] == 2 and "UNIQUE" in out["stderr"] and OLD in _held()
    assert _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(STUBS[OLD]["stub"],)]


# --- a board that is not on Linear: the retention job wrote the same rows, and no trigger -----------------------------------
@pytest.fixture
def plain(tmp_path, monkeypatch, all_assignees_spawnable):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _seed_closed()
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw, raw:
        raw.execute(f"CREATE TABLE {ta.TABLE} (task_id TEXT PRIMARY KEY, body_sha256 TEXT, comments TEXT NOT NULL, "
                    "comments_sha256 TEXT NOT NULL, archived_at INTEGER NOT NULL)")
        with contextlib.closing(sqlite3.connect(kb.kanban_db_path().with_name(kar.ARCHIVE_NAME))) as arch, arch:
            arch.execute("CREATE TABLE task_bodies (task_id TEXT PRIMARY KEY, body TEXT NOT NULL, sha256 TEXT NOT NULL, "
                         "stub TEXT NOT NULL, moved_at INTEGER NOT NULL)")
            for card in (OLD, LONE):
                stub = STUBS[card]
                arch.execute("INSERT INTO task_bodies VALUES (?, ?, ?, ?, 1)", (card, BODY, stub["sha256"], stub["stub"]))
                raw.execute("UPDATE tasks SET body = ? WHERE id = ?", (stub["stub"], card))
                raw.execute(f"INSERT INTO {ta.TABLE} VALUES (?, ?, '[]', '', 1)", (card, stub["sha256"]))


def test_a_plain_board_reads_restores_and_reopens_whole(plain):
    assert json.loads(cli("show", OLD, "--json")["stdout"])["task"]["body"] == BODY
    with _conn() as conn:
        assert BODY.split("\x00")[1][:20] in kb.build_worker_context(conn, OLD)
        _reopen(conn)
    assert _held() == [LONE] and _all("SELECT body FROM tasks WHERE id = ?", OLD) == [(BODY,)]
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw, raw:
        raw.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (FRESH,))
    assert json.loads(cli("text-archive", "restore", "--all")["stdout"])["restored"] == [LONE]
    assert {r[2] for r in _text()[0]} == {BODY}
    assert not _all("SELECT name FROM sqlite_master WHERE name LIKE 'kanban_text_archived%'")


def test_a_restore_keeps_a_body_written_since(plain):
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw, raw:
        raw.execute("UPDATE tasks SET body = body || ' and more' WHERE id = ?", (LONE,))
    with _conn() as conn:
        assert kb.get_task(conn, LONE).body.endswith(" and more")
    cli("text-archive", "restore", "--all")
    assert _all("SELECT body FROM tasks WHERE id = ?", LONE) == [(STUBS[LONE]["stub"] + " and more",)]


def test_a_board_with_archived_text_is_not_exported_or_imported(plain, tmp_path, monkeypatch):
    out = tmp_path / "out"
    with pytest.raises(ValueError, match=r"the text of 2 card\(s\).*--board default text-archive restore --all"):
        kt.export_board("default", str(out / "a"))
    assert not list(out.iterdir())
    with monkeypatch.context() as m:   # an export by a runtime that did not ask
        m.setattr(kt, "_refuse_archived_text", lambda *_a: None)
        old = kt.export_board("default", str(out / "old"))["archive"]
    with pytest.raises(ValueError, match="export again"):
        kt.import_board(old, "copy")
    assert not kb.board_exists("copy")
    cli("text-archive", "restore", "--all")
    kt.import_board(kt.export_board("default", str(out / "b"))["archive"], "copy")
    with contextlib.closing(kb.connect(board="copy")) as conn:
        assert kb.get_task(conn, OLD).body == BODY


def _move_body(card):
    """As the retention job does, on the plain board."""
    stub, db = STUBS[card], kb.kanban_db_path()
    with contextlib.closing(sqlite3.connect(db.with_name(kar.ARCHIVE_NAME))) as arch, arch:
        arch.execute("INSERT OR REPLACE INTO task_bodies VALUES (?, ?, ?, ?, 1)", (card, BODY, stub["sha256"], stub["stub"]))
    with contextlib.closing(sqlite3.connect(db)) as raw, raw:
        raw.execute("UPDATE tasks SET body = ? WHERE id = ?", (stub["stub"], card))
        raw.execute(f"INSERT INTO {ta.TABLE} VALUES (?, ?, '[]', '', 1)", (card, stub["sha256"]))


def _whole(*cards):
    with _conn() as conn:
        return all(kb.get_task(conn, card).body == BODY for card in cards)


def test_a_snapshot_without_the_board_leaves_the_archive_here(plain, tmp_path, capsys):
    db = kb.kanban_db_path()
    limit = db.with_name(kar.ARCHIVE_NAME).stat().st_size
    assert db.stat().st_size > limit
    snap = backup.create_quick_snapshot(hermes_home=tmp_path, max_file_size=limit)
    _move_body(FRESH)
    backup.restore_quick_snapshot(snap, hermes_home=tmp_path)
    assert "kanban-archive.db was NOT restored: its board" in capsys.readouterr().out and _whole(OLD, LONE, FRESH)


def test_a_snapshot_of_both_comes_back_as_a_pair_and_a_board_without_its_text_does_not(plain, tmp_path, capsys):
    snap = backup.create_quick_snapshot(hermes_home=tmp_path)
    files = list(json.loads((tmp_path / "state-snapshots" / snap / "manifest.json").read_text())["files"])
    assert files.index("kanban.db") < files.index(kar.ARCHIVE_NAME)
    _move_body(FRESH)
    assert backup.restore_quick_snapshot(snap, hermes_home=tmp_path)
    assert _held() == [OLD, LONE] and _whole(OLD, LONE, FRESH)
    cli("text-archive", "restore", "--all")
    with contextlib.closing(sqlite3.connect(tmp_path / "state-snapshots" / snap / kar.ARCHIVE_NAME)) as arch, arch:
        arch.execute("UPDATE task_bodies SET body = 'other' WHERE task_id = ?", (OLD,))
    capsys.readouterr()
    backup.restore_quick_snapshot(snap, hermes_home=tmp_path)
    said = capsys.readouterr().out
    assert "kanban.db was NOT restored" in said and "text of 1 of its card(s)" in said
    assert {r[2] for r in _text()[0]} == {BODY}


@pytest.mark.parametrize("board", [True, False])
def test_an_import_takes_the_archive_only_with_its_board(plain, tmp_path, monkeypatch, board, capsys):
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda _root: None)
    zip_path = tmp_path.parent / f"{tmp_path.name}.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("config.yaml", "{}\n")
        for name in (kar.ARCHIVE_NAME, "kanban.db") if board else (kar.ARCHIVE_NAME,):
            zf.write(tmp_path / name, name)
    _move_body(FRESH)
    assert backup.run_import(argparse.Namespace(zipfile=str(zip_path), force=True)) == (None if board else 1)
    assert ("its board was not restored with it" in capsys.readouterr().out) is not board
    assert _whole(OLD, LONE, FRESH) and _held() == ([OLD, LONE] if board else [OLD, LONE, FRESH])


# --- recovery -----------------------------------------------------------------------------------------------------------
def test_a_blank_home_rebuilds_the_same_board_and_the_archive_gives_the_rest(fake, tmp_path, monkeypatch):
    before = _digest()
    whole = _text()
    assert _run()["cards"] == 3
    assert _digest() == before
    rebuilt, (a, b), _ = _cold(tmp_path, monkeypatch, A, B)
    assert rebuilt["exit"] == 0 and "staged=2 comments=3" in rebuilt["stdout"], rebuilt
    assert (len(a["comments"]), len(b["comments"])) == (1, 2)
    # the archive file alone holds the exact text of what a rebuild never had
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path().with_name(kar.ARCHIVE_NAME))) as arch:
        assert dict(arch.execute("SELECT task_id, body FROM task_bodies")) == dict.fromkeys((OLD, UP, LONE), BODY)
        assert [r[0] for r in arch.execute("SELECT body FROM task_comments ORDER BY id")] == [
            r[3] for r in whole[1] if r[1] in (OLD, UP, LONE)]


def test_a_re_enrolment_keeps_the_archived_cards_out_and_whole(fake):
    before = _text()
    _run()
    assert cli("linear-unenrol")["exit"] == 0
    assert _held() == [OLD, UP, LONE]
    again = cli("linear-sync")
    assert again["exit"] == 0, again
    assert ta.STUB_MARK not in json.dumps(list(fake.issues.values()), default=str)
    cli("text-archive", "restore", "--all")
    assert _text() == before
