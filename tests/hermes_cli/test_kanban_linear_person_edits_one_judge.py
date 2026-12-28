"""t_9ff7880c: on a ``person_edits`` board ``kanban_linear_person.judge`` makes, keeps and ends every hold for a text, whoever
finds it (the poll, a flush before or after its send), and a release drops no text it was not asked about. The states an
independent read found. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_mask as km, kanban_linear_out as lo
from tests.hermes_cli.linear_fake import PERSON, FakeLinear
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE, VALUE
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _native_board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_person_edits import ABOVE, AGENT, HUMAN, KEY, LONG, OLD, Board, _masked
from tests.hermes_cli.test_kanban_linear_person_edits_ends import _open_receipt
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@pytest.fixture(params=[False, True], ids=["plain", "split"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch, split=request.param)


def _block(b):
    with contextlib.closing(kb.connect()) as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")


# --- a release leaves what it was not asked about -----------------------------------------------------------------------

@pytest.mark.parametrize("waits", [False, True], ids=["nothing_unsent", "agent_unsent"])
@pytest.mark.parametrize("text", ["bravo step", "origin: bravo"], ids=["mark_gone", "origin_line"])
def test_an_agent_release_of_the_description_keeps_the_persons_title(tmp_path, monkeypatch, all_assignees_spawnable, text,
                                                                      waits):
    b = _masked(tmp_path, monkeypatch)
    body = b.local[1]
    if waits:
        b.edit("--priority", "10")
    b.fake.person_edit(b.iid, description=text)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    b.fake.person_edit(b.iid, title=HUMAN)
    b.sync()
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[0] == b.issue[0] == HUMAN and b.local[1] == body and km.MARK in b.issue[1]
    assert b.held == [] and b.state == lo.CONFIRMED and VALUE not in b.fake.sent_text()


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


@pytest.mark.parametrize("change", [lambda m: m, lambda m: m.replace("secret)", "Secret)"),
                                    lambda m: m.replace("(the", "( the"), lambda m: m[:-1], str.upper],
                         ids=["exact", "case", "space", "cut", "upper"])
def test_an_edited_mark_the_agent_copied_is_no_text_in_full(tmp_path, monkeypatch, all_assignees_spawnable, change):
    """Exact, the release puts back what it hides. Edited, that cannot be told: the release is refused, and changes nothing."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    shown = b.issue[1].replace("Fix the", "Check the").replace(km.MARK, change(km.MARK))
    b.fake.person_edit(b.iid, description=shown)
    b.edit("--body", shown)
    step = b.run("linear-release", b.card, "--stands", "person")
    if shown.endswith(km.MARK):
        assert step["exit"] == 0 and b.local[:2] == (HUMAN, ABOVE), step
    else:
        assert step["exit"] == 2 and "the mark" in step["stderr"] and b.local[:2] == (AGENT, shown), step
        assert b.held == ["person_edit title"]
    assert VALUE not in b.fake.sent_text()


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


def test_a_mark_put_back_exactly_ends_the_hold_the_poll_made(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    shown, body = b.issue[1], b.local[1]
    b.fake.person_edit(b.iid, description="bravo step")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, description=shown)
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[1] == body and b.state == lo.CONFIRMED
    assert b.run("claim", b.card)["exit"] == 0


@pytest.mark.parametrize("more", [(), ("--title", AGENT)], ids=["nothing_unsent", "title_unsent"])
def test_a_description_both_have_after_a_sync_forgets_its_old_mark(tmp_path, monkeypatch, all_assignees_spawnable, more):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--body", "agent draft")
    b.fake.person_edit(b.iid, description=LINE)
    assert b.sync()["exit"] == 3 and b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    b.edit(*more, "--body", LINE)
    b.sync()
    for text in ("bravo step", "bravo step two"):
        b.fake.person_edit(b.iid, description=text)
        assert b.sync()["exit"] == 0 and b.held == [] and b.local[1] == b.issue[1] == text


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


def test_an_untaken_hold_ends_when_the_agents_text_may_not_leave_either(b):
    """Prism 0579d1e0fdf1: no correction in Linear helps then, as when the same edits came before the first sync."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    for _ in range(2):
        assert ":body" in b.sync()["stdout"] and b.held == []


@pytest.mark.parametrize("before", ["untaken", "edited", "unedited"])
def test_a_status_aligned_over_a_split_receipt_is_no_text_hold(tmp_path, monkeypatch, all_assignees_spawnable, before):
    """Prism 3ebd535e5fe1."""
    b = Board(tmp_path, monkeypatch, split=True)
    _open_receipt(b)
    if before != "unedited":
        b.edit("--body", "alpha step")
    if before == "untaken":
        b.fake.person_edit(b.iid, title=LONG)
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, state="state-blocked")
    assert b.sync()["exit"] == 3 and b.held == ["status_request local=ready linear=Blocked"]
    _block(b)
    b.sync()
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED


# --- who wrote first does not matter ------------------------------------------------------------------------------------

@pytest.mark.parametrize("first", ["person", "agent"])
def test_a_refused_text_both_have_is_held_whoever_wrote_it_first(tmp_path, monkeypatch, all_assignees_spawnable, first):
    b = Board(tmp_path, monkeypatch, split=True)
    if first == "agent":
        b.edit("--body", LINE)
    b.fake.person_edit(b.iid, description=LINE)
    b.sync()
    b.edit("--title", AGENT)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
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


def test_a_priority_beside_a_text_the_board_cannot_take_goes_into_the_card_at_once(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG, priority=4)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and b.local == (OLD, "alpha step", 10)


def test_a_move_beside_a_recorded_collision_does_not_end_it(tmp_path, monkeypatch, all_assignees_spawnable):
    """The hold is the only record that Linear's older title is the person's exact undo of ours: without it ours would go
    over theirs once the move is answered. It is said once."""
    b = Board(tmp_path, monkeypatch, split=True)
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


@pytest.mark.parametrize("text,old", [("origin: bravo", lo.ORIGIN_LINE), ("bravo step", km.CHANGED)], ids=["origin", "mark"])
def test_a_hold_from_before_the_key_was_on_is_judged_like_any_other(tmp_path, monkeypatch, all_assignees_spawnable, text, old):
    b = _masked(tmp_path, monkeypatch)
    shown = b.issue[1]
    b.switch(False)
    b.fake.person_edit(b.iid, description=text)
    assert b.sync()["exit"] == 3 and b.held == [old]
    b.switch(True)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, description=shown)
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED
