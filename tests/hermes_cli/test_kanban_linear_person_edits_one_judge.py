"""t_9ff7880c: on a ``person_edits`` board ``kanban_linear_person.judge`` makes, keeps and ends every hold for a text, whoever
finds it (the poll, a flush before or after its send), and a release drops no text it was not asked about. The states an
independent read found. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.linear_fake import PERSON, FakeLinear
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE, VALUE
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _native_board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, KEY, LONG, OLD, Board, lift
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@pytest.fixture(params=[False, True], ids=["plain", "real_text"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch, real=request.param)


def _block(b):
    with contextlib.closing(kb.connect()) as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")


# --- a release leaves what it was not asked about -----------------------------------------------------------------------

@pytest.mark.parametrize("stands", ["person", "agent"])
def test_a_text_both_changed_since_the_hold_is_left_to_its_own(b, stands):
    """The hold names the title. By the release both have a description of their own too: neither is dropped."""
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, description="bravo step")
    b.run("linear-release", b.card, "--stands", stands)
    assert b.sync()["exit"] == 3 and (b.local[1], b.issue[1]) == ("alpha step", "bravo step")
    assert b.held == ["person_edit body"] and b.local[0] == (HUMAN if stands == "person" else AGENT)


# --- a hold ends when there is nothing left to ask ----------------------------------------------------------------------

@pytest.mark.parametrize("field,mine,theirs", [("title", AGENT, HUMAN), ("description", "alpha step", "bravo step")])
@pytest.mark.parametrize("who", ["person", "agent"])
def test_a_collision_ends_when_both_have_the_same_text(b, field, mine, theirs, who):
    option, at = {"title": ("--title", 0), "description": ("--body", 1)}[field]
    b.edit(option, mine)
    b.fake.person_edit(b.iid, **{field: theirs})
    assert b.sync()["exit"] == 3 and len(b.held) == 1
    if who == "person":
        b.fake.person_edit(b.iid, **{field: mine})
    else:
        b.edit(option, theirs)
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and len(b.said()) == 1
    assert b.local[at] == b.issue[at] == (mine if who == "person" else theirs)
    assert b.run("claim", b.card)["exit"] == 0


def test_a_collision_stays_when_the_person_only_undoes_their_edit(b):
    """Linear has the older text again, the agent's is unsent: they are not the same, and only a release says which stands."""
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, title=OLD)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and (b.local[0], b.issue[0]) == (AGENT, OLD)


def test_a_read_that_lagged_behind_our_send_ends_its_hold(b):
    b.edit("--title", AGENT)
    before, write, read = b.fake._node(b.fake.issues[b.iid]), b.fake._write_batch, b.fake._Issue

    def then_stale(query, v):
        b.monkeypatch.setattr(b.fake, "_Issue", lambda v: ({"issue": before}, None))
        return write(query, v)
    b.monkeypatch.setattr(b.fake, "_write_batch", then_stale)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_Issue", read)
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[0] == b.issue[0] == AGENT and b.state == lo.CONFIRMED


def test_an_untaken_hold_stays_until_the_correction_when_the_agents_text_may_not_leave_either(b):
    """Prism 0579d1e0fdf1. The person can still correct theirs; from then on it is the board's own text that each sync names."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", LINE if b.real else "Quarterly plan for Dana")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 3 and b.held == [] and ":body" in step["stdout"] and b.local[0] == HUMAN, step


# --- who wrote first does not matter ------------------------------------------------------------------------------------

@pytest.mark.parametrize("first", ["person", "agent"])
def test_a_refused_text_is_held_only_when_the_board_does_not_have_it_too(tmp_path, monkeypatch, all_assignees_spawnable, first):
    b = Board(tmp_path, monkeypatch, real=True)
    if first == "agent":
        b.edit("--body", LINE)
    b.fake.person_edit(b.iid, description=LINE)
    b.sync()
    b.edit("--title", AGENT)
    for _ in range(2):
        step, held = b.sync(), first == "person"
        assert step["exit"] == 3 and b.held == ["person_edit body untaken"] * held and len(b.said()) == held, step
        assert held or ":body" in step["stdout"], step
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (AGENT, "bravo step")
    assert VALUE not in b.fake.sent_text()


def test_a_long_title_that_becomes_an_origin_line_is_the_same_hold(b):
    """What the poll finds and what a flush finds are one hold: the fields change, the comment is said once for each."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, description="origin: bravo")
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 2
    assert b.local[1] == "alpha step" and b.issue[1] == "origin: bravo"


def test_a_move_beside_a_recorded_collision_does_not_end_it(tmp_path, monkeypatch, all_assignees_spawnable):
    """The hold is the only record that Linear's older title is the person's exact undo of ours: without it ours would go
    over theirs once the move is answered. It is said once."""
    b = Board(tmp_path, monkeypatch, real=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.fake.person_edit(b.iid, title=OLD, state="state-blocked")
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 1
        assert (b.local[0], b.issue[0]) == (AGENT, OLD)


@pytest.mark.parametrize("text", ["origin: vendor notes\n\nbravo step", "x" * 50001], ids=["origin", "oversize"])
@pytest.mark.parametrize("waits", [False, True], ids=["nothing_unsent", "agent_unsent"])
def test_a_refused_description_on_an_issue_a_person_created_is_held_until_it_is_corrected(tmp_path, monkeypatch,
                                                                                         all_assignees_spawnable, text, waits):
    lift(monkeypatch)
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _native_board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n' + KEY)
    _native(fake, title=OLD, description="alpha note")
    assert cli("linear-sync")["exit"] == 0
    with kb.connect_closing() as conn:
        card = _candidate(conn)
    assert cli("assign", card, "lane-a")["exit"] == 0
    assert cli("triage-resolve", card, "--to", "todo", "--reason", "alpha bravo")["exit"] == cli("linear-sync")["exit"] == 0

    def seen():
        with kb.connect_closing() as conn:
            held = [r[0] for r in conn.execute("SELECT reason FROM kanban_linear_out_conflict")]
            return held, kb.get_task(conn, card).title, "bravo step" in kb.get_task(conn, card).body
    if waits:
        assert cli("edit", card, "--title", AGENT)["exit"] == 0
    title, there = seen()[1], AGENT if waits else OLD
    fake.person_edit(NATIVE, description=text)
    for _ in range(2):
        assert cli("linear-sync")["exit"] == 3 and seen() == (["person_edit body untaken"], title, False)
        assert "linear_conflict" in cli("claim", card)["stderr"]
    fake.person_edit(NATIVE, description="bravo step")
    for _ in range(2):
        step = cli("linear-sync")
    assert step["exit"] == 0 and seen() == ([], title, True), step
    assert fake.issues[NATIVE]["title"] == there and cli("claim", card)["exit"] == 0


