"""t_e4efc0bc: a card's own issue loses our record while its priority and the board's differ. The card is held under a name that
``linear-release`` ends; it was pending for good (``unconfirmed_create_differs``). For an issue a person created the same is in
``test_kanban_linear_native_priority``. Offline: the recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import linear_fake, test_kanban_linear_person_edits as cards
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_native_priority import BOARDS, REAL, Linear
from tests.hermes_cli.test_kanban_linear_person_edits import Board
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SEND = "        send: deferred\n"   # ``Board`` writes it too
LOCAL = {1: 90, 2: 70}             # the local priority of an imported bucket


class Answers(Linear):
    """Each issue mutation answers with what a large board asks for: that reply is its receipt."""

    later_page = False   # every attachment of an issue is on a page after the one a read returns

    def _node(self, i):
        node = super()._node(i)
        if self.later_page:
            node["attachments"] = {"nodes": [], "pageInfo": {"hasNextPage": True}}
        return node

    def _stored(self, iid):
        return {**super()._stored(iid), **{k: v for k, v in self._node(self.issues[iid]).items()
                                           if k in ("title", "priority", "state", "team")}}


@pytest.fixture(params=[*BOARDS, "person_edits"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    """A confirmed card, priority 75 and bucket 2, whose issue has lost our record since."""
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())   # readable stores
    monkeypatch.setattr(cards, "FakeLinear", Answers)
    board = Board(tmp_path, monkeypatch, on=request.param == "person_edits",
                  extra=BOARDS.get(request.param, "").replace(SEND, ""))
    board.name = request.param
    assert (board.local[2], board.issue[2], board.state, board.held) == (75, 2, lo.CONFIRMED, [])
    attachments = board.fake.issues[board.iid]["attachments"]
    board.record = dict(attachments)
    attachments.clear()
    return board


def _syncs(b):
    return [b.sync() for _ in range(3)]


def _block(b):
    with kb.connect_closing() as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")


def _unblock(b):
    with kb.connect_closing() as conn:
        assert kb.unblock_task(conn, b.card)


def _asked(ours, theirs):
    return [f"status_request local={ours} linear={theirs} record=lost"]


def _record(b):
    (record,) = b.fake.issues[b.iid]["attachments"].values()
    return record["metadata"]["card"]


def _change(b, sql=None):
    """The card is unsent again, its priority as it was."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        if sql:
            conn.execute(sql)
        lo.mark_card(conn, b.card)


@pytest.mark.parametrize("stands", ["agent", "person"])
@pytest.mark.parametrize("theirs", [2, 1], ids=["untouched", "moved"])
def test_the_card_is_held_and_a_release_ends_it(b, theirs, stands):
    if theirs != 2:
        b.fake.person_edit(b.iid, priority=theirs)
    b.edit("--priority", "10")
    steps = _syncs(b)
    assert (b.state, b.held) == (lo.CONFLICT, [f"person_edit priority local=10 linear={theirs}"]), steps
    assert b.issue[2] == theirs and b.sent("IssueUpdate") == []
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held) == (lo.CONFIRMED, []), steps
    assert (b.local[2], b.issue[2]) == ((10, 4) if stands == "agent" else (LOCAL[theirs], theirs))


@pytest.mark.parametrize("mover", ["board", "person"])
def test_a_status_that_moved_too_is_not_sent_and_is_asked_about(b, mover):
    """Only the lost record said whose move it was. Linear's state stays, and the card is held for it like any other."""
    b.edit("--priority", "10")
    if mover == "person":
        b.fake.person_edit(b.iid, priority=1, state="state-done")
    else:
        b.fake.person_edit(b.iid, priority=1)
        _block(b)
    ours, theirs = ("ready", "Done") if mover == "person" else ("blocked", "Ready")
    steps = _syncs(b)
    assert b.held == _asked(ours, theirs), steps
    assert b.fake.issues[b.iid]["state"] == f"state-{theirs.lower()}" and b.sent("IssueUpdate") == []
    b.fake.person_edit(b.iid, state=f"state-{ours}")   # both sides agree on it: the priority is judged next
    steps = _syncs(b)
    assert b.held == ["person_edit priority local=10 linear=1"], steps
    assert b.issue[2] == 1 and b.sent("IssueUpdate") == []
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.issue[2]) == (lo.CONFIRMED, [], 4), steps


