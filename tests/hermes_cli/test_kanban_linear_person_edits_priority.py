"""t_f96b8f73: ``person_edits`` covers the title and the description. Priority goes as on a board without the switch: the poll
imports a person's, a collision and an unconfirmed send are held until a release, and it waits while a text is held. Real verbs
against the recorded GraphQL fake; made-up text, no network. An issue a person created cannot be on such a board
(``test_kanban_linear_person_edits_alone``)."""
from __future__ import annotations

import contextlib
import json
import random
import re
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, OLD, Board, _new_card_unread
from tests.hermes_cli.test_kanban_linear_person_edits_alone import _drop
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
OFF_AND_ON = pytest.mark.parametrize("on", [False, True], ids=["off", "on"])


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch)


def _release(b, stands):
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0


def _crossed(b, **edit):
    """A person's ``edit`` comes between the next send and its read-back. Returns what ends that."""
    write = b.fake._write_batch

    def up():
        b.monkeypatch.setattr(b.fake, "_write_batch", write)

    def then_person(query, v):
        up()
        reply = write(query, v)
        b.fake.person_edit(b.iid, **edit)
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_person)
    return up


def _down(b, landed=False):
    """No write reaches Linear, or (``landed``) one does and nothing of it is heard. Returns what ends that."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(*args):
        raise OSError("synthetic outage")

    def down(query, v):
        if landed:
            write(query, v)
            b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        lost()

    def up():
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.monkeypatch.setattr(b.fake, "_write_batch", down)
    return up


# --- the one rule -----------------------------------------------------------------------------------------------------

def _seen(b, step):
    """Everything a sync or a release left, without the ids that are random and without what a hold's comments cost. Only with
    the switch a person release asks who the person was and writes an event (``test_kanban_linear_person_edits_said``)."""
    asked = [op for op in b.fake.http[b.start:] if op not in ("Issue", "CommentCreate", "IssueEditors")]
    seen = [step["exit"], step["stdout"], step["stderr"], b.local, b.issue, b.fake.issues[b.iid], b.held, b.state, asked,
            b.rows("SELECT hash, sent_hash FROM kanban_linear_out_text WHERE field = 'priority'"),
            [row[1:] for row in b.rows("SELECT id, kind, payload, actor_profile FROM task_events WHERE kind = 'reprioritized' "
                                       "AND actor_profile LIKE 'linear:%' ORDER BY id") if row[0] not in b.released]]
    text = json.dumps(seen, default=str, sort_keys=True).replace(b.card, "CARD")
    return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}|enrollment [0-9a-f]{32}|quota: \d+|\d{4}-\d\d-\d\dT[\d:.]+Z?", "X", text)


def _walk(b, seed, rounds=10):
    """Both sides change the priority, sends fail in every way, our record is lost, and holds are released."""
    rng, log = random.Random(seed), []
    b.start, b.released, events = len(b.fake.http), set(), "SELECT id FROM task_events"
    for _ in range(rounds):
        op = rng.choice(("mine", "theirs", "both", "down", "landed", "unread", "dropped", "record_lost", "crossed", "release"))
        if op not in ("theirs", "release"):
            b.edit("--priority", str(rng.choice((0, 10, 40, 50, 70, 75, 90, 95))))
        if op in ("theirs", "both") or op in ("down", "unread", "record_lost") and rng.random() < 0.4:
            b.fake.person_edit(b.iid, priority=rng.randrange(5))
        if op == "record_lost":
            b.fake.issues[b.iid]["attachments"].clear()
        up = {"down": _down, "landed": lambda b: _down(b, landed=True), "unread": _deaf, "crossed": lambda b: _crossed(
            b, priority=rng.randrange(5)), "dropped": lambda b: _drop(b, "_IssueUpdate", "_AttachmentCreate")}.get(op)
        up = up(b) if up else lambda: None
        release = op == "release" or b.held and rng.random() < 0.3
        before = set(b.rows(events))
        step = b.run("linear-release", b.card, "--stands", rng.choice(("person", "agent"))) if release else b.sync()
        b.released |= {n for n, in set(b.rows(events)) - before} if release else set()
        log.append((op, _seen(b, step)))
        up()
    return log


@pytest.mark.parametrize("seed", [20, 22, 28])
def test_a_priority_goes_as_on_a_board_without_the_switch(tmp_path, monkeypatch, all_assignees_spawnable, seed):
    logs = []
    for on in (False, True):
        with monkeypatch.context() as m:
            (home := tmp_path / str(on)).mkdir()
            logs.append(_walk(Board(home, m, on=on), seed))
    for n, (off, on) in enumerate(zip(*logs, strict=True)):
        assert on == off, [op for op, _ in logs[0][:n + 1]]
    assert all(any(hold in seen for _, seen in logs[0]) for hold in ("person_edit priority", person.MISMATCH))


def test_a_priority_only_the_person_changed_is_imported(b):
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and (b.local[2], b.issue[2]) == (90, 1)
    assert b.events("reprioritized")[-1] == ({"priority": 90}, f"linear:{PERSON}")
    b.edit("--title", AGENT)                                       # beside an edit of the agent's: by the poll after its send
    b.fake.person_edit(b.iid, priority=3)
    for local in (90, 40):
        assert b.sync()["exit"] == 0 and b.local == (AGENT, "alpha note", local) and b.issue == (AGENT, "alpha note", 3)


@pytest.mark.parametrize("stands,both", [("person", (90, 1)), ("agent", (10, 4))])
def test_a_priority_both_changed_is_held_until_a_release(b, stands, both):
    """The person's text beside it waits too: a hold is one for the whole card."""
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    for title in (b.issue[0], HUMAN):
        b.fake.person_edit(b.iid, title=title)
        for _ in range(2):
            assert b.sync()["exit"] == 3 and b.held == ["person_edit priority local=10 linear=1"] and len(b.said()) == 1
            assert (b.local[2], b.issue[2]) == (10, 1) and b.local[0] != HUMAN
    _release(b, stands)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED
        assert b.local[0] == b.issue[0] == HUMAN and (b.local[2], b.issue[2]) == both


