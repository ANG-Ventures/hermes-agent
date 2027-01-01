"""t_938f87d7: ``hermes kanban comment-archive`` also moves the comments of old closed cards that Linear holds, on a
``checkpoint_as_of`` board, and nothing that reads Linear then counts one as missing. Synthetic, offline, the fake provider only."""
from __future__ import annotations

import contextlib
import json
import time

import pytest

from hermes_cli import kanban_comment_archive as ca, kanban_db as kb, kanban_db_capture as cap
from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_drift as drift, kanban_linear_out as lo
from tests.hermes_cli import test_kanban_linear_drift as dr
from tests.hermes_cli.test_kanban_comment_archive import AS_OF, _archive, _comments, _moved, _open, _run, _spoil, _undated
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_person_edits import KEY as PERSON_TEXTS, lift
from tests.hermes_cli.test_kanban_linear_reenrol import CONTINUES, _rows, _take_out, _unenrol
from tests.hermes_cli.test_kanban_linear_split_index import ATTR, _board, _cold
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.platforms("posix")   # the board sync lock is fcntl
OPEN, HELD, ALSO = "t_00000000", "t_00000001", "t_00000002"
AGO = int(time.time()) - 40 * 86400


def _close(*cards):
    with _open(write=True) as conn:
        conn.executemany("UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ?", [(AGO, c) for c in cards])


def _synced():
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    return step


def _make(tmp_path, monkeypatch, extra=AS_OF + CONTINUES, profile="split", without="\0"):
    fake = _board(tmp_path, monkeypatch, [1, 3, 2], extra=extra)
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text().replace("enrollment_profile: split", f"enrollment_profile: {profile}").replace(without, ""))
    _synced()
    _close(HELD, ALSO)
    _synced()
    return fake


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    return _make(tmp_path, monkeypatch)


def _queued():
    return _rows("SELECT d.key FROM kanban_capture_dirty d LEFT JOIN kanban_linear_out_confirmed c USING (kind, key) "
                 "WHERE d.kind = 'comment' AND (c.generation IS NULL OR c.generation < d.generation)")


def _shown(card):
    """How many moved comments ``show`` lists."""
    return len(json.loads(cli("show", card, "--json")["stdout"])["archived"]["comments"])


def _sent(fake, since):
    return "WriteBatch" in fake.http[since:]


# --- the move ------------------------------------------------------------------------------------------------------------
def test_the_checkpoint_and_a_cold_rebuild_are_the_same_after_the_move(fake, tmp_path, monkeypatch):
    (tmp_path / "x").mkdir(), (tmp_path / "y").mkdir()
    before, was = _comments(), _cold(tmp_path / "x", monkeypatch, OPEN, HELD, ALSO)
    ids = _rows("SELECT * FROM kanban_linear_out_sent ORDER BY 1, 2")
    got = _run()
    assert (got["cards"], got["comments"], got["skipped"]) == (2, 5, {}) and _moved() == [HELD, ALSO]
    assert _comments() == {OPEN: before[OPEN]} and _rows("SELECT * FROM kanban_linear_out_sent ORDER BY 1, 2") == ids
    since = len(fake.http)
    _synced()
    assert not _sent(fake, since) and len(fake.comments) == 6
    after = _cold(tmp_path / "y", monkeypatch, OPEN, HELD, ALSO)
    assert was[0]["exit"] == after[0]["exit"] == 0 and _undated(after) == _undated(was)
    assert _shown(HELD) == 3
    assert _run("restore", "--all")["restored"] == [HELD, ALSO] and _comments() == before


def _edited(conn, cid):
    conn.execute("UPDATE task_comments SET body = 'other' WHERE id = ?", (cid,))


def _no_receipt(conn, cid):
    conn.execute("DELETE FROM kanban_linear_checkpoint_proof WHERE kind = 'comment' AND key = ?", (str(cid),))


def _unconfirmed(conn, cid):
    conn.execute("DELETE FROM kanban_linear_out_confirmed WHERE kind = 'comment' AND key = ?", (str(cid),))


def _other_text_same_receipt(conn, cid):
    """The text differs from what was read back, and no queue entry says so."""
    _edited(conn, cid)
    conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ?", (str(cid),))