def test_a_persons_priority_is_imported_once_the_statuses_agree(b):
    """The new record names no priority, so the card is sent once more. The board's own, which did not move, is no part of it."""
    _block(b)
    b.fake.person_edit(b.iid, priority=1)
    steps = _syncs(b)
    assert b.held == _asked("blocked", "Ready") and b.issue[2] == 1, steps
    b.fake.person_edit(b.iid, state="state-blocked")
    steps = _syncs(b)
    assert (b.local[2], b.issue[2], b.state, b.held) == (90, 1, lo.CONFIRMED, []), steps
    assert b.sent("IssueUpdate") == []


@pytest.mark.parametrize("agree", ["linear", "board"])
@pytest.mark.parametrize("mover", ["board", "person"])
def test_a_status_that_moved_alone_is_not_sent_and_is_asked_about(b, mover, agree):
    if mover == "board":
        _block(b)
    else:
        b.fake.person_edit(b.iid, state="state-blocked")
        _change(b)
    ours, theirs = ("blocked", "Ready") if mover == "board" else ("ready", "Blocked")
    steps = _syncs(b)
    assert (b.state, b.held) == (lo.CONFLICT, _asked(ours, theirs)), steps
    assert b.fake.issues[b.iid]["state"] == f"state-{theirs.lower()}" and b.sent("IssueUpdate") == []
    if agree == "linear":
        b.fake.person_edit(b.iid, state=f"state-{ours}")
    elif mover == "person":
        _block(b)
    else:
        _unblock(b)
    steps = _syncs(b)
    assert (b.state, b.held, b.sent("IssueUpdate")) == (lo.CONFIRMED, [], []), steps
    assert (_record(b)["status"], _record(b)["priority"]) == (ours if agree == "linear" else theirs.lower(), 75)   # whole again


# --- a release ends the hold for the status -----------------------------------------------------------------------------

@pytest.fixture
def moved(b):
    """The board alone moved the card, from blocked to ready, after the record was lost."""
    attachments = b.fake.issues[b.iid]["attachments"]
    attachments.update(b.record)
    _block(b)
    assert b.sync()["exit"] == 0 and (b.state, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, "state-blocked")
    attachments.clear()
    _unblock(b)
    b.start = len(b.fake.requests)
    steps = _syncs(b)
    assert b.held == _asked("ready", "Blocked") and b.sent("IssueUpdate") == [], steps
    return b


def _release(b, stands="agent"):
    return b.run("linear-release", b.card, "--stands", stands)


def test_an_agent_release_sends_the_boards_status_once(moved):
    b = moved
    assert b.run("claim", b.card)["exit"] != 0
    step = _release(b)
    assert step["exit"] == 0 and "the agent's status stands" in step["stdout"], step
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps
    assert len(b.sent("IssueUpdate")) == 1 and (_record(b)["status"], _record(b)["priority"]) == ("ready", 75)
    b.fake.person_edit(b.iid, state="state-blocked")   # the release was for that one send: this move is asked about
    steps = _syncs(b)
    assert b.held == ["status_request local=ready linear=Blocked"], steps
    b.fake.person_edit(b.iid, state="state-ready")
    _syncs(b)
    step = b.run("claim", b.card)
    assert step["exit"] == 0, step


def test_the_hold_says_that_the_record_was_lost_and_names_the_release(moved):
    b, command = moved, "linear-release {} --stands agent"
    held = json.loads(b.run("show", b.card, "--json")["stdout"])["linear_hold"]
    assert "record" in held["text"] and "lost" in held["text"] and command.format(b.card) in held["text"], held
    said = [c["body"] for c in b.fake.comments.values()]
    if b.name != "person_edits":   # only there is a hold said in Linear
        assert said == []
        return
    (text,) = said
    assert text.startswith("On hold: ") and "lost" in text and command.format(b.card) in text and "--stands person" not in text
    assert _release(b)["exit"] == 0
    _syncs(b)
    said = [c["body"] for c in b.fake.comments.values()]
    assert len(said) == 2 and said[1].startswith("Hold ended: "), said