@pytest.mark.parametrize("stands", ["person", "agent"])
@pytest.mark.parametrize("during,theirs", [({}, (75, 2)), ({"priority": 3}, (40, 3)), ({"description": "bravo step"}, (10, 4))],
                         ids=["dropped", "priority", "body"])
def test_a_send_with_a_priority_that_is_not_confirmed_is_held_until_a_release(b, during, theirs, stands):
    """Whatever became of its texts: only that hold says that the priority in Linear may be the board's own."""
    update, record = b.fake._IssueUpdate, b.fake._AttachmentCreate
    _crossed(b, **during) if during else _drop(b, "_IssueUpdate", "_AttachmentCreate")
    b.edit("--title", AGENT, "--priority", "10")
    for local in (10, 75):                                         # the second time the board has taken its own back
        b.edit("--priority", str(local))
        for _ in range(2):
            assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH] and b.local[2] == local
    (said,) = b.said()
    assert "Until the hold is released" in said and "sends it again" not in said
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", update)
    b.monkeypatch.setattr(b.fake, "_AttachmentCreate", record)
    _release(b, stands)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and b.local[:2] == b.issue[:2]
        assert (b.local[2], b.issue[2]) == (theirs if stands == "person" else (75, 2))
    assert [c["body"].rpartition(" keeps ")[2] for c in b.fake.comments.values() if c["body"].startswith("Hold ended")] == [
        f"{'this issue' if stands == 'person' else 'the board'}'s text and priority."]
    assert b.local[0] == (OLD if stands == "person" and not during else AGENT)
    assert b.local[1] == during.get("description", "alpha note")


@pytest.mark.parametrize("stands,both", [("person", (70, 2)), ("agent", (10, 4))])
def test_a_release_decides_a_priority_that_was_sent_and_never_showed(b, stands, both):
    """Prism a85760f81c73: Linear's never moved, and the flush after a person release sent the board's over it."""
    update, record = b.fake._IssueUpdate, b.fake._AttachmentCreate
    _drop(b, "_IssueUpdate", "_AttachmentCreate")
    b.edit("--priority", "10")
    assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH] and (b.local[2], b.issue[2]) == (10, 2)
    assert "A release decides its priority too." in b.said()[0]
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", update)
    b.monkeypatch.setattr(b.fake, "_AttachmentCreate", record)
    _release(b, stands)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == both


def test_a_priority_the_board_refuses_is_reported_as_on_any_other_board(b):
    edit = kb.edit_task

    def refuses(conn, card, **fields):
        if "priority" in fields:
            raise ValueError("synthetic rule")
        return edit(conn, card, **fields)
    b.monkeypatch.setattr(kb, "edit_task", refuses)
    b.fake.person_edit(b.iid, priority=1)
    for rejected in (1, 0):
        step = b.sync()
        assert step["exit"] == 0 and f"rejected={rejected}" in step["stdout"] and b.held == [] and b.local[2] == 75, step


@OFF_AND_ON
def test_a_priority_on_a_card_that_was_never_confirmed_is_the_boards(tmp_path, monkeypatch, all_assignees_spawnable, on):
    b = Board(tmp_path, monkeypatch, on=on)
    _new_card_unread(b, "alpha note")
    b.fake.person_edit(b.iid, priority=1)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and (b.local[2], b.issue[2]) == (75, 2)


