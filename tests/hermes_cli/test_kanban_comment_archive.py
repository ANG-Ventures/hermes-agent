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
    assert "14 days" in _run("run", "--closed-before", str(NOW - 86400))["stderr"]
    assert "not " in _run("run", "--closed-before", str(CUT), "--db", str(tmp_path / "kanban.db"))["stderr"]
    with _open(write=True) as conn:
        cp.detach(conn)
    assert "retention job" in _run()["stderr"]
    assert _comments() == before and not _archive().exists()


def test_a_failure_at_any_step_loses_nothing(fake, monkeypatch):
    before = _comments()
    with monkeypatch.context() as m:
        m.setattr(ca, "_digest", lambda rows: 1 / 0)   # after the archive has them and the board let go, before commit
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
    assert _run("restore", OLD)["restored"] == [OLD, UP] and _comments()[OLD] == before[OLD]


# --- readers -----------------------------------------------------------------------------------------------------------
def test_every_reader_still_has_them_and_says_when_it_has_not(fake):
    _run()
    assert "comment 1 ✓" in cli("show", OLD)["stdout"]
    with _open() as conn:
        assert [c.body for c in kar.comments_with_archive(conn, OLD)] == [f"comment {n} ✓\n\x00 of {OLD}" for n in (0, 1)]
    _archive().unlink()
    assert "2 moved comment(s) are not in" in cli("show", OLD, "--json")["stdout"]
    with _open() as conn, pytest.raises(kar.ArchiveUnreadable):
        kar.comments_with_archive(conn, OLD)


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


def test_a_snapshot_never_replaces_the_archive_the_board_here_needs(fake, monkeypatch):
    home = kb.kanban_home()
    side = home / "kanban" / "boards" / "side"
    side.mkdir(parents=True)
    _run()
    for name in ("kanban.db", kar.ARCHIVE_NAME):       # another board, with its archive as it was before LONE moved
        shutil.copyfile(home / name, side / name)
    with contextlib.closing(sqlite3.connect(side / kar.ARCHIVE_NAME)) as conn, conn:
        kept = conn.execute("SELECT * FROM task_comments WHERE task_id = ?", (LONE,)).fetchall()
        conn.execute("DELETE FROM task_comments WHERE task_id = ?", (LONE,))
    snap, root = _snapshot(home, max_file_size=(side / kar.ARCHIVE_NAME).stat().st_size)   # the board is over the cap
    rel = "kanban/boards/side"
    assert (root / rel / kar.ARCHIVE_NAME).is_file() and not (root / rel / "kanban.db").exists()
    with contextlib.closing(sqlite3.connect(side / kar.ARCHIVE_NAME)) as conn, conn:
        conn.executemany(f"INSERT INTO task_comments VALUES ({', '.join('?' * len(kept[0]))})", kept)
    assert ca.unheld(side / "kanban.db", side / kar.ARCHIVE_NAME) == []
    backup.restore_quick_snapshot(snap, hermes_home=home)
    assert ca.unheld(side / "kanban.db", side / kar.ARCHIVE_NAME) == []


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
    backup.restore_quick_snapshot(snap, hermes_home=fresh)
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


def test_an_export_is_whole_and_an_import_refuses_one_that_is_not(fake, tmp_path):
    before = _comments()
    _run()
    with _open(write=True) as conn:   # an unenrolled board keeps what was moved while it was enrolled
        cp.detach(conn)
    out = kt.export_board("default", str(tmp_path / "x"))
    assert out["counts"]["task_comments"] == sum(map(len, before.values()))
    got = kt.import_board(out["archive"], "copy")
    assert {c: [r[:5] for r in rows] for c, rows in _comments(got["db_path"]).items()} == {
        c: [r[:5] for r in rows] for c, rows in before.items()}
    with pytest.MonkeyPatch.context() as m:
        m.setattr(kt, "make_whole", lambda *_: None)   # an export by an older runtime
        bad = kt.export_board("default", str(tmp_path / "y"))["archive"]
    with pytest.raises(ValueError, match="lacks the moved comments of 3 card"):
        kt.import_board(bad, "bad")
    assert not kb.board_exists("bad")
    _spoil()
    with pytest.raises(ValueError, match=OLD):
        kt.export_board("default", str(tmp_path / "z"))