def test_the_end_of_the_hold_is_said_too_when_the_statuses_agree(moved):
    b = moved
    b.fake.person_edit(b.iid, state="state-ready")
    steps = _syncs(b)
    said = [c["body"] for c in b.fake.comments.values()]
    assert (b.state, b.held) == (lo.CONFIRMED, []), steps
    assert [t.partition(": ")[0] for t in said] == (["On hold", "Hold ended"] if b.name == "person_edits" else []), said


@pytest.mark.parametrize("ours,stands", [("75", None), ("10", "agent"), ("10", "person")], ids=["same", "agent", "person"])
def test_a_release_of_the_status_decides_nothing_about_the_priority(moved, ours, stands):
    """A priority both changed is asked about next, before the status is sent, and has a release of its own."""
    b = moved
    b.fake.person_edit(b.iid, priority=1)
    b.edit("--priority", ours)
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert b.issue[2] == 1, steps
    if stands is None:
        assert (b.local[2], b.state, b.held) == (90, lo.CONFIRMED, []), steps
    else:
        assert b.held == ["person_edit priority local=10 linear=1"], steps
        assert _release(b, stands)["exit"] == 0
        steps = _syncs(b)
        assert (b.issue[2], b.state, b.held) == (4 if stands == "agent" else 1, lo.CONFIRMED, []), steps
    assert b.fake.issues[b.iid]["state"] == "state-ready"


def test_a_release_is_only_for_the_state_the_hold_names(moved):
    """The person moved the issue again since the last sync."""
    b = moved
    b.fake.person_edit(b.iid, state="state-done")
    step = _release(b)
    assert step["exit"] == 2 and "linear_status_request" in step["stderr"] and b.held == _asked("ready", "Done"), step
    steps = _syncs(b)
    assert b.held == _asked("ready", "Done") and b.fake.issues[b.iid]["state"] == "state-done", steps
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps


def test_a_released_state_that_comes_back_after_another_can_be_released_again(moved):
    b = moved
    assert _release(b)["exit"] == 0
    b.fake.person_edit(b.iid, state="state-done")   # before the send
    steps = _syncs(b)
    assert b.held == _asked("ready", "Done") and b.sent("IssueUpdate") == [], steps
    b.fake.person_edit(b.iid, state="state-blocked")
    _syncs(b)
    step = _release(b)
    assert step["exit"] == 0, step
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_priority_hold_whose_issue_moved_again_can_still_be_released(moved, stands):
    """The status is asked about first, then the priority: that hold is judged again and has lost nothing."""
    b = moved
    b.fake.person_edit(b.iid, priority=1)
    b.edit("--priority", "10")
    assert _release(b)["exit"] == 0
    _syncs(b)
    priority = ["person_edit priority local=10 linear=1"]
    assert b.held == priority
    b.fake.person_edit(b.iid, state="state-done")
    _syncs(b)
    step = _release(b, stands)
    assert step["exit"] == 2 and b.held == _asked("ready", "Done"), step
    steps = _syncs(b)
    assert b.held == _asked("ready", "Done") and b.sent("IssueUpdate") == [], steps
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert b.held == priority and (b.local[2], b.issue[2]) == (10, 1), steps
    step = _release(b, stands)
    assert step["exit"] == 0, step
    steps = _syncs(b)
    assert (b.state, b.held, b.issue[2]) == (lo.CONFIRMED, [], 4 if stands == "agent" else 1), steps
    assert b.fake.issues[b.iid]["state"] == "state-ready"


@pytest.mark.parametrize("lost", ["read_back", "record"])
def test_a_release_is_spent_once_linear_took_the_status(moved, lost):
    """The person moves the issue back to the released state before the board has seen its own write there."""
    b = moved
    assert _release(b)["exit"] == 0
    if lost == "read_back":
        up = _deaf(b)
    else:
        b.fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
    step = b.sync()
    assert b.state != lo.CONFIRMED and b.fake.issues[b.iid]["state"] == "state-ready", step
    if lost == "read_back":
        up()
    b.fake.person_edit(b.iid, state="state-blocked")
    steps = _syncs(b)
    assert b.fake.issues[b.iid]["state"] == "state-blocked" and len(b.sent("IssueUpdate")) == 1, steps
    if lost == "read_back":   # the record is whole: a person's move like any other
        assert b.held == ["status_request local=ready linear=Blocked"]
        return
    if b.held == ["readback_mismatch"]:   # a plain board holds the half-landed write itself: the move is named first
        assert _release(b)["exit"] == 2
    assert b.held == _asked("ready", "Blocked")
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps


def test_a_release_is_not_for_a_state_whose_name_ends_like_the_held_one(moved, monkeypatch):
    b, name = moved, "Waiting linear=Blocked"
    monkeypatch.setattr(linear_fake, "STATES", (*linear_fake.STATES, name))
    b.fake.person_edit(b.iid, state=f"state-{name.lower()}")
    _syncs(b)
    assert b.held == _asked("ready", name)
    b.fake.person_edit(b.iid, state="state-blocked")
    step = _release(b)
    assert step["exit"] == 2 and b.held == _asked("ready", "Blocked"), step


def test_comments_that_waited_do_not_keep_a_released_status_back(moved):
    """More of them than one batch takes, all older than the release; a large board writes none beside a bare record."""
    b = moved
    with kb.connect_closing() as conn:
        for n in range(lt.BATCH + 1):
            kb.add_comment(conn, b.card, "lane-a", f"alpha note {n}")
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps
    assert len(b.sent("CommentCreate")) == lt.BATCH + 1 + 2 * (b.name == "person_edits")   # there the hold and its end are said


def test_a_hold_that_names_another_state_is_not_said_again(moved):
    b = moved
    b.fake.person_edit(b.iid, state="state-done")
    steps = _syncs(b)
    assert b.held == _asked("ready", "Done"), steps
    assert len(b.fake.comments) == (1 if b.name == "person_edits" else 0)


def test_a_release_stands_beside_an_earlier_answer_to_the_same_move(moved):
    """``person_moves`` keeps the last entry it answered; the move the release is about has a later one."""
    b = moved
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text + (REAL if "real_text" not in text else "") + f'        person_moves: ["{PERSON}"]\n', encoding="utf-8")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO kanban_linear_out_move (card, entry, state) VALUES (?, 'synthetic-entry', 'Blocked')", (b.card,))
    assert _release(b)["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.fake.issues[b.iid]["state"]) == (lo.CONFIRMED, [], "state-ready"), steps


def test_a_hold_from_before_it_named_the_lost_record_is_named_first(moved):
    b, old = moved, "status_request local=ready linear=Blocked"
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE kanban_linear_out_conflict SET reason = ?", (old,))
    assert _release(b)["exit"] == 2 and b.held == _asked("ready", "Blocked")
    assert _release(b)["exit"] == 0 and b.held == []


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_status_hold_beside_a_whole_record_is_not_released(b, stands):
    b.fake.issues[b.iid]["attachments"].update(b.record)
    b.fake.person_edit(b.iid, state="state-done")
    _syncs(b)
    held = ["status_request local=ready linear=Done"]
    assert b.held == held
    step = _release(b, stands)
    assert step["exit"] == 2 and "linear_status_request" in step["stderr"] and b.held == held, step
    _syncs(b)
    assert b.held == held and b.fake.issues[b.iid]["state"] == "state-done" and b.sent("IssueUpdate") == []


def test_a_persons_move_beside_a_lost_record_is_taken_by_moving_the_card(b):
    b.fake.person_edit(b.iid, state="state-blocked")
    _change(b)
    _syncs(b)
    step = _release(b, "person")
    assert step["exit"] == 2 and "linear_status_request" in step["stderr"] and b.held == _asked("ready", "Blocked"), step
    _block(b)
    steps = _syncs(b)
    assert (b.state, b.held, b.sent("IssueUpdate")) == (lo.CONFIRMED, [], []), steps
    assert b.fake.issues[b.iid]["state"] == "state-blocked" and _record(b)["status"] == "blocked"


@pytest.mark.parametrize("priority", ["10", "75"], ids=["differs", "same"])
@pytest.mark.parametrize("seen", ["later_page", "foreign"])
def test_no_record_is_written_over_one_that_may_be_there(b, seen, priority):
    attachments = b.fake.issues[b.iid]["attachments"]
    if seen == "later_page":
        attachments.update(b.record)
        b.fake.later_page = True
    else:   # another board's
        url = f"{lt.URL_ROOT}synthetic-other/t_00000009"
        attachments[url] = {**next(iter(b.record.values())), "url": url}
    before = dict(attachments)
    b.edit("--priority", priority)
    _change(b)
    steps = _syncs(b)
    assert b.sent("AttachmentCreate") == b.sent("IssueUpdate") == [] and attachments == before, steps
    assert (b.state, b.held) == (lo.PENDING, [])
    if seen == "later_page":
        b.fake.later_page = False   # the record is seen again: the ordinary rule
        steps = _syncs(b)
        assert (b.state, b.held, b.issue[2]) == (lo.CONFIRMED, [], 4 if priority == "10" else 2), steps


def test_a_listed_persons_move_is_not_applied_when_the_board_may_have_moved_too(b):
    """The new record must not say that Linear was ever sent the board's status: it was not, and the lost one is gone."""
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text + (REAL if "real_text" not in text else "") + f'        person_moves: ["{PERSON}"]\n', encoding="utf-8")
    b.edit("--priority", "10")
    _block(b)
    b.fake.person_edit(b.iid, priority=1, state="state-done")
    steps = _syncs(b)
    assert b.rows("SELECT status FROM tasks WHERE id = ?", b.card) == [("blocked",)], steps
    assert b.held == _asked("blocked", "Done") and b.fake.issues[b.iid]["state"] == "state-done"
    b.fake.person_edit(b.iid, state="state-blocked")   # agreed: the priority is judged, and the record is whole again
    _syncs(b)
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    steps = _syncs(b)
    assert (b.state, b.held, b.issue[2]) == (lo.CONFIRMED, [], 4), steps
    b.fake.person_edit(b.iid, state="state-ready")
    steps = _syncs(b)
    assert b.rows("SELECT status FROM tasks WHERE id = ?", b.card) == [("ready",)] and b.held == [], steps


