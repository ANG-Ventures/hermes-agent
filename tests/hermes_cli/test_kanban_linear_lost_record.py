"""t_e4efc0bc: a card's own issue loses our record while its priority and the board's differ. The card is held under a name that
``linear-release`` ends; it was pending for good (``unconfirmed_create_differs``). For an issue a person created the same is in
``test_kanban_linear_native_priority``. Offline: the recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_person_edits as cards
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
    assert b.held == [f"status_request local={ours} linear={theirs}"], steps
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
    assert b.held == ["status_request local=blocked linear=Ready"] and b.issue[2] == 1, steps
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
    assert (b.state, b.held) == (lo.CONFLICT, [f"status_request local={ours} linear={theirs}"]), steps
    assert b.fake.issues[b.iid]["state"] == f"state-{theirs.lower()}" and b.sent("IssueUpdate") == []
    if agree == "linear":
        b.fake.person_edit(b.iid, state=f"state-{ours}")
    elif mover == "person":
        _block(b)
    else:
        with kb.connect_closing() as conn:
            assert kb.unblock_task(conn, b.card)
    steps = _syncs(b)
    assert (b.state, b.held, b.sent("IssueUpdate")) == (lo.CONFIRMED, [], []), steps
    (record,) = b.fake.issues[b.iid]["attachments"].values()   # whole again
    assert (record["metadata"]["card"]["status"], record["metadata"]["card"]["priority"]) == (
        ours if agree == "linear" else theirs.lower(), 75)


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
    assert b.held == ["status_request local=blocked linear=Done"] and b.fake.issues[b.iid]["state"] == "state-done"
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
