"""t_9e527912: ``hermes kanban comment-archive`` moves the comments of old closed cards that Linear does not hold off a board
under the recovery checkpoint, and a write that needs them again brings them back first. Synthetic, offline, the fake
provider only."""
from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import zipfile

import pytest

from hermes_cli import backup, kanban_archive_read as kar, kanban_comment_archive as ca, kanban_db as kb
from hermes_cli import kanban_linear_checkpoint as cp, kanban_transfer as kt
from hermes_cli.kanban_status_move import _set_status_direct
from tests.hermes_cli.test_kanban_linear_split_index import _board, _cold
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.platforms("posix")   # the board sync lock is fcntl
A, B = "t_00000000", "t_00000001"                      # open, in Linear
OLD, UP, LONE, FRESH = "t_0000a001", "t_0000a002", "t_0000a003", "t_0000a004"
NOW = int(time.time())
AGO, CUT = NOW - 40 * 86400, NOW - 15 * 86400
AS_OF = "        checkpoint_as_of: true\n        withheld_texts: true\n"


def _seed_closed():
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for card, at in ((OLD, AGO), (UP, AGO), (LONE, AGO), (FRESH, NOW - 3 * 86400)):
            conn.execute("INSERT INTO tasks (id, title, status, created_at, completed_at) VALUES (?, ?, 'done', ?, ?)",
                         (card, f"closed {card}", at, at))
            for n in range(2):
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at, session_ref) "
                             "VALUES (?, 'lane-a', ?, ?, ?)", (card, f"comment {n} ✓\n\x00 of {card}", at + n, None if n else "s"))
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'blocks')", (UP, OLD))


def _make(tmp_path, monkeypatch, extra=AS_OF):
    fake = _board(tmp_path, monkeypatch, [1, 2], extra=extra)
    _seed_closed()
    first = cli("linear-sync")
    assert first["exit"] == 0 and "checkpoint: confirmed" in first["stdout"], first
    return fake


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    return _make(tmp_path, monkeypatch)


@contextlib.contextmanager
def _open(write=False):
    with contextlib.closing(kb.connect()) as conn:
        with kb.write_txn(conn) if write else contextlib.nullcontext():
            yield conn


def _comments(path=None):
    """Every comment row of a board file, by card, exactly."""
    with contextlib.closing(sqlite3.connect(path or kb.kanban_db_path())) as conn:
        conn.text_factory = bytes
        out = {}
        for row in conn.execute("SELECT * FROM task_comments ORDER BY id"):
            out.setdefault(row[1].decode(), []).append(row)
    return out


def _run(*argv):
    got = cli("comment-archive", *(argv or ("run", "--closed-before", str(CUT))))
    return json.loads(got["stdout"]) if got["exit"] == 0 else got


def _archive():
    return kb.kanban_db_path().with_name(kar.ARCHIVE_NAME)


def _spoil(card=OLD):
    with contextlib.closing(sqlite3.connect(_archive())) as conn, conn:
        assert conn.execute("UPDATE task_comments SET body = 'other' WHERE task_id = ?", (card,)).rowcount


def _undated(rebuilt):
    return re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z", "<at>", json.dumps(rebuilt))


def _moved():
    with _open() as conn:
        return sorted(ca.moved(conn))


# --- the move and the checkpoint ---------------------------------------------------------------------------------------
def test_only_old_closed_cards_linear_does_not_hold_are_moved(fake):
    before = _comments()
    assert _run("run", "--dry-run", "--closed-before", str(CUT))["comments"] == 6 and _comments() == before
    got = _run()
    assert (got["cards"], got["comments"], got["skipped"]) == (3, 6, {}) and _moved() == [OLD, UP, LONE]
    assert _comments() == {card: before[card] for card in (A, B, FRESH)}
    with _open() as conn:   # the text is out of the file, not in the capture tables
        assert conn.execute("SELECT COUNT(*) FROM kanban_capture_retained").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kanban_capture_dirty WHERE kind = 'comment' AND key NOT IN "
                            "(SELECT CAST(id AS TEXT) FROM task_comments)").fetchone()[0] == 0
    assert _run()["eligible"] == 0
    assert _run("restore", "--all")["restored"] == [OLD, UP, LONE] and _comments() == before