@pytest.mark.parametrize("card_too", [True, False], ids=["with_the_card", "alone"])
def test_a_link_writes_no_record_over_one_that_may_be_there(b, card_too):
    parent = _id(b.run("create", "bravo card", "--assignee", "lane-a", "--json"))
    assert b.sync()["exit"] == 0
    attachments = b.fake.issues[b.iid]["attachments"]
    attachments.update(b.record)
    before, b.fake.later_page = dict(attachments), True
    if card_too:
        _change(b)
    assert b.run("link", parent, b.card)["exit"] == 0
    steps = _syncs(b)
    assert attachments == before, steps
    b.fake.later_page = False   # the record is seen again: the link joins it
    steps = _syncs(b)
    (record,) = attachments.values()
    assert list(record["metadata"]["links"]) == [f"{parent}>{b.card}"] and record["metadata"]["card"], steps
    assert steps[-1]["exit"] == 0 and b.held == []


def test_a_link_of_the_same_batch_is_not_the_cards_record(b):
    """The link is older, so its record is there when the card is sent: it says nothing of the status."""
    parent = _id(b.run("create", "bravo card", "--assignee", "lane-a", "--json"))
    assert b.sync()["exit"] == 0
    assert b.fake.issues[b.iid]["attachments"] == {}
    b.fake.person_edit(b.iid, state="state-done")
    with kb.connect_closing() as conn:
        kb.link_tasks(conn, parent, b.card, kind="derived-from")
    _block(b)
    steps = _syncs(b)
    assert b.fake.issues[b.iid]["state"] == "state-done" and b.sent("IssueUpdate") == [], steps
    assert b.held == _asked("blocked", "Done"), steps
    b.fake.person_edit(b.iid, state="state-blocked")
    steps = _syncs(b)
    assert (b.state, b.held, b.sent("IssueUpdate")) == (lo.CONFIRMED, [], []), steps
    (record,) = b.fake.issues[b.iid]["attachments"].values()
    assert list(record["metadata"]["links"]) == [f"{parent}>{b.card}"] and _record(b)["status"] == "blocked"


