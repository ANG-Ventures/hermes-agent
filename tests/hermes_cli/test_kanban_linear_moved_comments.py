"""t_89ff1ee3: what still read a card's comments off the board only, after ``comment-archive`` had moved them. Synthetic,
offline, the fake provider only."""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_comment_archive as ca, kanban_db as kb, kanban_linear_checkpoint as cp
from hermes_cli import kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_open_pr as op, kanban_supersede_content as sc
from hermes_cli.kanban_archive_read import MOVED_TABLE
from tests.hermes_cli import linear_fake as lf, test_kanban_linear_drift as dr
from tests.hermes_cli.test_kanban_comment_archive import AS_OF, _archive, _comments, _moved, _open, _run, _spoil
from tests.hermes_cli.test_kanban_comment_archive_linear_held import (
    AGO, ALSO, HELD, OPEN, _close, _make, _synced)
from tests.hermes_cli.test_kanban_linear_reenrol import CONTINUES, _rows, _take_out, _unenrol
from tests.hermes_cli.test_kanban_linear_switch import _operator
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.platforms("posix")   # the board sync lock is fcntl


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    return _make(tmp_path, monkeypatch)


# --- 0b43f20b18e2: the archive gate ----------------------------------------------------------------------------------------
@pytest.fixture
def decided(fake, monkeypatch, request):
    """HELD's only PR was closed unmerged, and the comment that says why was moved to the archive. Its id."""
    monkeypatch.setattr(op, "_default_query", lambda: lambda repo, n: {"state": "CLOSED"})
    monkeypatch.setattr(op, "_default_terminal_record", lambda: lambda *a: None)   # no decision on the PR's own thread
    with _open() as conn:
        cid = kb.add_comment(conn, HELD, "apollo", getattr(request, "param", "PR #5 CLOSED: REJECTED -- the other way won"))
    with _open(write=True) as conn:
        conn.execute("INSERT INTO task_runs (task_id, status, outcome, started_at, ended_at, metadata) VALUES "
                     "(?, 'done', 'completed', ?, ?, ?)",
                     (HELD, AGO, AGO, json.dumps({"pr_url": "https://github.com/ANG-Ventures/r/pull/5"})))
    _synced()
    assert _run()["cards"] == 2 and _moved() == [HELD, ALSO]
    return cid


def test_a_moved_close_decision_lets_the_card_be_archived(decided):
    assert cli("archive", HELD)["exit"] == 0
    assert _rows(f"SELECT status FROM tasks WHERE id = '{HELD}'") == [("archived",)] and _moved() == [HELD, ALSO]


def test_a_moved_comment_from_linear_is_no_close_decision(decided):
    with _open(write=True) as conn:
        conn.execute("INSERT INTO linear_in_comments (task_id, comment_id, local_id, external) VALUES (?, 'c', ?, 1)", (HELD, decided))
    step = cli("archive", HELD)
    assert step["exit"] == 1 and "CLOSED WITHOUT MERGE" in step["stderr"], step


@pytest.mark.parametrize("lose", [_spoil, lambda card: _archive().unlink()])
def test_a_close_decision_that_cannot_be_read_is_named(decided, lose):
    lose(HELD)
    step = cli("archive", HELD)
    assert step["exit"] == 1 and "CLOSED WITHOUT MERGE" in step["stderr"], step
    assert f"archived comments could not be read, so a decision there does not count: the 4 moved comment(s) of {HELD}" in step["stderr"], step
    with _open() as conn:   # one on the board is enough all the same
        kb.add_comment(conn, HELD, "apollo", "PR #5 CLOSED: REJECTED")
    assert cli("archive", HELD)["exit"] == 0