@pytest.mark.parametrize("extra, state", [(AS_OF, "clean"), ("", "pending")])
def test_the_checkpoint_is_right_after_a_move_and_a_cold_rebuild_is_the_same(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                            extra, state):
    _make(tmp_path, monkeypatch, extra)
    (tmp_path / "x").mkdir(), (tmp_path / "y").mkdir()
    before = _cold(tmp_path / "x", monkeypatch, A, B)
    assert before[0]["exit"] == 0, before
    assert _run()["cards"] == 3
    assert cp.read(cp._path(kb.kanban_db_path().resolve()))["state"] == state
    if state == "pending":
        assert _cold(tmp_path / "y", monkeypatch)[0]["exit"] != 0   # nothing vouches for it until the next sync
        shutil.rmtree(tmp_path / "y" / "blank")
    else:
        after = _cold(tmp_path / "y", monkeypatch, A, B)
        assert (after[0]["stdout"], after[1:]) == (before[0]["stdout"], before[1:])
        shutil.rmtree(tmp_path / "y" / "blank")
    again = cli("linear-sync")
    assert again["exit"] == 0 and "checkpoint: confirmed" in again["stdout"], again
    after = _cold(tmp_path / "y", monkeypatch, A, B)
    line = [x for x in before[0]["stdout"].splitlines() if "completeness=" in x]
    assert line and line == [x for x in after[0]["stdout"].splitlines() if "completeness=" in x]
    assert after[0]["exit"] == 0 and _undated(after) == _undated(before)


def test_nothing_of_a_card_linear_holds_or_an_open_child_needs(fake):
    with _open(write=True) as conn:
        first = conn.execute("SELECT MIN(id) FROM task_comments WHERE task_id = ?", (LONE,)).fetchone()[0]
        conn.execute("INSERT INTO kanban_linear_out_sent (kind, key, remote_id) VALUES ('comment', ?, 'x')", (str(first),))
        conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_0000b001', 'x', 'todo', 1)")
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, 't_0000b001', 'derived-from')", (UP,))
    assert _run()["cards"] == 1 and _moved() == [OLD]


def test_refusals_change_nothing(fake, tmp_path, monkeypatch):
    before = _comments()
    assert "7 days" in _run("run", "--closed-before", str(NOW - 6 * 86400))["stderr"]
    assert "not " in _run("run", "--closed-before", str(CUT), "--db", str(tmp_path / "kanban.db"))["stderr"]
    with _open(write=True) as conn:
        cp.detach(conn)
    assert "retention job" in _run()["stderr"]
    assert _comments() == before and not _archive().exists()


def test_a_card_closed_eight_days_ago_moves(fake):
    """t_7c740ff6: the retention job's age for every board."""
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET completed_at = ? WHERE id = ?", (NOW - 8 * 86400, FRESH))
    assert _run("run", "--closed-before", str(NOW - 7 * 86400))["cards"] == 4 and FRESH in _moved()


def test_a_run_drops_the_spent_tables_of_earlier_enrolments_and_linear_reads_the_same(tmp_path, monkeypatch,
                                                                                       all_assignees_spawnable):
    """t_7c740ff6: their proofs and exclusions stayed on the board for good. The next enrolment needs only the newest."""
    _make(tmp_path, monkeypatch, AS_OF + "        reenrol_continues: true\n")

    def spent():
        with _open() as conn:
            return sorted(n for n, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                          if cp._SPENT.fullmatch(n))

    def again():
        assert cli("linear-unenrol")["exit"] == 0
        kept = spent()
        with _open(write=True) as conn:
            assert cp.drop_spent(conn) == [] and spent() == kept   # off Linear: the next enrolment reads them
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        return kept

    assert len(again()) == 3
    (tmp_path / "x").mkdir(), (tmp_path / "y").mkdir()
    before = _cold(tmp_path / "x", monkeypatch, A, B)
    assert before[0]["exit"] == 0, before
    assert len(_run()["dropped"]) == 3 and spent() == [] and _run()["dropped"] == []
    after = _cold(tmp_path / "y", monkeypatch, A, B)
    assert (after[0]["stdout"], after[1:]) == (before[0]["stdout"], before[1:])
    assert len(again()) == 3   # a later roll back and enrolment work on what this one leaves


def test_a_failure_at_any_step_loses_nothing(fake, monkeypatch):
    before = _comments()
    with monkeypatch.context() as m:
        m.setattr(ca, "digest", lambda rows: 1 / 0)   # after the archive has them and the board let go, before commit
        with pytest.raises(ZeroDivisionError), _open() as conn:
            ca.move(conn, CUT)
    assert _comments() == before and _moved() == []
    with monkeypatch.context() as m:
        m.setattr(ca, "_store", lambda *_: None)       # the archive did not take them
        _archive().unlink()
        assert "did not read back" in _run()["stderr"]
    assert _comments() == before and _run()["cards"] == 3