def _linked_alone(b):
    """A sync that sends only a link leaves an attachment that names no card; a large board's link waits for the card's record."""
    parent = _id(b.run("create", "bravo card", "--assignee", "lane-a", "--json"))
    assert b.sync()["exit"] == 0
    with kb.connect_closing() as conn:
        kb.link_tasks(conn, parent, b.card, kind="derived-from")
    steps = _syncs(b)
    left = [(list(a["metadata"]["links"]), "card" in a["metadata"]) for a in b.fake.issues[b.iid]["attachments"].values()]
    assert left == ([] if b.name == "large" else [([f"{parent}>{b.card}"], False)]), steps
    return f"{parent}>{b.card}"


@pytest.mark.parametrize("mover", ["board", "person", "both"])
def test_a_link_of_an_earlier_sync_is_not_the_cards_record(b, mover):
    """Prism 472822e82a9c."""
    link = _linked_alone(b)
    if mover != "board":
        b.fake.person_edit(b.iid, state="state-done")
    if mover != "person":
        _block(b)
    ours, theirs = "ready" if mover == "person" else "blocked", "Ready" if mover == "board" else "Done"
    _change(b)
    steps = _syncs(b)
    assert b.fake.issues[b.iid]["state"] == f"state-{theirs.lower()}" and b.sent("IssueUpdate") == [], steps
    assert b.state == lo.CONFLICT and b.held[0].startswith(f"status_request local={ours} linear={theirs}"), steps
    held = b.held
    if b.name != "large":   # there the hold is of a record that says the first one was lost, and has a release
        written = len(b.sent("AttachmentCreate"))
        assert _release(b)["exit"] == 2 and b.held == held and len(b.sent("AttachmentCreate")) == written
    b.fake.person_edit(b.iid, state=f"state-{ours}")
    steps = _syncs(b)
    assert (b.state, b.held, b.sent("IssueUpdate")) == (lo.CONFIRMED, [], []), steps
    (record,) = b.fake.issues[b.iid]["attachments"].values()
    assert list(record["metadata"]["links"]) == [link] and _record(b)["status"] == ours


def test_a_move_between_the_check_and_the_send_is_not_written_over_beside_a_link_alone(b):
    """The flush looked while both sides agreed. What the send itself reads has no record of ours, so it sends no status."""
    _linked_alone(b)
    _block(b)
    b.fake.person_edit(b.iid, state="state-blocked")
    b.edit("--priority", "10")
    collect = lt.LinearTransport._collect_revisions

    def moved_first(self, revs):
        if self._pre is not None and self._pre["issue"].get(b.iid):
            b.fake.person_edit(b.iid, state="state-done")
            self._pre["issue"][b.iid]["state"] = {"name": "Done"}
        return collect(self, revs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lt.LinearTransport, "_collect_revisions", moved_first)
        step = b.sync()
    assert b.fake.issues[b.iid]["state"] == "state-done" and b.sent("IssueUpdate") == [], step
    steps = _syncs(b)
    assert b.held == _asked("blocked", "Done") and b.fake.issues[b.iid]["state"] == "state-done", steps


def test_a_persons_priority_is_imported_when_the_boards_did_not_move(b):
    b.fake.person_edit(b.iid, priority=1)
    _change(b)
    steps = _syncs(b)
    assert (b.local[2], b.issue[2], b.state, b.held) == (90, 1, lo.CONFIRMED, []), steps
    assert b.sent("IssueUpdate") == []


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "never"])
def test_a_persons_priority_stands_when_the_read_back_of_the_new_record_is_lost(b, confirmed):
    """Never confirmed, the board has nothing to tell a person's priority by once its record is there: none is written."""
    if not confirmed:
        _change(b, "DELETE FROM kanban_linear_out_text")
    b.fake.person_edit(b.iid, priority=1)
    b.edit("--priority", "10")
    up = _deaf(b)
    assert b.sync()["exit"] == 3 and b.state == lo.PENDING
    up()
    steps = _syncs(b)
    assert b.issue[2] == 1 and b.sent("IssueUpdate") == [], steps
    assert b.held == (["person_edit priority local=10 linear=1"] if confirmed else [])
