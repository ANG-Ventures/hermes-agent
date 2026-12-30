"""t_e4efc0bc: a card's own issue loses our record while its priority and the board's differ. The card is held under a name that
``linear-release`` ends; it was pending for good (``unconfirmed_create_differs``). For an issue a person created the same is in
``test_kanban_linear_native_priority``. Offline: the recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli import test_kanban_linear_person_edits as cards
from tests.hermes_cli.test_kanban_linear_native_priority import BOARDS, Linear
from tests.hermes_cli.test_kanban_linear_person_edits import Board
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SEND = "        send: deferred\n"   # ``Board`` writes it too
LOCAL = {1: 90, 2: 70}             # the local priority of an imported bucket


class Answers(Linear):
    """Each issue mutation answers with what a large board asks for: that reply is its receipt."""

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
    board.fake.issues[board.iid]["attachments"].clear()
    return board


def _syncs(b):
    return [b.sync() for _ in range(3)]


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


def test_a_status_that_moved_too_goes_out_without_the_priority(b):
    if b.name == "large":
        pytest.skip("a large board sends no status over an issue without our record")
    b.fake.person_edit(b.iid, priority=1)
    b.edit("--priority", "10")
    with kb.connect_closing() as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")
    steps = _syncs(b)
    assert b.held == ["person_edit priority local=10 linear=1"], steps
    assert b.fake.issues[b.iid]["state"] == "state-blocked" and b.issue[2] == 1
    assert ["priority" in v["input"] for v in b.sent("IssueUpdate")] == [False]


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