def test_a_card_whose_copy_would_not_be_exact_stays(fake):
    with _open(write=True) as conn:
        conn.execute("UPDATE task_comments SET body = CAST(X'61FF62' AS TEXT) WHERE task_id = ?", (LONE,))
    got = _run()
    assert got["cards"] == 2 and "exact" in got["skipped"][LONE] and LONE in _comments()


def test_a_later_comment_is_added_only_to_an_archive_that_is_as_it_was(fake):
    def late(card):
        with _open(write=True) as conn:
            conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'b', 'late', 5)", (card,))
    before = _comments()
    _run()
    late(LONE), late(OLD), _spoil(OLD)
    got = _run()
    assert list(got["skipped"]) == [OLD] and got["comments"] == 1 and OLD in _comments()
    assert "no longer holds" in _run("restore", OLD)["stderr"]
    assert _run("restore", LONE)["restored"] == [LONE] and _comments()[LONE][:2] == before[LONE]


def test_a_reused_comment_id_never_costs_either_card_its_text(fake):
    before = _comments()
    first = before[OLD][0][0]
    _run()
    with _open(write=True) as conn:
        conn.execute("INSERT INTO tasks (id, title, status, created_at, completed_at) VALUES ('t_0000c001', 'x', 'done', 1, 1)")
        conn.execute("INSERT INTO kanban_linear_out_excluded (card) VALUES ('t_0000c001')")
        conn.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, 't_0000c001', 'z', 'z', 1)",
                     (first,))
    assert "t_0000c001" in _run()["skipped"]
    assert "id of another card" in _run("restore", OLD)["stderr"] and OLD in _moved()
    with _open(write=True) as conn:
        conn.execute("DELETE FROM task_comments WHERE id = ?", (first,))
    assert _run("restore", OLD)["restored"] == [OLD] and _comments()[OLD] == before[OLD]


def test_text_in_the_archive_is_never_replaced(fake):
    """A comment id can be used again after an older board was restored beside its archive."""
    before = _comments()
    _run(), _run("restore", "--all"), _spoil(LONE)         # the archive keeps its rows; one is another text now
    assert list(_run()["skipped"]) == [LONE] and _comments()[LONE] == before[LONE]
    with contextlib.closing(sqlite3.connect(_archive())) as conn:
        assert set(conn.execute("SELECT body FROM task_comments WHERE task_id = ?", (LONE,))) == {("other",)}


def test_a_text_that_reached_the_archive_after_the_check_refuses_the_batch(fake, monkeypatch):
    """Another board file sharing the archive is not behind this board's write lock: the archive's own lock decides."""
    before, store = _comments(), ca._store

    def raced(arch, columns, rows, now):
        with contextlib.closing(sqlite3.connect(_archive())) as other, other:   # commits between the check and the write
            other.execute("CREATE TABLE IF NOT EXISTS task_comments (id INTEGER PRIMARY KEY, task_id, author, body, "
                          "created_at, moved_at INTEGER NOT NULL)")
            other.execute("INSERT INTO task_comments (id, task_id, author, body, created_at, moved_at) VALUES "
                          "(?, 't_other', 'z', 'only copy', 1, 1)", (rows[0]["id"],))
        return store(arch, columns, rows, now)

    monkeypatch.setattr(ca, "_store", raced)
    with _open() as conn, pytest.raises(ca.CommentsNotMoved, match="another text"):
        ca.move(conn, CUT)
    assert _comments() == before and not _moved()
    with contextlib.closing(sqlite3.connect(_archive())) as conn:
        assert conn.execute("SELECT body FROM task_comments").fetchall() == [("only copy",)]


def test_the_archive_commit_is_on_disk_before_the_board_lets_go(tmp_path):
    with ca._archive(tmp_path / kar.ARCHIVE_NAME, write=True) as arch:   # its journal mode is DELETE
        assert arch.execute("PRAGMA synchronous").fetchone()[0] == 3     # EXTRA: the unlink of the journal too


def test_what_was_checked_is_what_is_written_back(fake, monkeypatch):
    before, lost = _comments(), ca._lost
    _run()

    def then_gone(*args):
        got = lost(*args)
        with contextlib.closing(sqlite3.connect(_archive())) as conn, conn:
            conn.execute("DELETE FROM task_comments WHERE task_id = ?", (LONE,))
        return got

    monkeypatch.setattr(ca, "_lost", then_gone)
    assert _run("restore", LONE)["restored"] == [LONE] and _comments()[LONE] == before[LONE]


def test_one_card_is_restored_without_the_cards_it_needs(fake):
    before = _comments()
    _run()
    _spoil(UP)
    assert _run("restore", OLD)["restored"] == [OLD] and _comments()[OLD] == before[OLD] and _moved() == [UP, LONE]


def test_a_dry_run_or_another_board_writes_nothing(fake, tmp_path, monkeypatch):
    db = kb.kanban_db_path()
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET title = 'x' WHERE id = ?", (A,))      # something for a sync to send
    with _open() as conn:
        state = list(conn.iterdump())
    assert _run("run", "--dry-run", "--closed-before", str(CUT))["comments"] == 6
    with _open() as conn:
        assert list(conn.iterdump()) == state
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))      # the environment names another home than the caller means
    assert kb.kanban_db_path().parent == other
    for argv in (("run", "--closed-before", str(CUT)), ("run", "--dry-run", "--closed-before", str(CUT)), ("restore", "--all")):
        assert "the board here is" in _run(*argv, "--db", str(db))["stderr"]
    assert _run("run", "--dry-run", "--closed-before", str(CUT))["exit"] == 2
    assert not list(other.rglob("*.db*"))                                    # neither created nor migrated


# --- a board and an archive others use meanwhile (t_43dee910) ------------------------------------------------------------
WRITER = """
import sys, threading, time
from hermes_cli import kanban_db as kb
stop, worst, n, conn = threading.Event(), 0.0, 0, kb.connect()
threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
while not stop.wait(0.05):
    asked = time.monotonic()
    with kb.write_txn(conn):
        worst = max(worst, time.monotonic() - asked)
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_00000000', 'x', 1)")
    n += 1
    if n == 1:
        print("up", flush=True)
print(n, worst)
"""


@contextlib.contextmanager
def _reader(seconds=None):
    """A job that scans the archive: one read transaction, for ``seconds`` or until the block ends."""
    done = threading.Event()
    with contextlib.closing(sqlite3.connect(_archive(), isolation_level=None, check_same_thread=False)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS older (x)")
        conn.execute("BEGIN")
        conn.execute("SELECT * FROM older").fetchall()
        thread = threading.Thread(target=lambda: (done.wait(seconds), conn.execute("COMMIT")))
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()


def test_a_run_ends_while_others_write_the_board_and_read_the_archive(fake):
    """The archive's COMMIT waits for its readers. One of 5 s failed the run, with the board's write lock held for it."""
    with _open(write=True) as conn:
        for card in (f"t_0001{n:04x}" for n in range(60)):
            conn.execute("INSERT INTO tasks (id, title, status, created_at, completed_at) VALUES (?, 'x', 'done', ?, ?)",
                         (card, AGO, AGO))
            conn.execute("INSERT INTO kanban_linear_out_excluded (card) VALUES (?)", (card,))
            conn.executemany("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'a', ?, 1)",
                             [(card, f"{n} of {card}") for n in range(5)])
    before = _comments()
    old = sorted(before.keys() - {A, B, FRESH})
    with _open() as conn:
        was = {card: kar.digest(kar.exact_rows(conn, "SELECT * FROM task_comments WHERE task_id = ?", (card,))) for card in old}
    with subprocess.Popen([sys.executable, "-c", WRITER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
        assert writer.stdout.readline() == "up\n"
        with _reader(ca.ARCHIVE_WAIT_S + 1.5):
            got = _run()
        written, longest = writer.communicate()[0].split()
    assert (got.get("cards"), got.get("comments"), got.get("skipped")) == (63, 306, {}), got
    assert int(written) > 20 and float(longest) < 2, (written, longest)
    assert _comments() == {card: before[card] for card in (A, B, FRESH)}
    with _open() as conn:
        assert {card: mark for card, (_, mark) in ca.moved(conn).items()} == was
    assert ca.unheld(kb.kanban_db_path(), _archive()) == []
    assert _run("restore", "--all")["restored"] == old and _comments() == before


def test_an_archive_that_stays_in_use_is_a_named_refusal_and_the_next_run_moves_them(fake, monkeypatch):
    before = _comments()
    monkeypatch.setattr(ca, "GIVE_UP_S", 0)
    with _reader():
        got = _run()
        assert got["exit"] == 2 and f"{ca.BUSY}: " in got["stderr"] and "run it again" in got["stderr"], got
        with _open(write=True) as conn:     # and nothing is locked any more
            conn.execute("UPDATE tasks SET title = 'x' WHERE id = ?", (A,))
    assert _comments() == before and not _moved()
    assert _run()["cards"] == 3


@contextlib.contextmanager
def _board_held(monkeypatch):
    """Another writer has the board's write lock past the busy timeout. Yields the error of each attempt that met it, and
    the call that ends it."""
    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "50")
    met, patiently = [], ca._patiently

    def watched(attempt, so_far):
        def one():
            try:
                return attempt()
            except sqlite3.OperationalError as exc:
                met.append(str(exc))
                if len(met) == 2:
                    release()
                raise
        return patiently(one, so_far)

    with contextlib.closing(sqlite3.connect(kb.kanban_db_path(), isolation_level=None)) as other:
        release = lambda: other.in_transaction and other.execute("ROLLBACK")
        monkeypatch.setattr(ca, "_patiently", watched)
        with _open() as conn:
            other.execute("BEGIN IMMEDIATE")
            yield conn, met


def test_the_drop_before_the_batches_waits_for_a_board_writer_too(fake, monkeypatch):
    """t_e41da817: it was outside the retry, so a writer that outlasted the busy timeout ended the run before any move."""
    with _board_held(monkeypatch) as (conn, met):
        got = ca.move(conn, CUT)
    assert met == ["database is locked"] * 2 and (got["cards"], got["comments"]) == (3, 6) and _moved() == [OLD, UP, LONE]


def test_a_board_that_stays_locked_at_the_drop_is_a_named_refusal(fake, monkeypatch):
    before = _comments()
    monkeypatch.setattr(ca, "GIVE_UP_S", 0)
    with _board_held(monkeypatch) as (conn, met):
        with pytest.raises(ca.CommentsNotMoved, match=f"{ca.BUSY}: .*0 comment.* of 0 card.* run it again"):
            ca.move(conn, CUT)
    assert len(met) == 1 and _comments() == before and not _archive().exists()
    assert _run()["cards"] == 3


def test_what_changes_between_the_copy_and_the_delete_stays(fake, monkeypatch):
    before, store = _comments(), ca._store
    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "500")   # a copy made under the board's lock would wait for itself

    def then_changed(*args):
        store(*args)
        with _open(write=True) as conn:
            conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'b', 'late', 5)", (LONE,))
            conn.execute("UPDATE tasks SET status = 'todo', completed_at = NULL WHERE id = ?", (OLD,))

    with monkeypatch.context() as m:
        m.setattr(ca, "_store", then_changed)
        got = _run()
    assert got["cards"] == 0 and list(got["skipped"]) == [LONE] and not _moved()
    now = _comments()
    assert (now[OLD], now[UP], now[LONE][:2]) == (before[OLD], before[UP], before[LONE])
    assert _run()["cards"] == 1 and _moved() == [LONE]


