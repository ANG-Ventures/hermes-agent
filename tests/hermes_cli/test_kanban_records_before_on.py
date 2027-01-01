"""What had to hold before ``records.prs``, ``reviews`` or ``decisions`` may go to ``on``, and before a backfill of a real
board: the rebuild, old copies of a board, and boards that are not in WAL mode. Each test names its Prism finding."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_records_mandatory as mandatory
from tests.hermes_cli.test_kanban_records_prs import _cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_pr_owner as owner
from hermes_cli import kanban_records_prs as krp
from hermes_cli import model_registry, profiles

home, conn = mandatory.home, mandatory.conn
PR, RED = mandatory.PR, mandatory.RED
REPO, NUMBER = PR.split("#")[0], int(PR.split("#")[1])
RULED = "APOLLO ACE RULED: msg 1585592084897988680"


def _rebuild(*args):
    return _cli("--board", "default", "records", "rebuild", *args)


def _on(home, *names):
    mandatory._switch(home, dict.fromkeys(names, "on"))


def _table(conn, name):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {name} ORDER BY 1")]


# --- A: the rebuild ------------------------------------------------------------------------------

@pytest.mark.parametrize("reviews", ["off", "on"])
def test_a_late_send_back_of_a_rebuilt_ended_review_reaches_the_builder(home, conn, reviews):
    """d7ab7578bfe2."""
    with rec.older_writers():
        tid = mandatory._card(conn)
        assert kb.complete_task(conn, tid, summary="ok", force=True)
        assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
    assert kb.get_task(conn, tid).assignee == "human:one"
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    mandatory._switch(home, {"reviews": reviews})
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


def test_a_choice_made_after_the_ended_review_stands(home, conn):
    """d7ab7578bfe2, the other way round: the stamp must not say that every assignment was made in review."""
    with rec.older_writers():
        tid = mandatory._card(conn)
        assert kb.complete_task(conn, tid, summary="ok", force=True)
        assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
        assert kb.assign_task(conn, tid, "builder-b")
    assert _rebuild("--apply") == 0
    _on(home, "reviews")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "builder-b"


def test_undo_takes_the_stamp_of_an_ended_review_back(home, conn):
    with rec.older_writers():
        assert kb.complete_task(conn, mandatory._card(conn), summary="ok", force=True)
    assert _rebuild("--apply") == 0 and len(_table(conn, "review_assignments")) == 1
    assert _rebuild("--undo", "--apply") == 0
    assert _table(conn, "review_assignments") == _table(conn, "review_cycles") == []


def _roles(conn):
    return {r.task_id: r.role for r in krp.cards_for_pr(REPO, NUMBER, conn=conn)}


@pytest.mark.parametrize("again", [False, True])
def test_the_card_that_handed_a_pr_back_first_keeps_it_after_an_upgrade(home, conn, again):
    """f5d7187d8272. ``again``: the first card has handed it back once more since the upgrade."""
    with rec.older_writers():
        first = mandatory._done(conn, PR)
    conn.execute("UPDATE task_runs SET started_at = started_at - 60, ended_at = ended_at - 60")
    later = mandatory._done(conn, PR)
    if again:
        run = conn.execute("SELECT max(id) FROM task_runs WHERE task_id = ?", (first,)).fetchone()[0]
        with kb.write_txn(conn):
            krp.record_handback(conn, first, {"pr_url": PR}, run_id=run)
    before = _table(conn, "card_prs")
    assert _roles(conn)[later] == "implements"
    assert owner.pr_owner_card(conn, (REPO, NUMBER)) == first
    assert _rebuild("--check") == 1
    for _ in range(2):
        assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
        assert _roles(conn) == {first: "implements", later: "works_on"}
    _on(home, "prs")
    assert owner.pr_owner_card(conn, (REPO, NUMBER)) == first
    assert _rebuild("--undo", "--apply") == 0
    assert _table(conn, "card_prs") == before


@pytest.mark.parametrize("why", ["by hand", "it was first"])
def test_a_rebuild_leaves_a_pr_with_the_card_that_has_it_by_right(home, conn, why):
    """f5d7187d8272: a correction by hand stands, and so does a card whose own older hand-back no row knows."""
    with rec.older_writers():
        if why == "it was first":
            holder = mandatory._done(conn, PR)
            conn.execute("UPDATE task_runs SET started_at = started_at - 120, ended_at = ended_at - 120")
        other = mandatory._done(conn, PR)
        conn.execute("UPDATE task_runs SET started_at = started_at - 60, ended_at = ended_at - 60")
    if why == "by hand":
        holder = mandatory._done(conn, PR)
        conn.execute("UPDATE card_prs SET source = 'verb'")
    else:
        assert kb.edit_task(conn, holder, result="ok", metadata={"pr_url": PR})
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == {holder: "implements", other: "works_on"}


def test_an_undo_leaves_a_pr_that_was_corrected_since(home, conn):
    with rec.older_writers():
        mandatory._done(conn, PR)
    conn.execute("UPDATE task_runs SET started_at = started_at - 60, ended_at = ended_at - 60")
    mandatory._done(conn, PR)
    assert _rebuild("--apply") == 0
    third = kb.create_task(conn, title="t", assignee="worker")
    with kb.write_txn(conn):
        krp._correct(conn, third, op.extract_pr_refs(PR)[0], "implements", "", "apollo", "operator", None)
    assert _rebuild("--undo", "--apply") == 0
    assert [t for t, role in _roles(conn).items() if role == "implements"] == [third]


def test_the_check_names_a_proven_ruling_that_the_rows_cannot_use(home, conn, monkeypatch, capsys):
    """70f428321105. A rebuilt ruling never permits (D1, section 3.3), so switching over would lose this one. Saying it
    again is what clears the gap."""
    ref = kb.derive_session_ref("home")
    with rec.older_writers():
        tid = kb.create_task(conn, title="t", assignee="worker", session_id="home")
        cid = kb.add_comment(conn, tid, "apollo", RULED, session_ref=ref)
    conn.execute("UPDATE task_comments SET actor_proof = 'token' WHERE id = ?", (cid,))
    said = kb.home_ruling_msg_id(conn, tid, "home")
    assert said == 1585592084897988680
    assert _rebuild("--apply") == 0
    capsys.readouterr()
    assert _rebuild("--check") == 1
    out = capsys.readouterr().out
    assert "REFUSED" in out and tid in out and "complete:" not in out
    kb.add_comment(conn, tid, "apollo", RULED, session_ref=ref)
    assert _rebuild("--check") == 0
    _on(home, "decisions")
    assert kb.home_ruling_msg_id(conn, tid, "home") == said


def test_the_check_does_not_ask_for_rulings_nobody_reads_or_proved(home, conn):
    """70f428321105: of a closed card, and of a comment whose author nothing proves."""
    with rec.older_writers():
        closed, unproven = (kb.create_task(conn, title="t", assignee="worker") for _ in range(2))
        for tid in (closed, unproven):
            kb.add_comment(conn, tid, "apollo", RULED)
        assert kb.complete_task(conn, closed, summary="ok", force=True)
    conn.execute("UPDATE task_comments SET actor_proof = CASE task_id WHEN ? THEN 'token' ELSE 'none' END", (closed,))
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0


def _resumed_before_the_backfill(conn):
    with rec.older_writers():
        tid = mandatory._card(conn)
        assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    return tid


def test_a_rebuild_names_the_builder_of_a_review_resumed_before_it(home, conn):
    """7828a919cf04."""
    tid = _resumed_before_the_backfill(conn)
    before = _table(conn, "review_cycles")
    assert kb._last_cycle(conn, tid)["implementer"] is None
    assert _rebuild("--check") == 1
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert kb._last_cycle(conn, tid)["implementer"] == "worker"
    assert _rebuild("--undo", "--apply") == 0
    assert _table(conn, "review_cycles") == before
    assert _rebuild("--apply") == 0
    _on(home, "reviews")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


def test_a_rebuild_names_the_builder_also_when_that_review_has_ended(home, conn):
    """7828a919cf04, and its review ended before the backfill."""
    tid = _resumed_before_the_backfill(conn)
    assert kb.complete_task(conn, tid, summary="ok", force=True)
    assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
    assert _rebuild("--check") == 1
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    _on(home, "reviews")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


def test_the_check_refuses_while_a_review_names_no_builder(home, conn, capsys):
    """7828a919cf04: nothing tells who built it, so no rebuild can. A person names one, as the output says."""
    tid = _resumed_before_the_backfill(conn)
    conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
    assert _rebuild("--apply") == 0
    capsys.readouterr()
    assert _rebuild("--check") == 1
    out = capsys.readouterr().out
    assert tid in out and "complete:" not in out


# --- the first review of these fixes -------------------------------------------------------------

def _later(conn, seconds):
    """Everything on the board so far happened ``seconds`` earlier."""
    conn.execute("UPDATE task_runs SET started_at = started_at - ?, ended_at = ended_at - ?", (seconds, seconds))
    conn.execute("UPDATE task_events SET created_at = created_at - ?", (seconds,))
    conn.execute("UPDATE card_prs SET created_at = created_at - ?", (seconds,))


@pytest.mark.parametrize("known", [False, True])
def test_a_review_does_not_get_the_builder_of_an_older_one(home, conn, capsys, known):
    """27f2b45649a9. ``known``: the cycle has an event, and that event names nobody."""
    with rec.older_writers():
        tid = mandatory._card(conn, assignee="alice")
        assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    entered = conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'commented', '{}', 1)",
                           (tid,)).lastrowid
    conn.execute("DROP TRIGGER tasks_review_handoff")   # so that nothing tells who built what is in review now
    conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:one' WHERE id = ?", (tid,))
    conn.execute("DELETE FROM review_cycles")
    conn.execute("INSERT INTO review_cycles (task_id, reviewer, opened_at, open_event) VALUES (?, 'human:one', 1, ?)",
                 (tid, entered if known else None))
    assert _rebuild("--apply") == 0
    assert kb._last_cycle(conn, tid)["implementer"] is None
    capsys.readouterr()
    assert _rebuild("--check") == 1
    assert tid in capsys.readouterr().out


def test_the_check_refuses_while_a_reviewer_holds_a_card_nobody_is_known_to_have_built(home, conn, capsys):
    """27f2b45649a9: the review has ended, so a late send-back is what finds no builder."""
    with rec.older_writers():
        tid = mandatory._card(conn)
        assert kb.complete_task(conn, tid, summary="ok", force=True)
        assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
    assert _rebuild("--apply") == 0
    conn.execute("UPDATE review_cycles SET implementer = NULL, open_event = NULL")
    capsys.readouterr()
    assert _rebuild("--check") == 1
    assert tid in capsys.readouterr().out
    assert kb.assign_task(conn, tid, "builder-b")
    assert _rebuild("--check") == 0


def test_undo_takes_the_builder_of_an_ended_review_back(home, conn):
    """0b47dcdd1114."""
    tid = mandatory._card(conn)
    assert kb.complete_task(conn, tid, summary="ok", force=True)
    conn.execute("UPDATE review_cycles SET implementer = NULL")
    before = {t: _table(conn, t) for t in mandatory.TABLES}
    assert _rebuild("--apply") == 0 and kb._last_cycle(conn, tid)["implementer"] == "worker"
    assert _rebuild("--undo", "--apply") == 0
    assert {t: _table(conn, t) for t in mandatory.TABLES} == before


def test_a_pr_added_to_an_old_run_later_is_no_earlier_hand_back(home, conn):
    """820f552985c8."""
    edited = mandatory._done(conn, mandatory.OTHER)
    _later(conn, 60)
    holder = mandatory._done(conn, PR)
    assert kb.edit_task(conn, edited, result="ok", metadata={"pr_url": PR})
    roles = {holder: "implements", edited: "works_on"}
    assert _roles(conn) == roles
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == roles


@pytest.mark.parametrize("session, cited, rc", [
    ("home", "1585592084897988670", 1), ("other", "1585592084897988680", 1), ("home", "1585592084897988690", 0)])
def test_only_a_ruling_the_reader_can_use_clears_the_check(home, conn, session, cited, rc):
    """0108f8162130. The reader takes the highest message that the card's home cited."""
    with rec.older_writers():
        tid = kb.create_task(conn, title="t", assignee="worker", session_id="home")
        cid = kb.add_comment(conn, tid, "apollo", RULED, session_ref=kb.derive_session_ref("home"))
    conn.execute("UPDATE task_comments SET actor_proof = 'token' WHERE id = ?", (cid,))
    assert _rebuild("--apply") == 0
    kb.add_comment(conn, tid, "apollo", f"APOLLO ACE RULED: msg {cited}", session_ref=kb.derive_session_ref(session))
    said = kb.home_ruling_msg_id(conn, tid, "home")
    assert _rebuild("--check") == rc
    _on(home, "decisions")
    assert (kb.home_ruling_msg_id(conn, tid, "home") == said) is (rc == 0)