def _content(monkeypatch, lacks):
    """Every commit is on the default branch, and the files ``lacks`` of a PR are not in it."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)   # with it the gate never asks for the ancestry of a commit
    monkeypatch.setattr(op, "sha_on_default", lambda repo, sha: True)
    monkeypatch.setattr(op, "_default_close_record", lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_superseded_open.pr_thread", lambda repo, n: None)
    monkeypatch.setattr(sc, "default_content_check", lambda: lambda repo, n, sha: {"sha": sha, "default": "main", "differs": lacks})


@pytest.mark.parametrize("decided", ["PR #5 SUPERSEDED-BY abc1234"], indirect=True)
@pytest.mark.parametrize("moved", [True, False])
def test_a_commit_named_in_a_comment_must_carry_the_content_of_the_pr(decided, monkeypatch, moved):
    """Prism 313289343517: it was enough that the commit is on the default branch."""
    lacks = ["a.py"]
    _content(monkeypatch, lacks)
    if not moved:
        assert _run("restore", HELD)["restored"] == [HELD]
    with _open() as conn, pytest.raises(sc.SupersededContentError, match="a.py"):
        kb.archive_task(conn, HELD)
    assert _rows(f"SELECT status FROM tasks WHERE id = '{HELD}'") == [("done",)]
    lacks.clear()
    with _open() as conn:
        assert kb.archive_task(conn, HELD)


@pytest.mark.parametrize("decided", ["PR #5 CLOSED: REJECTED -- the other way won\nPR #34 SUPERSEDED-BY abc1234"], indirect=True)
@pytest.mark.parametrize("moved", [True, False])
def test_a_commit_named_for_another_pr_is_no_reason_to_refuse(decided, monkeypatch, moved):
    """Prism 313289343517, second round: one comment says it of #34, which is not the card's."""
    _content(monkeypatch, ["a.py"])
    if not moved:
        assert _run("restore", HELD)["restored"] == [HELD]
    with _open() as conn:
        assert kb.archive_task(conn, HELD)


# --- 3bab89e77fd5: the list of refused texts --------------------------------------------------------------------------------
@pytest.mark.parametrize("unmarked", [False, True])
def test_triage_lists_the_moved_comments_a_second_enrolment_writes_back(fake, monkeypatch, unmarked):
    """Moved while enrolled, with a mark, or by the retention job after the roll back, without one."""
    from agent import redact

    if not unmarked:
        _run()
    _unenrol()
    monkeypatch.setattr(redact, "egress_rules", lambda text: ("vendor_key",) if text.startswith("alpha") else ())
    if unmarked:
        for card in (HELD, ALSO):
            _take_out(card, archive=True)
    step = cli("linear-secrets", "--json")
    assert step["exit"] == 0, step
    ids = [int(t["field"].split(":")[1]) for t in json.loads(step["stdout"])["texts"] if t["field"].startswith("comment:")]
    with ca._archive(_archive()) as arch:
        moved = {r[0] for r in arch.execute("SELECT id FROM task_comments WHERE body LIKE 'alpha%'")}
    assert moved and moved <= set(ids)
    assert set(_comments()) == {OPEN}   # read on the copy, never on the board
    assert _moved() == ([] if unmarked else [HELD, ALSO])


def test_triage_of_an_enrolment_that_starts_anew_has_the_moved_comments_of_the_cards_it_takes(tmp_path, monkeypatch,
                                                                                            all_assignees_spawnable):
    """Reopened by a write that skipped the runtime: without ``reenrol_continues`` too the enrolment brings them back."""
    from agent import redact

    _make(tmp_path, monkeypatch, AS_OF)
    _run()
    _unenrol()
    with _open(write=True) as conn:
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (HELD,))
    monkeypatch.setattr(redact, "egress_rules", lambda text: ("vendor_key",))
    listed = lambda: {t["card"] for t in json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]   # noqa: E731
                      if t["field"].startswith("comment:")}
    assert listed() == {OPEN, HELD}
    _archive().unlink()
    step = cli("linear-secrets")
    assert step["exit"] == 2 and f"linear_comments_not_restored: the comments of {HELD} " in step["stderr"], step


def test_triage_is_refused_as_the_enrolment_is_when_the_archive_lacks_one(fake):
    _run()
    _unenrol()
    _spoil(HELD)
    step = cli("linear-secrets")
    assert step["exit"] == 2 and f"{ca.ENROL_MISSING}:{HELD}/" in step["stderr"], step