# --- readers -----------------------------------------------------------------------------------------------------------
def test_every_reader_still_has_them_and_says_when_it_has_not(fake):
    _run()
    assert "comment 1 ✓" in cli("show", OLD)["stdout"]
    with _open() as conn:
        assert [c.body for c in kar.comments_with_archive(conn, OLD)] == [f"comment {n} ✓\n\x00 of {OLD}" for n in (0, 1)]
    for lose in (_spoil, _archive().unlink):
        lose()
        shown = cli("show", OLD, "--json")["stdout"]
        assert "2 moved comment(s) of" in shown and "other" not in json.loads(shown).get("comments", shown) and '"other"' not in shown
        with _open() as conn, pytest.raises(kar.ArchiveUnreadable):
            kar.comments_with_archive(conn, OLD)


def test_the_dashboard_drawer_shows_them_and_opens_without_them(fake):
    from plugins.kanban.dashboard import plugin_api

    _run()
    bodies = lambda: [c["body"] for c in plugin_api.get_task(OLD, "default", None, None)["comments"]]
    assert bodies() == [f"comment {n} ✓\n\x00 of {OLD}" for n in (0, 1)]
    _spoil()
    shown, = bodies()
    assert "2 moved comment(s) of" in shown


# --- a card that is needed again ------------------------------------------------------------------------------------------
def _reopen(conn):
    ok, why = kb.reopen_task(conn, OLD, reason="again", actor="t")
    if not ok:
        raise ValueError(why)


BACK = {
    "reopen": _reopen,
    "dashboard": lambda conn: _set_status_direct(conn, OLD, "todo"),
    "link": lambda conn: kb.link_tasks(conn, OLD, A),
    "create": lambda conn: kb.create_task(conn, title="next", parents=[OLD]),
}


@pytest.mark.parametrize("how", BACK)
def test_a_card_that_enters_the_scope_gets_its_comments_back_first(fake, tmp_path, monkeypatch, how):
    before = _comments()
    _run()
    with _open() as conn:
        BACK[how](conn)
    assert _moved() == [LONE]                          # its required parent came back with it
    assert _comments()[OLD][:2] == before[OLD] and _comments()[UP] == before[UP]
    done = cli("linear-sync")
    assert done["exit"] == 0 and "checkpoint: confirmed" in done["stdout"], done
    shown = _cold(tmp_path, monkeypatch, OLD)
    assert "comment 0 ✓" in json.dumps(shown[1], ensure_ascii=False)