def _taken_by_an_older_card(conn):
    """``(older, later)``: the rebuild gave the older card the PR that the later one had."""
    with rec.older_writers():
        older = mandatory._done(conn, PR)
    _later(conn, 60)
    later = mandatory._done(conn, PR)
    assert _rebuild("--apply") == 0
    assert _roles(conn) == {older: "implements", later: "works_on"}
    return older, later


def test_undo_leaves_a_hand_back_made_after_the_rebuild(home, conn):
    """0619c17ed16c."""
    older, later = _taken_by_an_older_card(conn)
    with kb.write_txn(conn):
        krp._correct(conn, older, op.extract_pr_refs(PR)[0], "works_on", "", "apollo", "operator", None)
    assert kb.reopen_task(conn, later, to_status="ready", reason="again", actor="apollo")
    assert kb.claim_task(conn, later)
    assert kb.complete_task(conn, later, summary="ok", metadata={"pr_url": PR}, force=True)
    now = [r for r in _table(conn, "card_prs") if r[1] == later]
    assert now[0][4] == "implements"
    assert _rebuild("--undo", "--apply") == 0
    assert [r for r in _table(conn, "card_prs") if r[1] == later] == now


def test_a_pr_link_that_confirms_the_owner_stands(home, conn):
    """d295107499d8. The correction changes nothing in the row, only its event tells of it."""
    with rec.older_writers():
        older = mandatory._done(conn, PR)
    _later(conn, 60)
    later = mandatory._done(conn, PR)
    assert _cli("records", "pr-link", later, PR, "--role", "implements") == 0
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == {later: "implements", older: "works_on"}