def test_triage_after_linear_on_lists_what_the_next_sync_judges(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 86733ca63d69: ``linear-on`` makes the next enrolment go on without ``reenrol_continues`` in the config."""
    from agent import redact

    _make(tmp_path, monkeypatch, AS_OF)
    _run()
    _operator(monkeypatch)
    assert cli("linear-off")["exit"] == 0 and cli("linear-on")["exit"] == 0
    monkeypatch.setattr(redact, "egress_rules", lambda text: ("vendor_key",) if text.startswith("alpha") else ())
    listed = {(t["card"], t["field"]) for t in json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]}
    assert _moved() == [HELD, ALSO] and {HELD, ALSO} <= {card for card, field in listed if field.startswith("comment:")}
    cli("linear-sync")   # it brings them back and is refused the same texts
    assert _moved() == [] and {(t["card"], t["field"]) for t in json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]} == listed


# --- 993815d735c8: the receipts of an earlier enrolment ----------------------------------------------------------------------
def test_a_roll_back_of_an_unfinished_enrolment_still_knows_whose_the_archived_comments_are(tmp_path, monkeypatch,
                                                                                          all_assignees_spawnable):
    clock = lf.Clock.install(monkeypatch)
    fake = _make(tmp_path, monkeypatch)
    before = _comments()
    _unenrol()
    fake.drain(2)   # the second enrolment stops before it read the comments back
    assert "checkpoint: confirmed" not in cli("linear-sync")["stdout"]
    with _open() as conn:
        assert cp._present(conn) and not conn.execute(f"SELECT 1 FROM {cp.PROOF} WHERE kind = 'comment'").fetchone()
    dropped = _run()["dropped"]
    old = _rows(f"SELECT name FROM sqlite_master WHERE name GLOB '{cp.PROOF}_*' AND type = 'table'")
    assert len(old) == 1 and old[0][0] not in dropped and len(dropped) == 2
    assert {kind for kind, in _rows(f'SELECT kind FROM "{old[0][0]}"')} == {"comment"}   # no more than is needed
    clock.sleep(7200)
    _unenrol()
    _take_out(HELD, archive=True)
    assert _run("restore", "--all")["restored"] == []   # it knows only marked ones, so the refusal does not name it
    _synced()
    assert _comments() == before and len(fake.comments) == 6
    assert len([n for n in _run()["dropped"] if n.startswith(cp.PROOF)]) == 2   # all read back: nothing is kept


def _proofs():
    return [n for n, in _rows(f"SELECT name FROM sqlite_master WHERE name GLOB '{cp.PROOF}_*' AND type = 'table' ORDER BY rowid")]


def test_the_receipts_kept_for_refused_comments_are_in_one_table_and_end(fake, monkeypatch):
    """Prism 3bb0e368abfe: each roll back could leave one more table, for good."""
    from agent import redact

    with _open() as conn:
        one, two = [(str(kb.add_comment(conn, HELD, "lane-a", body)), body) for body in ("text one", "text two")]
    _synced()
    refused = {one[1]}
    monkeypatch.setattr(redact, "egress_rules", lambda text: ("vendor_key",) if text in refused else ())
    _unenrol()
    cli("linear-sync")            # the second enrolment reads back all but ``one``
    _unenrol()
    refused.add(two[1])
    cli("linear-sync")            # the third all but both
    first, second = _proofs()
    with _open(write=True) as conn:
        conn.execute(f'UPDATE "{first}" SET digest = \'older\' WHERE key = ?', (two[0],))
    newest = dict(_rows(f"SELECT key, digest FROM \"{second}\" WHERE kind = 'comment'"))
    want = {one[0]: dict(_rows(f'SELECT key, digest FROM "{first}"'))[one[0]], two[0]: newest[two[0]]}
    assert first in _run()["dropped"] and _proofs() == [second]
    assert dict(_rows(f'SELECT key, digest FROM "{second}"')) == want
    assert _run()["dropped"] == [] and _proofs() == [second]   # the operator can still release them
    with _open(write=True) as conn:
        conn.execute("INSERT INTO kanban_linear_out_excluded VALUES (?)", (HELD,))
    assert _run()["dropped"] == [] and _proofs() == [second]   # left out by this enrolment only
    with _open(write=True) as conn:
        conn.execute("DELETE FROM kanban_linear_out_sent WHERE kind = 'comment' AND key IN (?, ?)", (one[0], two[0]))
    assert _run()["dropped"] == [second] and _proofs() == []


def test_a_card_left_out_by_one_enrolment_is_restored_by_the_next(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 67a448df948a: the enrolment that left the card out dropped the only receipts of its comments."""
    clock = lf.Clock.install(monkeypatch)
    fake = _make(tmp_path, monkeypatch)
    before = _comments()
    _unenrol()
    fake.drain(2)
    cli("linear-sync")   # the second enrolment has no receipt of its own yet
    with _open(write=True) as conn:
        conn.execute("INSERT INTO kanban_linear_out_excluded VALUES (?)", (HELD,))
    _run()
    clock.sleep(7200)
    _unenrol()
    _take_out(HELD, archive=True)
    _synced()
    assert _comments() == before and len(fake.comments) == 6


# --- c15a148ff52d: the size check ----------------------------------------------------------------------------------------------
def test_the_size_check_counts_the_labels_of_unmarked_archived_comments(tmp_path, monkeypatch, all_assignees_spawnable):
    _make(tmp_path, monkeypatch, profile="compact")
    _unenrol()
    _take_out(HELD, archive=True)
    before = _comments()
    monkeypatch.setattr(ci, "MAX_LABELS", 2)
    with _open() as conn:
        said = lo._size_refusal(conn, large=True, compact=True, attribution=True, continues=True)
    assert said and "up to 3 distinct comment author label(s)" in said and _comments() == before


# --- 2f066dfdb352: the drift check ---------------------------------------------------------------------------------------------
def test_a_window_with_many_moved_comments_gone_reads_the_marks_once(tmp_path, monkeypatch, all_assignees_spawnable):
    board = dr.Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n")
    with board.open() as conn:
        for n in range(8):
            kb.add_comment(conn, board.card, "lane-a", f"note {n}")
    board.status(board.parent, "done")
    _close(board.card)
    assert board.sync()["exit"] == 0 and _run()["comments"] == 9
    from hermes_cli import kanban_linear_drift as drift
    real, reads = drift._look_again, []

    def counted(conn, *args):
        conn.set_trace_callback(lambda sql: reads.append(sql) if f"FROM {MOVED_TABLE}" in sql else None)
        try:
            return real(conn, *args)
        finally:
            conn.set_trace_callback(None)

    monkeypatch.setattr(drift, "_look_again", counted)
    dr._delete_issue(board)
    assert dr._lines(board.sync()) == [f"pending {board.card}: {drift.DELETED}"] and len(reads) == 1
    assert board.sync()["exit"] == 0 and _moved() == []


# --- 55fb4c97070c: a link that waits --------------------------------------------------------------------------------------------
def _link(parent, child):
    with _open(write=True) as conn:
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'derived-from')", (parent, child))


def test_a_card_whose_issue_has_a_link_to_send_stays_whole(fake):
    before = _comments()
    _link(ALSO, HELD)
    assert _run()["cards"] == 1 and _moved() == [ALSO] and _comments()[HELD] == before[HELD]   # the link is HELD's
    _synced()
    assert _run()["cards"] == 1 and _moved() == [HELD, ALSO]


def test_a_link_that_is_never_sent_keeps_no_card(fake):
    with _open(write=True) as conn:
        conn.execute("INSERT INTO tasks (id, title, status, created_at, completed_at) VALUES ('t_0000b001', 'x', 'done', 1, 1)")
        conn.execute("INSERT INTO kanban_linear_out_excluded VALUES ('t_0000b001')")
    _link("t_0000b001", HELD)
    assert _run()["cards"] == 2 and _moved() == [HELD, ALSO]
