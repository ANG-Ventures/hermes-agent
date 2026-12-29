"""t_21eb1b89: a card created without a description has only the board's ``origin:`` line, with no line end. The first
description a person writes in Linear must come under that line, not into it: else the board's own text is empty and goes
over theirs. Boards without ``person_edits``. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_mask as km, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_secret_release as release_tests
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_masked_texts import BODY as SECRET_BODY, RewritingRecovery, SENT
from tests.hermes_cli.test_kanban_linear_person_edits_alone import _native_card
from tests.hermes_cli.test_kanban_linear_transport import _rid
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
board = release_tests.board   # fixture: a ``real_text`` board, not yet enrolled

CHECKPOINT, DEFERRED, MASKS = ("recovery_checkpoint: true",), ("send: deferred",), ("withheld_texts: true", "masked_texts: true")
BOARDS = {
    "real_text": (),
    "live": CHECKPOINT,                                            # the keys the live boards have
    "deferred": DEFERRED,
    "masked": (*CHECKPOINT, *DEFERRED, *MASKS),
    **{profile: (*CHECKPOINT, *DEFERRED, f"enrollment_profile: {profile}") for profile in ("large", "compact", "split")},
    "split_masked": (*CHECKPOINT, *DEFERRED, *MASKS, "enrollment_profile: split"),
}


class Card:
    """One card created without ``--body``, confirmed in Linear with an empty description."""

    def __init__(self, fake, keys):
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + "".join(f"        {key}\n" for key in keys))
        self.fake = fake
        self.id = _id(self.run("create", "alpha card", "--json"))
        self.sync()
        with contextlib.closing(kb.connect()) as conn:
            self.iid = _rid(conn, "card", self.id)
        self.line = self.body
        assert self.line.startswith("origin: ") and "\n" not in self.line and self.linear == ("alpha card", "")

    def run(self, *argv):
        lt._MEMO.clear()   # a verb or a sync is a new process
        return cli(*argv)

    def sync(self, code=0):
        step = self.run("linear-sync")
        assert step["exit"] == code, step

    def edit(self, *argv):
        assert self.run("edit", self.id, *argv)["exit"] == 0
        self.sync()

    @property
    def body(self):
        with contextlib.closing(kb.connect()) as conn:
            return kb.get_task(conn, self.id).body

    @property
    def linear(self):
        return self.fake.issues[self.iid]["title"], self.fake.issues[self.iid]["description"]

    @property
    def held(self):
        with contextlib.closing(kb.connect()) as conn:
            return [r[0] for r in conn.execute("SELECT reason FROM kanban_linear_out_conflict")]


@pytest.fixture
def card(request, monkeypatch):
    monkeypatch.setattr(release_tests, "RecoveryLinear", RewritingRecovery)
    return Card(request.getfixturevalue("board"), BOARDS[request.param])


every_board = pytest.mark.parametrize("card", BOARDS, indirect=True)


@every_board
def test_a_persons_first_description_survives_the_next_board_edits(card):
    card.fake.person_edit(card.iid, description="bravo step\n\nsecond line")
    under = f"{card.line}\n\n", "bravo step\n\nsecond line"
    for _ in range(3):
        card.sync()
        assert card.linear == ("alpha card", under[1]) and lo.split_body(card.body) == under and card.held == []
    card.edit("--title", "alpha card two")
    assert card.linear == ("alpha card two", under[1]) and lo.split_body(card.body) == under
    card.edit("--body", card.body + "\nalpha step")
    assert card.linear == ("alpha card two", under[1] + "\nalpha step")
    assert lo.split_body(card.body) == (under[0], under[1] + "\nalpha step")
    card.fake.person_edit(card.iid, description="")                # and a person may take it off again
    card.sync()
    assert card.linear[1] == "" == lo.split_body(card.body)[1] and card.held == []


@every_board
def test_a_release_for_the_person_puts_their_first_description_under_the_line(card):
    card.fake.person_edit(card.iid, description="bravo step")
    assert card.run("edit", card.id, "--title", "alpha card two")["exit"] in (0, 3)   # 3: this board sends at once
    card.sync(3)
    assert len(card.held) == 1 and card.body == card.line and card.linear[1] == "bravo step"
    step = card.run("linear-release", card.id, "--stands", "person")
    assert step["exit"] == 0, step
    for _ in range(2):
        card.sync()
        assert card.linear[1] == "bravo step" and lo.split_body(card.body) == (f"{card.line}\n\n", "bravo step")
    card.edit("--title", "alpha card three")
    assert card.linear == ("alpha card three", "bravo step") and card.held == []


@pytest.mark.parametrize("card", ["masked", "split_masked"], indirect=True)
def test_a_masked_description_under_the_line_comes_back_whole(card):
    """The mask records are kept for Linear's text, so they must see the same text with and without the blank line."""
    card.edit("--body", f"{card.line}\n\n{SECRET_BODY}")
    assert card.linear[1] == SENT and km.MARK in SENT
    card.fake.person_edit(card.iid, description=SENT.replace("Fix the", "Check the"))
    card.sync()
    assert card.body == f"{card.line}\n\n{SECRET_BODY.replace('Fix the', 'Check the')}" and card.held == []


@every_board
def test_a_header_that_ends_its_line_gets_nothing_more(card):
    card.edit("--body", f"{card.line}\n")
    card.fake.person_edit(card.iid, description="bravo step")
    card.sync()
    assert card.body == f"{card.line}\nbravo step" and card.linear[1] == "bravo step" and card.held == []


def test_on_an_issue_a_person_created_it_goes_under_the_line_too(tmp_path, monkeypatch, all_assignees_spawnable):
    """Such a card has no line of the kernel's; here an agent left one and nothing else."""
    b = _native_card(tmp_path, monkeypatch, on=False)
    b.edit("--body", "origin: alpha")
    assert b.sync()["exit"] == 0 and b.issue[1] == ""
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0
    b.edit("--title", "alpha card two")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == ("alpha card two", "bravo step")
    assert b.rows("SELECT body FROM tasks WHERE id = ?", b.card) == [("origin: alpha\n\nbravo step",)]