# --- B: an old offline copy of a board -----------------------------------------------------------

def _old_copy(conn, path):
    with closing(sqlite3.connect(path)) as copy:
        conn.backup(copy)
    rec.make_legacy(path)
    return "--into", str(path)


def _implementers(path):
    with closing(sqlite3.connect(path)) as copy:
        return copy.execute("SELECT implementer, closed_at FROM review_cycles").fetchall()


def test_an_old_copy_with_a_claimed_review_is_rebuilt(home, conn, tmp_path):
    """570a785c9cf6. Its runs have no role: the claim tells that it is a reviewer's."""
    with rec.older_writers():
        assert kb.claim_review_task(conn, mandatory._card(conn, reviewer="reviewer"))
    into = _old_copy(conn, tmp_path / "old.db")
    assert _rebuild(*into, "--check") == 1 and _rebuild(*into, "--apply") == 0 and _rebuild(*into, "--check") == 0
    assert _implementers(tmp_path / "old.db") == [("worker", None)]


def test_an_old_copy_with_a_running_builder_is_rebuilt(home, conn, tmp_path, capsys):
    """2041de871570."""
    with rec.older_writers():
        tid = kb.create_task(conn, title="t", assignee="worker")
        assert kb.claim_task(conn, tid)
    into = _old_copy(conn, tmp_path / "old.db")
    assert _rebuild(*into, "--check") == 0 and _rebuild(*into, "--apply") == 0
    assert "no such column" not in capsys.readouterr().err
    assert _implementers(tmp_path / "old.db") == []