def _queued_again(conn, cid):
    """The same text, waiting to be sent."""
    conn.execute("INSERT OR REPLACE INTO kanban_capture_dirty (kind, key, generation) SELECT 'comment', ?, revision + 1 "
                 "FROM kanban_capture_meta", (str(cid),))


def _new_comment(conn, cid):
    kb.add_comment(conn, HELD, "lane-a", "not in Linear yet")


def _in_conflict(conn, cid):
    conn.execute("INSERT INTO kanban_linear_out_conflict (kind, key, generation, reason) VALUES ('card', ?, 1, 'x')", (HELD,))


def _card_edited(conn, cid):
    conn.execute("UPDATE tasks SET title = 'other' WHERE id = ?", (HELD,))


def _from_a_person(conn, cid):
    conn.execute("INSERT INTO linear_in_comments (task_id, comment_id, local_id, external) VALUES (?, 'c', ?, 1)", (HELD, cid))


def _second_issue(conn, cid):
    from hermes_cli.kanban_linear_parts import PLACED
    conn.execute(f"CREATE TABLE IF NOT EXISTS {PLACED} (key TEXT PRIMARY KEY, card TEXT NOT NULL, part INTEGER NOT NULL)")
    conn.execute(f"INSERT INTO {PLACED} (key, card, part) VALUES (?, ?, 2)", (str(cid), HELD))


def _open_child(conn, cid):
    conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'derived-from')", (HELD, OPEN))


def _deletion_unsent(conn, cid):
    """Edited, then deleted: capture keeps the row, and its queue entry waits."""
    _edited(conn, cid)
    conn.execute("DELETE FROM task_comments WHERE id = ?", (cid,))


def _deletion_in_conflict(conn, cid):
    _deletion_unsent(conn, cid)
    conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'comment' AND key = ?", (str(cid),))
    conn.execute("INSERT INTO kanban_linear_out_conflict (kind, key, generation, reason) VALUES ('comment', ?, 1, 'x')", (str(cid),))


@pytest.mark.parametrize("change", [_edited, _no_receipt, _unconfirmed, _other_text_same_receipt, _queued_again, _new_comment, _in_conflict,
                                    _card_edited, _from_a_person, _second_issue, _open_child, _deletion_unsent, _deletion_in_conflict])
def test_a_card_with_anything_linear_may_not_hold_stays_whole(fake, change):
    with _open(write=False) as conn:
        cid = conn.execute("SELECT MIN(id) FROM task_comments WHERE task_id = ?", (HELD,)).fetchone()[0]
        with contextlib.nullcontext() if change is _new_comment else kb.write_txn(conn):
            change(conn, cid)
    before = _comments()
    assert _run()["cards"] == 1 and _moved() == [ALSO] and _comments()[HELD] == before[HELD]


def test_a_strict_board_keeps_what_linear_holds(tmp_path, monkeypatch, all_assignees_spawnable):
    """Its checkpoint compares the text on the board itself."""
    _make(tmp_path, monkeypatch, "")
    assert _run()["eligible"] == 0 and _moved() == []


def test_a_card_closed_lately_stays(fake):
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET completed_at = ? WHERE id = ?", (int(time.time()) - (ca.MIN_DAYS - 1) * 86400, HELD))
    _synced()
    assert _run("run")["cards"] == 1 and _moved() == [ALSO]


def test_the_age_is_one_setting(fake, monkeypatch):
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET completed_at = ? WHERE id IN (?, ?)", (int(time.time()) - 3 * 86400, HELD, ALSO))
    _synced()
    assert _run("run", "--dry-run")["eligible"] == 0
    monkeypatch.setattr(ca, "MIN_DAYS", 2)
    assert _run("run")["cards"] == 2 and _moved() == [HELD, ALSO]


def test_a_cutoff_of_zero_is_a_cutoff(fake):
    assert _run("run", "--closed-before", "0")["eligible"] == 0 and _moved() == []


