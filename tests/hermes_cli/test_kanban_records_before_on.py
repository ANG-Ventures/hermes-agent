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
from hermes_cli import kanban_lifecycle_repair as lifecycle_repair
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
    mandatory._switch(home, {"prs": "off"})   # an undo is refused while it is on
    assert _rebuild("--undo", "--apply") == 0
    assert _table(conn, "card_prs") == before


def test_a_rebuild_leaves_a_pr_that_was_given_by_hand(home, conn):
    """f5d7187d8272: a correction by hand stands."""
    with rec.older_writers():
        other = mandatory._done(conn, PR)
    conn.execute("UPDATE task_runs SET started_at = started_at - 60, ended_at = ended_at - 60")
    holder = mandatory._done(conn, PR)
    conn.execute("UPDATE card_prs SET source = 'verb'")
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
    conn.execute("UPDATE task_runs SET started_at = started_at - ?, ended_at = ended_at - ?", (seconds + 1, seconds))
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


# --- the second review ---------------------------------------------------------------------------

def _implementer(conn):
    return [t for t, role in _roles(conn).items() if role == "implements"]


def test_an_edit_before_the_hand_back_does_not_date_it(home, conn):
    """d0a208023489: the edit is of another run."""
    first = mandatory._done(conn, mandatory.OTHER)
    assert kb.edit_task(conn, first, result="ok", metadata={"pr_url": mandatory.OTHER, "note": "n"})
    _later(conn, 60)
    holder = mandatory._done(conn, PR)
    _later(conn, 60)
    with rec.older_writers():
        assert kb.reopen_task(conn, first, to_status="ready", reason="again", actor="apollo")
        assert kb.claim_task(conn, first)
        assert kb.complete_task(conn, first, summary="ok", metadata={"pr_url": PR}, force=True)
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == {holder: "implements", first: "works_on"}


def test_a_former_reviewer_chosen_to_build_is_no_gap(home, conn):
    """8fd7ef37ec88: no builder is known, but the reviewer of the ended review was given the work after it."""
    tid = mandatory._card(conn, reviewer="reviewer")
    assert kb.complete_task(conn, tid, summary="ok", force=True)
    assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
    assert kb.assign_task(conn, tid, "someone") and kb.assign_task(conn, tid, "reviewer")
    conn.execute("UPDATE review_cycles SET implementer = NULL, open_event = NULL")
    assert _rebuild("--apply") == 0
    assert _rebuild("--check") == 0


def test_a_pr_the_holder_added_to_an_old_run_is_no_earlier_hand_back(home, conn):
    """e5c5b1d247f2: the row of the PR that the run named first tells that the edit brought this one."""
    with rec.older_writers():
        first = kb.create_task(conn, title="t", assignee="worker")
    holder = mandatory._done(conn, mandatory.OTHER)
    _later(conn, 60)
    with rec.older_writers():
        assert kb.claim_task(conn, first)
        assert kb.complete_task(conn, first, summary="ok", metadata={"pr_url": PR}, force=True)
    _later(conn, 60)
    assert kb.edit_task(conn, holder, result="ok", metadata={"pr_url": PR})
    assert _implementer(conn) == [holder]
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == {first: "implements", holder: "works_on"}


@pytest.mark.parametrize("confirmed", ["holder", "other"])
def test_the_check_names_a_pr_when_an_edit_hides_who_was_first(home, conn, capsys, confirmed):
    """e5c5b1d247f2: the edit named the PR for the first time or once more, and nothing tells which. ``pr-link`` settles it."""
    with rec.older_writers():
        holder = mandatory._done(conn, PR)
        _later(conn, 60)
        other = mandatory._done(conn, PR)
        _later(conn, 60)
    assert kb.edit_task(conn, holder, result="ok", metadata={"pr_url": PR})
    assert _rebuild("--apply") == 0
    assert _roles(conn) == {holder: "implements", other: "works_on"}
    capsys.readouterr()
    assert _rebuild("--check") == 1
    out = capsys.readouterr().out
    assert all(name in out for name in (PR, holder, other)) and "complete:" not in out
    with kb.write_txn(conn):
        krp._correct(conn, {"holder": holder, "other": other}[confirmed], op.extract_pr_refs(PR)[0], "implements", "",
                     "apollo", "operator", None)
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _implementer(conn) == [{"holder": holder, "other": other}[confirmed]]


@pytest.mark.parametrize("pruned", [False, True])
def test_hand_backs_of_one_second_go_by_their_events(home, conn, pruned):
    """385c4a71e858. A run gets its id at the claim. ``pruned``: with the events gone, nothing tells."""
    holder, other = (kb.create_task(conn, title="t", assignee="worker") for _ in range(2))
    assert kb.claim_task(conn, other) and kb.claim_task(conn, holder)
    assert kb.complete_task(conn, holder, summary="ok", metadata={"pr_url": PR}, force=True)
    with rec.older_writers():
        assert kb.complete_task(conn, other, summary="ok", metadata={"pr_url": PR}, force=True)
    conn.execute("UPDATE task_runs SET ended_at = (SELECT max(ended_at) FROM task_runs)")
    if pruned:
        conn.execute("DELETE FROM task_events WHERE kind = 'completed'")
    assert _rebuild("--apply") == 0
    assert _roles(conn) == {holder: "implements", other: "works_on"}
    assert _rebuild("--check") == int(pruned)