# --- C: a board that is not in WAL mode ----------------------------------------------------------

@pytest.fixture
def delete_mode(conn):
    """The board's connection, in rollback-journal mode, and its journal lines."""
    assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    return lambda: [(e["task_id"], e["kind"]) for e in journal.read_entries(None)]


def _deny_commit(conn, act):
    def deny(action, what, *_):
        return sqlite3.SQLITE_DENY if (action, what) == (sqlite3.SQLITE_TRANSACTION, "COMMIT") else sqlite3.SQLITE_OK
    conn.set_authorizer(deny)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            act()
    finally:
        conn.set_authorizer(None)
    assert not conn.in_transaction


@pytest.mark.parametrize("finding, act", [
    ("7cdedb5cbe66", lambda c, tid: kb.archive_task(c, tid)),
    ("592124adfdca", lambda c, tid: kb.complete_task(c, tid, summary="ok", force=True)),
    ("87cdbbc0351b", lambda c, tid: kb.request_sendback(c, tid, payload=RED)),
])
def test_a_denied_commit_leaves_no_line_on_a_board_without_wal(home, conn, delete_mode, finding, act):
    _on(home, "reviews")
    tid = mandatory._card(conn)
    lines = delete_mode()
    _deny_commit(conn, lambda: act(conn, tid))
    assert kb.get_task(conn, tid).status == "review" and delete_mode() == lines
    assert act(conn, tid)
    assert len(delete_mode()) > len(lines)


def _forced_pin(conn, tid):
    return kb.set_model_override(conn, tid, "edge beta", "claude-alr", force_model_reason="catalog lag")


def _forced_create(conn, tid):
    return kb.create_task(conn, title="t", assignee="worker", model_override="edge beta", provider_override="claude-alr",
                          force_model_reason="catalog lag")


@pytest.mark.parametrize("act", [_forced_pin, _forced_create])
def test_a_refused_decision_leaves_no_line_on_a_board_without_wal(home, conn, delete_mode, monkeypatch, act):
    """5558bb81d6fd."""
    monkeypatch.setattr(profiles, "current_profile_name", lambda *a: "apollo")
    monkeypatch.setattr(model_registry, "catalog_for", lambda provider: ("claude-alr/claude-sonnet-5-5",))
    tid = kb.create_task(conn, title="t", assignee="worker")
    conn.execute("CREATE TRIGGER refused BEFORE INSERT ON decisions BEGIN SELECT RAISE(ABORT, 'refused row'); END")
    lines = delete_mode()
    with pytest.raises(sqlite3.DatabaseError, match="refused row"):
        act(conn, tid)
    assert kb.get_task(conn, tid).model_override is None and delete_mode() == lines
    conn.execute("DROP TRIGGER refused")
    assert act(conn, tid)
    assert len(delete_mode()) > len(lines)