# --- a card that is needed again -------------------------------------------------------------------------------------------
def test_a_reopened_card_queues_no_comment_linear_holds(fake):
    before = _comments()
    _run()
    with _open() as conn:
        assert kb.reopen_task(conn, HELD, reason="again", actor="t")[0]
    now = _comments()
    assert now[HELD][:3] == before[HELD] and _moved() == [ALSO]
    assert {int(key) for key, in _queued()} == {row[0] for row in now[HELD][3:]}   # what the reopen wrote itself
    _synced()
    assert len(fake.comments) == 6 + len(now[HELD][3:])


def test_older_code_that_queues_every_restored_comment_sends_none(fake, monkeypatch):
    """Mixed versions: a process from before this change writes them back and settles none. The next sync reads and confirms."""
    before = _comments()
    _run()
    with monkeypatch.context() as m:
        m.setattr(cp, "proven_comments", lambda *args, **kwargs: set())
        _run("restore", HELD)
    assert len(_queued()) == 3
    since = len(fake.http)
    _synced()
    assert not _sent(fake, since) and _queued() == [] and len(fake.comments) == 6 and _comments()[HELD] == before[HELD]


def test_a_reopen_is_refused_by_name_when_the_archive_lost_them(fake):
    _run()
    _spoil(HELD)
    with _open() as conn, pytest.raises(ValueError, match=f"{HELD} were moved to .*no longer holds"):
        ok, why = kb.reopen_task(conn, HELD, reason="again", actor="t")
        assert not ok
        raise ValueError(why)
    assert _rows(f"SELECT status FROM tasks WHERE id = '{HELD}'") == [("done",)]
    _synced()   # the checkpoint does not need the text


def test_a_restored_text_that_differs_from_its_receipt_is_queued(fake):
    _run()
    with _open(write=True) as conn:
        conn.execute("UPDATE kanban_linear_checkpoint_proof SET digest = 'other' WHERE kind = 'comment'")
    _run("restore", HELD)
    assert len(_rows("SELECT key FROM kanban_capture_dirty WHERE kind = 'comment'")) >= 3


# --- the readers ------------------------------------------------------------------------------------------------------------
def test_the_comment_limit_of_a_card_counts_the_moved_ones(fake):
    with _open() as conn:
        count = lambda: (cap.linear_mapped_comments(conn, HELD), cap.linear_comment_ids(conn, [HELD]),   # noqa: E731
                         cap.linear_cards_over(conn, 2), cap.linear_cards_over(conn, 2, HELD), cap.linear_cards_over(conn, 3))
        before = count()
        assert before[0] == 3 and before[2] == {HELD}
    _run()
    with _open() as conn:
        assert count() == before
        kb.add_comment(conn, HELD, "lane-a", "one more on the closed card")
        assert cap.linear_cards_over(conn, 3) == {HELD}


def test_a_comment_added_to_a_moved_card_is_past_its_limit(fake, monkeypatch):
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 3)
    _run()
    with _open() as conn:
        cid = kb.add_comment(conn, HELD, "lane-a", "one too many")
        assert lo.comments_past_cap(conn) == {HELD: {str(cid)}}


def test_bootstrap_names_the_restore_command(fake):
    _run()
    with _open() as conn, lo.board_sync_lock(conn):
        cp.invalidate(conn)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 3 and "`hermes kanban comment-archive restore --all`" in step["stdout"], step
    _run("restore", "--all")
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0


@pytest.mark.parametrize("change, code", [(dr._delete_comment, drift.COMMENT_DELETED), (dr._delete_issue, drift.DELETED)])
def test_a_moved_comment_deleted_in_linear_is_sent_again(tmp_path, monkeypatch, all_assignees_spawnable, change, code):
    board = dr.Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n")
    board.status(board.parent, "done")
    _close(board.card)
    assert board.sync()["exit"] == 0
    assert _run()["cards"] == 1 and _moved() == [board.card]
    comments = set(board.fake.comments)
    change(board)
    step = board.sync()
    assert step["exit"] == 3 and dr._lines(step) == [f"pending {board.card}: {code}"], step
    assert _moved() == [] and set(board.fake.comments) == comments
    assert board.sync()["exit"] == 0
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=1" in step["stdout"], step


def test_the_dry_run_sends_a_deleted_moved_comment_as_the_sync_does(tmp_path, monkeypatch, all_assignees_spawnable):
    board = dr.Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n")
    board.status(board.parent, "done")
    _close(board.card)
    assert board.sync()["exit"] == 0 and _run()["cards"] == 1
    dr._delete_comment(board)
    dry = board.sync("--dry-run")
    assert "would send cards=0 comments=1 " in dry["stdout"] and "append_only" not in dry["stdout"], dry
    assert _moved() == [board.card] and "would send" not in board.sync()["stdout"] and len(board.fake.comments) == 4


def test_the_attribution_upgrade_is_refused_while_moved_comments_need_it(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _make(tmp_path, monkeypatch, without=ATTR)
    _run()
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text() + ATTR)
    since, step = len(fake.http), cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 3 and f"{HELD}, {ALSO} are in kanban-archive.db" in step["stdout"], step
    assert "`hermes kanban comment-archive restore --all`" in step["stdout"] and "confirmed" not in step["stdout"], step
    assert not _sent(fake, since) and "AttachmentCreate" not in fake.http[since:]
    _run("restore", "--all")
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 0 and "upgraded=6 already=0 " in step["stdout"], step
    assert _run()["cards"] == 2   # with author and time now: nothing left to upgrade
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    _archive().unlink()
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 3 and "cannot be read" in step["stdout"] and "confirmed" not in step["stdout"], step


# --- the archive is away for a while ------------------------------------------------------------------------------------------
def _issue(card):
    with _open() as conn:
        return dr._rid(conn, "card", card)


def _their_text(fake):
    cid = next(c["id"] for c in fake.comments.values() if c["issue"] == _issue(HELD))
    was = fake.comments[cid]["body"]
    fake.person_comment_edit(cid, "their text")
    return lambda: fake.comments[cid]["body"] == was


def _their_move(fake):
    fake.person_edit(_issue(HELD), state="state-todo")
    return lambda: _rows(f"SELECT status FROM tasks WHERE id = '{HELD}'") == [("todo",)]


def _their_relation(fake):
    fake.person_blocks(_issue(OPEN), _issue(HELD))
    return lambda: _rows("SELECT parent_id, child_id FROM task_links") == [(HELD, OPEN)]


@pytest.mark.parametrize("change, says", [(_their_text, "poll: failed: "), (_their_move, "poll: failed: "),
                                          (_their_relation, "relations: failed: ")])
def test_what_a_person_did_waits_for_the_archive(tmp_path, monkeypatch, all_assignees_spawnable, change, says):
    """No rule of the card refused it: nothing is answered, and it is taken in once the archive is back."""
    lift(monkeypatch)
    more = PERSON_TEXTS + f"        person_moves: [{PERSON}]\n        person_relations: [{PERSON}]\n"
    fake = _make(tmp_path, monkeypatch, AS_OF + CONTINUES + more)
    _run()
    _synced()
    cursor, keep, count = _rows("SELECT cursor FROM linear_in_state"), _archive().read_bytes(), len(fake.comments)
    done = change(fake)
    _archive().unlink()
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 3 and f"{says}CommentsNotMoved: the comments of {HELD} " in step["stdout"], step
        assert not done() and len(fake.comments) == count
        if change is _their_text:
            assert "checkpoint: confirmed" not in step["stdout"], step
            assert _rows("SELECT cursor FROM linear_in_state") == cursor
    if change is _their_text:
        step = cli("linear-unenrol")
        assert step["exit"] == 3 and "nothing unenrolled" in step["stdout"], step
    _archive().write_bytes(keep)
    assert cli("linear-sync")["exit"] == 0 and done()
    _synced()


def test_a_deleted_moved_comment_waits_for_the_archive(tmp_path, monkeypatch, all_assignees_spawnable):
    board = dr.Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n")
    board.status(board.parent, "done")
    _close(board.card)
    assert board.sync()["exit"] == 0 and _run()["cards"] == 1
    dr._delete_comment(board)
    keep = _archive().read_bytes()
    _archive().unlink()
    step = board.sync()
    assert step["exit"] == 3 and "poll: failed: CommentsNotMoved: " in step["stdout"], step
    assert "checkpoint: confirmed" not in step["stdout"] and len(board.fake.comments) == 3
    _archive().write_bytes(keep)
    assert board.sync()["exit"] == 3 and len(board.fake.comments) == 4 and board.sync()["exit"] == 0