@pytest.mark.parametrize("how", BACK)
def test_it_is_refused_by_name_when_the_archive_lost_them(fake, how):
    _run()
    _spoil()
    with _open() as conn:
        was = conn.execute("SELECT status FROM tasks WHERE id = ?", (OLD,)).fetchone()[0]
        with pytest.raises(ValueError, match=f"{OLD} were moved to .*no longer holds"):
            BACK[how](conn)
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (OLD,)).fetchone()[0] == was == "done"
        assert conn.execute("SELECT COUNT(*) FROM task_links WHERE parent_id = ?", (OLD,)).fetchone()[0] == 0
    assert OLD in _moved()


@pytest.mark.parametrize("lost", [False, True])
def test_a_write_that_skipped_the_runtime_is_made_good_by_the_next_sync_or_stops_it(fake, lost):
    _run()
    if lost:
        _spoil()
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET status = 'todo', completed_at = NULL WHERE id = ?", (OLD,))
    got = cli("linear-sync")
    if lost:
        assert got["exit"] != 0 and OLD in got["stderr"] + got["stdout"], got
    else:
        assert got["exit"] == 0 and _moved() == [LONE] and "checkpoint: confirmed" in got["stdout"], got


# --- backup, restore, export, import ---------------------------------------------------------------------------------------
def _snapshot(home, **kwargs):
    snap = backup.create_quick_snapshot(hermes_home=home, **kwargs)
    return snap, backup._quick_snapshot_root(home) / snap


def test_a_snapshot_holds_the_whole_board_and_restores_anywhere(fake, tmp_path, monkeypatch):
    home, before = kb.kanban_home(), _comments()
    _run()
    snap, root = _snapshot(home)
    assert _comments(root / "kanban.db") == before and not list(root.glob("kanban.db-*"))
    with _open() as conn, contextlib.closing(sqlite3.connect(root / "kanban.db")) as copy:
        rev = "SELECT revision FROM kanban_capture_meta"
        assert copy.execute(rev).fetchone()[0] == conn.execute(rev).fetchone()[0]      # as old as it is
        assert copy.execute("SELECT COUNT(*) FROM kanban_capture_dirty WHERE kind = 'comment' AND generation <= "
                            f"({rev}) AND key = ?", (str(before[OLD][0][0]),)).fetchone()[0] == 1   # and still to be sent
    fresh = tmp_path / "fresh"
    shutil.copytree(root, backup._quick_snapshot_root(fresh) / snap)
    assert backup.restore_quick_snapshot(snap, hermes_home=fresh) and _comments(fresh / "kanban.db") == before
    backup.run_backup(argparse.Namespace(output=str(tmp_path / "full.zip"), quick=False))
    with zipfile.ZipFile(tmp_path / "full.zip") as zf:
        zf.extract("kanban.db", tmp_path / "full")
    assert _comments(tmp_path / "full" / "kanban.db") == before
    _archive().unlink()
    assert backup.restore_quick_snapshot(snap, hermes_home=home) and _comments() == before


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("state", ["checkpoint", "marker", "neither"])
def test_an_archive_that_serves_a_board_is_not_replaced(fake, tmp_path, capsys, linked, state):
    home, board = kb.kanban_home(), kb.kanban_db_path()
    if state == "marker":
        _run()
        with _open(write=True) as conn:
            cp.detach(conn)
    elif state == "neither":
        with _open(write=True) as conn:
            cp.detach(conn)
    with contextlib.closing(sqlite3.connect(tmp_path / "older.db")) as conn, conn:
        conn.execute("CREATE TABLE older (x)")
    with contextlib.closing(sqlite3.connect(_archive())) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS here (x)")
    side = home / "kanban" / "boards" / "side"
    side.mkdir(parents=True)
    real = home / "storage" / "board.db" if linked else side / "kanban.db"
    real.parent.mkdir(exist_ok=True)
    with contextlib.closing(sqlite3.connect(board)) as conn, contextlib.closing(sqlite3.connect(real)) as out:
        conn.backup(out)
    if linked:
        (side / "kanban.db").symlink_to(real)
    there = real.with_name(kar.ARCHIVE_NAME)
    shutil.copyfile(_archive(), there)
    was = there.read_bytes()
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.write(tmp_path / "older.db", "a.db")
    with zipfile.ZipFile(tmp_path / "a.zip") as zf:
        if state == "neither":
            backup._import_db_member(zf, "a.db", there, 0o600)
            assert there.read_bytes() != was
            return
        with pytest.raises(OSError, match="move .* away by hand"):
            backup._import_db_member(zf, "a.db", there, 0o600)
    assert not backup._safe_restore_db(tmp_path / "older.db", there) and there.read_bytes() == was
    assert str(real) in capsys.readouterr().out