@pytest.mark.parametrize("entry", ["update", "insert", "repair"])
def test_a_placeholder_is_no_known_builder(home, conn, capsys, entry):
    """27f2b45649a9: the board's own repair writes a name into the hand-off also when it knows none."""
    tid = kb.create_task(conn, title="t", assignee="human:one")
    if entry == "insert":
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (tid,))
        row = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone(), id="t_0000000a", status="review")
        conn.execute(f"INSERT INTO tasks ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        tid = row["id"]
    else:
        conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:two' WHERE id = ?", (tid,))
    if entry == "repair":
        conn.execute("DELETE FROM task_events WHERE kind = 'review_requested'")
        conn.execute("DELETE FROM review_cycles")
        assert lifecycle_repair.repair(conn, apply=True)["changes"]
    assert _rebuild("--apply") == 0
    assert kb._last_cycle(conn, tid)["implementer"] is None
    capsys.readouterr()
    assert _rebuild("--check") == 1
    assert tid in capsys.readouterr().out
    _on(home, "reviews")
    assert kb.request_sendback(conn, tid, payload=RED)[0] is False
    assert _cli("assign", tid, "builder-b", "--request-changes", "red") == 0
    assert kb.get_task(conn, tid).assignee == "builder-b" and _rebuild("--check") == 0


# --- the third review ----------------------------------------------------------------------------

@pytest.mark.parametrize("about", ["home", "block"])
def test_the_check_names_a_ruling_from_before_comments_were_stamped(home, conn, capsys, about):
    """91cbecc91ea0. The readers accept its label alone, so the switch would lose it."""
    with rec.older_writers():
        tid = kb.create_task(conn, title="t", assignee="worker", session_id="home")
        if about == "block":
            assert kb.block_task(conn, tid, kind="needs_input", reason="which one?")
        cid = kb.add_comment(conn, tid, "apollo", "APOLLO RULED: go" if about == "block" else RULED,
                             session_ref=kb.derive_session_ref("home"))
    conn.execute("UPDATE task_comments SET actor_proof = NULL, actor_id = NULL, actor_kind = NULL WHERE id = ?", (cid,))
    conn.execute("UPDATE board_identity SET stamps_from = ?", (cid + 1,))

    def said():
        return kb._ruled_since_block(conn, tid) if about == "block" else kb.home_ruling_msg_id(conn, tid, "home")
    assert said()
    assert _rebuild("--apply") == 0
    capsys.readouterr()
    assert _rebuild("--check") == 1
    assert tid in capsys.readouterr().out
    conn.execute("UPDATE board_identity SET stamps_from = ?", (cid,))   # written later, its missing stamp proves nothing
    assert _rebuild("--check") == 0


@pytest.mark.parametrize("pruned", [False, True])
@pytest.mark.parametrize("cited, rc", [("1585592084897988690", 0), ("1585592084897988670", 1)])
def test_an_override_of_the_home_can_hold_the_citation(home, conn, cited, rc, pruned):
    """90f59ee1a057. The reader takes the highest message of both, whatever the switch says. ``pruned``: with the switch
    on it reads the override's row, which outlives the event, and so does the check."""
    with rec.older_writers():
        tid = kb.create_task(conn, title="t", assignee="worker", session_id="home")
        cid = kb.add_comment(conn, tid, "apollo", RULED, session_ref=kb.derive_session_ref("home"))
    conn.execute("UPDATE task_comments SET actor_proof = 'token' WHERE id = ?", (cid,))
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "operator_override", {"by_sessions": ["home"], "reason": f"msg {cited}"})
    said = kb.home_ruling_msg_id(conn, tid, "home")
    assert _rebuild("--apply") == 0
    if pruned:
        conn.execute("DELETE FROM task_events WHERE kind = 'operator_override'")
    assert _rebuild("--check") == rc
    _on(home, "decisions")
    assert (kb.home_ruling_msg_id(conn, tid, "home") == said) is (rc == 0)


def test_a_rebuild_of_some_cards_leaves_the_pr_of_another(home, conn):
    """0a5808c67de2: a done card is not one of ``--open-cards``. The full rebuild settles it."""
    with rec.older_writers():
        first = mandatory._card(conn)
    _later(conn, 60)
    later = mandatory._done(conn, PR)
    before = [r for r in _table(conn, "card_prs") if r[1] == later]
    for _ in range(2):
        assert _rebuild("--apply", "--open-cards") == 0
        assert [r for r in _table(conn, "card_prs") if r[1] == later] == before
        assert _roles(conn) == {later: "implements", first: "works_on"}
    assert _rebuild("--check") == 1
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    assert _roles(conn) == {first: "implements", later: "works_on"}


def test_a_review_that_ended_with_another_reviewer_goes_back_to_the_builder(home, conn):
    """39b3f0d33d68: an older writer went on after an earlier rebuild."""
    with rec.older_writers():
        tid = mandatory._card(conn, "", reviewer="reviewer")
    assert _rebuild("--apply") == 0
    with rec.older_writers():
        assert kb.assign_task(conn, tid, "second")
        assert kb.complete_task(conn, tid, summary="ok", force=True)
        assert kb.reopen_task(conn, tid, to_status="todo", reason="again", actor="apollo")
    assert kb.get_task(conn, tid).assignee == "second"
    assert _rebuild("--apply") == 0 and _rebuild("--check") == 0
    _on(home, "reviews")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


def test_a_second_rebuild_adds_no_cycle_to_a_review_with_no_events(home, conn):
    """The card is older than its review, and its events are pruned: only the status moves tell when it entered."""
    with rec.older_writers():
        tid = mandatory._card(conn)
    conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
    conn.execute("UPDATE tasks SET created_at = created_at - 60 WHERE id = ?", (tid,))
    assert _rebuild("--apply") == 0
    cycles = _table(conn, "review_cycles")
    assert _rebuild("--apply") == 0
    assert _table(conn, "review_cycles") == cycles and len(cycles) == 1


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