# --- a roll back and a second enrolment --------------------------------------------------------------------------------------
def test_a_roll_back_and_a_second_enrolment_lose_and_repeat_nothing(fake, tmp_path, monkeypatch):
    before = _comments()
    _run()
    assert _unenrol() == [] and _moved() == [HELD, ALSO]
    assert _shown(HELD) == 3   # on plain SQLite too
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "would send cards=0 comments=0 " in dry["stdout"], dry
    assert _moved() == [HELD, ALSO] and _comments() == {OPEN: before[OPEN]}
    _synced()
    assert _comments() == before and _moved() == [] and len(fake.comments) == 6 and len(fake.issues) == 3
    assert _run()["comments"] == 5
    _synced()
    assert _cold(tmp_path, monkeypatch, HELD)[0]["exit"] == 0 and len(fake.comments) == 6


def test_a_second_enrolment_is_refused_only_for_what_the_archive_lacks(fake):
    _run()
    _unenrol()
    keep = _archive().read_bytes()
    _spoil(HELD)
    since = len(fake.http)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "refused (linear_enrol_comment_missing): 3 comment(s) " in step["stderr"], step
    assert [x.split("/")[0] for x in step["stderr"].splitlines() if x.startswith(ca.ENROL_MISSING)] == [f"{ca.ENROL_MISSING}:{HELD}"]
    assert _moved() == [HELD, ALSO] and not _sent(fake, since)
    _archive().unlink()
    step = cli("linear-sync")
    assert step["exit"] == 2 and "): 5 comment(s) " in step["stderr"] and "cannot be read" in step["stderr"], step
    _archive().write_bytes(keep)
    _synced()


def test_a_compact_board_with_author_labels_is_enrolled_again(tmp_path, monkeypatch, all_assignees_spawnable):
    """Its size check counts the labels of the moved comments, before the tables of the new enrolment are there."""
    fake = _make(tmp_path, monkeypatch, AS_OF + CONTINUES, profile="compact")
    before = _comments()
    assert _run()["cards"] == 2 and _unenrol() == []
    _synced()
    assert _comments() == before and len(fake.comments) == 6


def test_an_archive_row_of_another_card_is_not_written_back(fake):
    """The wrong archive beside the board: it has the id under a card that is here, the board knows whose it was."""
    with _open(write=True) as conn:
        cid = conn.execute("SELECT MIN(id) FROM task_comments WHERE task_id = ?", (HELD,)).fetchone()[0]
        conn.execute("DELETE FROM task_comments WHERE id = ?", (cid,))   # while enrolled: capture keeps whose it was
    _synced()
    _unenrol()
    row = {"id": cid, "task_id": OPEN, "author": "x", "body": "of another board", "created_at": 1}
    with ca._archive(_archive(), write=True) as arch:
        ca._store(arch, list(row), [row], 1)
    with _open(write=True) as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (HELD,))
    step = cli("linear-sync")
    assert step["exit"] == 2 and f"{ca.ENROL_MISSING}:{HELD}/{cid}" in step["stderr"], step
    assert not _rows(f"SELECT 1 FROM task_comments WHERE id = {cid}")


@pytest.mark.parametrize("cells", [{"task_id": OPEN}, {"body": "of another board"}])
def test_an_archive_row_no_receipt_here_is_of_is_not_written_back(fake, cells):
    """The board has no row, no mark and nothing kept of the comment: only its receipt says whose it was, and which text."""
    _unenrol()
    rows = _take_out(HELD, archive=False)
    with ca._archive(_archive(), write=True) as arch:
        ca._store(arch, list(rows[0]), [{**rows[0], **cells}, *rows[1:]], 1)
    before, since = _comments(), len(fake.http)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "refused (linear_enrol_comment_missing): 1 comment(s) " in step["stderr"], step
    assert _comments() == before and not _sent(fake, since)
    _archive().unlink()
    with ca._archive(_archive(), write=True) as arch:
        ca._store(arch, list(rows[0]), rows, 1)
    _synced()
    assert len(_comments()[HELD]) == 3 and len(fake.comments) == 6