# --- a text is held and the priority changes --------------------------------------------------------------------------

@OFF_AND_ON
@pytest.mark.parametrize("stands", ["person", "agent"])
@pytest.mark.parametrize("mine", [75, 40], ids=["person_only", "both"])
def test_a_priority_waits_while_a_text_is_held_and_the_release_decides_one_both_changed(
        tmp_path, monkeypatch, all_assignees_spawnable, mine, stands, on):
    """One that only the person changed is imported after either release (t_7967fb54), but on a board without the switch."""
    b = Board(tmp_path, monkeypatch, on=on)
    b.edit("--title", AGENT, "--priority", str(mine))
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    for _ in range(3):
        named = "" if on and mine == 75 else f" priority local={mine} linear=1"
        assert b.sync()["exit"] == 3 and b.held == [f"person_edit title{named}"]
        assert (b.local[0], b.local[2], b.issue[0], b.issue[2]) == (AGENT, mine, HUMAN, 1) and len(b.said()) == on
    _release(b, stands)
    for sent in (False, True):   # beside a title of the agent's: by the poll after its send, as with no hold
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and b.local[0] == b.issue[0]
        assert b.local[0] == (HUMAN if stands == "person" else AGENT)
        assert (b.local[2], b.issue[2]) == ((90, 1) if stands == "person" else (mine, lo.priority_bucket(mine)) if named else
                                            (90 if sent else 75, 1))


@OFF_AND_ON
def test_a_priority_beside_a_text_the_board_cannot_take_is_not_imported(tmp_path, monkeypatch, all_assignees_spawnable, on):
    """Also not one the person sets later: the text is still there."""
    b = Board(tmp_path, monkeypatch, on=on)
    was = b.local
    for edit in ({"description": "origin: bravo", "priority": 1}, {"priority": 3}):
        b.fake.person_edit(b.iid, **edit)
        for _ in range(2):
            assert b.sync()["exit"] == 3 and b.local == was
            assert b.held == ["person_edit body untaken" if on else lo.ORIGIN_LINE]


def test_a_priority_that_waited_is_imported_once_the_text_is_corrected(b):
    b.fake.person_edit(b.iid, description="origin: bravo", priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    b.fake.person_edit(b.iid, description="bravo step")
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.local[1:] == ("bravo step", 90) and b.issue[1:] == ("bravo step", 1)


@pytest.mark.parametrize("mine", [75, 40], ids=["person_only", "both"])
def test_a_text_hold_that_ends_by_itself_settles_no_priority(b, mine):
    """The same title on both sides ends it. What is left is as if there had been none: imported, or a collision."""
    b.edit("--title", AGENT, "--priority", str(mine))
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title" + " priority local=40 linear=1" * (mine == 40)]
    b.fake.person_edit(b.iid, title=AGENT)
    for _ in range(2):
        b.sync()
    assert b.held == (["person_edit priority local=40 linear=1"] if mine == 40 else [])
    assert (b.local[0], b.local[2]) == (AGENT, mine if mine == 40 else 90) and b.issue[2] == 1


# --- what Prism found open in the rule this one replaced (#2163) -----------------------------------------------------------

def test_a_priority_write_that_shows_late_is_not_a_persons(b):
    """Prism 8bcdc01f2f32: a read of the older one took away the record of that send."""
    late = _drop(b, "_IssueUpdate", "_AttachmentCreate")
    b.edit("--priority", "10")
    assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH]
    b.edit("--priority", "75")
    b.fake.person_edit(b.iid, description="origin: bravo")
    assert b.sync()["exit"] == 3 and (b.local[2], b.issue[2]) == (75, 2)
    late()
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH] and (b.local[2], b.issue[2]) == (75, 4)
    _release(b, "agent")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]   # the next thing to settle
    b.fake.person_edit(b.iid, description="bravo step")
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.local == b.issue[:2] + (75,) and b.issue[2] == 2


# --- and in the one that took its place (#2282) -----------------------------------------------------------------------------

@OFF_AND_ON
def test_a_priority_taken_back_after_an_unread_send_comes_back_as_on_any_other_board(tmp_path, monkeypatch,
                                                                                     all_assignees_spawnable, on):
    """Prism 6e872cd593ad. The board's own older send is imported. Known, and the plain path's to settle, not the switch's."""
    b = Board(tmp_path, monkeypatch, on=on)
    up = _deaf(b)
    b.edit("--priority", "10")
    assert b.sync()["exit"] == 3 and b.state == lo.PENDING and b.issue[2] == 4
    up()
    b.edit("--priority", "75")
    for local in (75, 10, 10):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (local, 4)
