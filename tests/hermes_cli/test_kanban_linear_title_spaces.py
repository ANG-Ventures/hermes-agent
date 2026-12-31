"""t_a56ff25e: a card whose title has two spaces in a row confirms in Linear, which stores one.

2026-12-31: such a card on the default board stayed ``readback_absent`` for six hours, and all its claims were refused. Its
issue was there; our record had the title as sent, the issue the title as stored. Real SQLite, real verbs, the GraphQL fake.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_own_write_lag import LARGE, Lagging
from tests.hermes_cli.test_kanban_linear_person_edits import HUMAN, Board

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SPACED, STORED = "walk missing  state error", "walk missing state error"
BOARDS = {"small": {}, "large": {"extra": LARGE}, "split": {"split": True}}


@pytest.fixture(params=BOARDS)
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    board = Board(tmp_path, monkeypatch, real=True, on=False, **BOARDS[request.param])
    Lagging(board.fake, monkeypatch)   # for its full write replies: a large board then keeps the receipt of its issue write
    return board


def test_a_title_with_two_spaces_confirms_and_stays_as_the_agent_wrote_it(b):
    b.edit("--title", SPACED)
    step = b.sync()
    assert step["exit"] == 0 and (b.state, b.held) == (lo.CONFIRMED, []), step
    assert (b.local[0], b.issue[0]) == (SPACED, STORED)
    n = len(b.sent("IssueUpdate"))
    assert b.sync()["exit"] == 0 and len(b.sent("IssueUpdate")) == n and b.local[0] == SPACED
    b.edit("--title", "another  title")   # Linear's stored form of the old one is no person's edit
    assert b.sync()["exit"] == 0 and (b.state, b.held, b.issue[0]) == (lo.CONFIRMED, [], "another title")
    assert b.run("claim", b.card)["exit"] == 0


@pytest.mark.parametrize("b", ["large", "split"], indirect=True)   # a small board holds the card instead
def test_a_new_card_left_pending_by_the_old_record_confirms(b):
    """The live card: its create landed, and nothing of it was ever confirmed."""
    with b.monkeypatch.context() as m:
        m.setattr(lo, "title_form", lambda title: title)
        b.card = _id(b.run("create", SPACED, "--body", "beta note", "--assignee", "lane-a", "--json"))
        assert b.sync()["exit"] == 3 and (b.state, b.held) == (lo.PENDING, [])
    step = b.sync()
    assert step["exit"] == 0 and (b.state, b.held) == (lo.CONFIRMED, []), step


def test_a_persons_title_over_it_is_still_theirs(b):
    b.edit("--title", SPACED)
    assert b.sync()["exit"] == 0
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.local[0] == b.issue[0] == HUMAN


def test_a_persons_edit_of_another_field_keeps_the_title_as_written(b):
    b.edit("--title", SPACED)
    assert b.sync()["exit"] == 0
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0 and (b.state, b.held) == (lo.CONFIRMED, [])
    assert b.local[:2] == (SPACED, "bravo step") and b.issue[0] == STORED


def test_a_line_break_is_kept_so_egress_still_sees_the_line_start():
    assert lo.title_form("rotate\npassword=x  y") == "rotate\npassword=x y"