@pytest.mark.parametrize("state", ["locked", "damaged"])
def test_a_board_that_cannot_be_read_still_keeps_its_archive(tmp_path, state):
    """Only a file that is no database is passed over: a locked or damaged one may be the board the archive serves."""
    archive, board = tmp_path / kar.ARCHIVE_NAME, tmp_path / "kanban.db"
    (tmp_path / "notes.txt").write_text("not a database " * 20)
    with contextlib.closing(sqlite3.connect(archive)) as conn, conn:
        conn.execute("CREATE TABLE here (x)")
    assert ca._served_board(archive) is None
    with contextlib.closing(sqlite3.connect(board)) as conn, conn:
        conn.execute("CREATE TABLE t (a)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 500,)] * 200)
    assert ca._served_board(archive) is None   # a plain database: no checkpoint, nothing moved
    if state == "damaged":
        raw = bytearray(board.read_bytes())
        raw[100:4096] = b"\xff" * 3996
        board.write_bytes(raw)
        assert ca._served_board(archive) == board
    else:
        with contextlib.closing(sqlite3.connect(board, isolation_level=None)) as holder:
            holder.execute("PRAGMA locking_mode=EXCLUSIVE")
            holder.execute("BEGIN EXCLUSIVE")
            assert ca._served_board(archive) == board
    assert "move" in ca.restore_refusal(tmp_path / "older.db", archive) or state == "locked"


def test_a_copy_made_elsewhere_is_made_whole_by_the_verb(fake, tmp_path):
    """The hourly NAS copy of the board (hermes-home ``kanban-boards-backup.sh``)."""
    before = _comments()
    _run()
    copy = tmp_path / "default.kanban.db"
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as conn, contextlib.closing(sqlite3.connect(copy)) as out:
        conn.backup(out)
    archive = str(_archive())
    assert "in use" in _run("whole", str(kb.kanban_db_path()), "--archive", archive)["stderr"] and _moved() == [OLD, UP, LONE]
    assert "missing" in _run("whole", str(copy), "--archive", str(tmp_path / "none.db"))["stderr"]
    assert _run("whole", str(copy), "--archive", archive)["cards"] == 3 and _comments(copy) == before
    assert _run("whole", str(copy), "--archive", archive)["cards"] == 0 and _moved() == [OLD, UP, LONE]


def test_a_board_without_its_comments_is_not_restored(fake, tmp_path, capsys):
    """Taken while the archive could not be read: kept, said, and restored only beside an archive that has them."""
    home, before = kb.kanban_home(), _comments()
    _run()
    held = tmp_path / "held.db"
    shutil.move(_archive(), held)
    snap, root = _snapshot(home)
    assert "WITHOUT its moved comments" in capsys.readouterr().out and OLD not in _comments(root / "kanban.db")
    fresh = tmp_path / "fresh"
    shutil.copytree(root, backup._quick_snapshot_root(fresh) / snap)
    assert not backup.restore_quick_snapshot(snap, hermes_home=fresh)   # other files went back; the board did not
    assert "put the right kanban-archive.db there first" in capsys.readouterr().out
    assert not (fresh / "kanban.db").exists() or not _comments(fresh / "kanban.db")
    shutil.copyfile(held, fresh / kar.ARCHIVE_NAME)
    assert backup.restore_quick_snapshot(snap, hermes_home=fresh)
    assert ca.unheld(fresh / "kanban.db", fresh / kar.ARCHIVE_NAME) == [] and len(before[OLD]) == 2


@pytest.mark.parametrize("target", ["fresh", "older archive"])
def test_an_import_takes_a_whole_board_and_refuses_one_that_is_not(fake, tmp_path, monkeypatch, target):
    before = _comments()
    _run()
    raw, whole = tmp_path / "raw.db", tmp_path / "whole.db"
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as conn, contextlib.closing(sqlite3.connect(raw)) as out:
        conn.backup(out)
    assert backup._snapshot_db(kb.kanban_db_path(), whole)
    there = tmp_path / "there"
    there.mkdir()
    if target != "fresh":
        shutil.copyfile(whole, there / "kanban.db")
        shutil.copyfile(_archive(), there / kar.ARCHIVE_NAME)
        with contextlib.closing(sqlite3.connect(there / kar.ARCHIVE_NAME)) as conn, conn:
            conn.execute("DELETE FROM task_comments WHERE task_id = ?", (OLD,))
    for source, good in ((raw, False), (whole, True)):
        archive = tmp_path / f"{source.stem}.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(source, "kanban.db")
        with zipfile.ZipFile(archive) as zf:
            put = lambda: backup._import_db_member(zf, "kanban.db", there / "kanban.db", 0o600)
            if good:
                put()
                assert _comments(there / "kanban.db") == before
            else:
                with pytest.raises(OSError, match=f"lacks the comments of .*{OLD}"):
                    put()
                assert (there / "kanban.db").exists() == (target != "fresh")
                assert not list(there.glob(".kanban*"))


def test_a_backup_that_lacks_them_never_rotates_a_whole_one_out(fake, tmp_path):
    home, before = kb.kanban_home(), _comments()
    _run()
    whole, root = _snapshot(home, label="pre-update", keep=1)
    _archive().unlink()
    part, lacks = _snapshot(home, label="pre-update", keep=1)
    assert _comments(root / "kanban.db") == before and OLD not in _comments(lacks / "kanban.db")   # both are kept
    assert json.loads((lacks / "manifest.json").read_text())["failed_dbs"] == ["kanban.db"]
    assert not backup.run_backup(argparse.Namespace(output=str(tmp_path / "full.zip"), quick=False))   # exit 1
    with zipfile.ZipFile(tmp_path / "full.zip") as zf:
        assert "kanban.db" in zf.namelist()


@pytest.mark.parametrize("extra", [AS_OF, ""])
def test_a_checkpointed_board_exports_whole_and_its_checkpoint_does_not_move(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                             extra):
    """t_c314edbd: the export's scrub wrote to the copy without the function its checkpoint triggers call."""
    _make(tmp_path, monkeypatch, extra)
    tables = {"tasks": "id, title, body", "task_comments": "id, task_id, author, body, created_at",
              "task_links": "parent_id, child_id, kind"}

    def content(path):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            return {t: sorted(conn.execute(f"SELECT {cols} FROM {t}")) for t, cols in tables.items()}

    board = kb.kanban_db_path()
    witness = cp._path(board.resolve())
    before, said = content(board), witness.read_bytes()
    assert all(before.values()) and cp.read(witness)["state"] == "clean"
    out = kt.export_board("default", str(tmp_path / "x"))
    assert content(board) == before and witness.read_bytes() == said
    with tarfile.open(out["archive"]) as tar:
        tar.extractall(tmp_path / "out", filter="data")
    assert content(tmp_path / "out" / "default" / "kanban.db") == before
    got = kt.import_board(out["archive"], "copy")
    assert content(got["db_path"]) == before and witness.read_bytes() == said
    with monkeypatch.context() as m:   # Python 3.11 cannot switch the archive's triggers off
        m.delattr(sqlite3, "SQLITE_DBCONFIG_ENABLE_TRIGGER", raising=False)
        assert content(kt.import_board(out["archive"], "older")["db_path"]) == before
    with contextlib.closing(kb.connect(board="copy")) as conn:   # an ordinary board: no witness judges its writes
        assert not cp._present(conn) and kb.add_comment(conn, OLD, "lane-a", "written on the copy")
    again = cli("linear-sync")
    assert again["exit"] == 0 and "checkpoint: confirmed" in again["stdout"], again
    assert cp.read(witness)["generation"] == json.loads(said)["generation"]


def test_an_export_is_whole_and_an_import_refuses_one_that_is_not(fake, tmp_path):
    before = _comments()
    _run()
    out = kt.export_board("default", str(tmp_path / "x"))
    assert out["counts"]["task_comments"] == sum(map(len, before.values()))
    got = kt.import_board(out["archive"], "copy")
    assert {c: [r[:5] for r in rows] for c, rows in _comments(got["db_path"]).items()} == {
        c: [r[:5] for r in rows] for c, rows in before.items()}
    with pytest.MonkeyPatch.context() as m:
        m.setattr(kt, "make_whole", lambda *_: None)   # an export by an older runtime
        bad = kt.export_board("default", str(tmp_path / "y"))["archive"]
    with tarfile.open(bad) as tar:
        tar.extractall(tmp_path / "pair", filter="data")
    shutil.copyfile(_archive(), tmp_path / "pair" / "default" / kar.ARCHIVE_NAME)   # packed by hand, with its archive
    with tarfile.open(tmp_path / "pair.tar.gz", "w:gz") as tar:
        tar.add(tmp_path / "pair" / "default", "default")
    for source in (bad, str(tmp_path / "pair.tar.gz")):
        with pytest.raises(ValueError, match="lacks the moved comments of 3 card"):
            kt.import_board(source, "bad")
        assert not kb.board_exists("bad")
    _spoil()
    with pytest.raises(ValueError, match=OLD):
        kt.export_board("default", str(tmp_path / "z"))
