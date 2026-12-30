"""t_7967fb54: what a hold of ``person_edits: true`` names, says in Linear and leaves, from the sandbox run on live Linear. A
release decides the fields its hold names and no other; the hold's comment says every way out, and one more says that it
ended. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import argparse
import contextlib
import re
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person, kanban_parser
from tests.hermes_cli.linear_fake import ME, PERSON, linear_markdown
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, LONG, OLD, Board, _error

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
STANDS = pytest.mark.parametrize("stands", ["person", "agent"])
OTHER = "user-other"


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch)


def _collide(b, *mine, **theirs):
    """Both change the title; ``mine`` and ``theirs`` beside it. Held, and said."""
    b.edit("--title", AGENT, *mine)
    b.fake.person_edit(b.iid, title=HUMAN, **theirs)
    assert b.sync()["exit"] == 3


def _release(b, stands, rc=0):
    step = b.run("linear-release", b.card, "--stands", stands)
    assert step["exit"] == rc, step


def _comments(b):
    """All of ours on the issue, oldest first."""
    return [c["body"] for c in b.fake.comments.values() if c["user"] == ME]


def _ended(b):
    return [text for text in _comments(b) if text.startswith("Hold ended: ")]


def _settled(b, times=2):
    for _ in range(times):
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step


# --- 1. a release decides what its hold names -----------------------------------------------------------------------------

@pytest.mark.parametrize("stands,title", [("person", HUMAN), ("agent", AGENT)])
def test_a_release_of_the_title_leaves_a_priority_only_the_person_changed(b, stands, title):
    """KAN-641: an agent release sent the board's untouched priority over the person's Urgent, and nobody was told."""
    _collide(b, priority=1)
    for _ in range(2):
        assert b.held == ["person_edit title"] and (b.local[2], b.issue[2]) == (75, 1)
        assert b.sync()["exit"] == 3
    _release(b, stands)
    _settled(b)
    assert b.local == (title, "alpha note", 90) and b.issue == (title, "alpha note", 1)
    assert b.events("reprioritized") == [({"priority": 90}, f"linear:{PERSON}")]


@pytest.mark.parametrize("stands,both", [("person", (HUMAN, 90, 1)), ("agent", (AGENT, 10, 4))])
def test_a_priority_both_changed_is_named_and_decided_with_the_title(b, stands, both):
    _collide(b, "--priority", "10", priority=1)
    assert b.held == ["person_edit title priority local=10 linear=1"]
    (said,) = b.said()
    assert "The title and the priority here in Linear and on the kanban board are not the same" in said
    assert "The board's priority: Low" in said
    _release(b, stands)
    _settled(b)
    assert (b.local[0], b.local[2], b.issue[2]) == both and b.issue[0] == both[0]


@pytest.mark.parametrize("stands,title", [("person", HUMAN), ("agent", AGENT)])
def test_a_priority_both_changed_after_the_hold_waits_for_a_release_of_its_own(b, stands, title):
    _collide(b)
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.run("linear-release", b.card, "--stands", stands)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit priority local=10 linear=1"]
    assert b.local[0] == title and (b.local[2], b.issue[2]) == (10, 1)
    _release(b, "agent")
    _settled(b)
    assert b.local == (title, "alpha note", 10) and b.issue == (title, "alpha note", 4)


def test_a_priority_beside_a_text_the_board_cannot_take_is_imported_after_an_agent_release(b):
    b.fake.person_edit(b.iid, title=LONG, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    _release(b, "agent")
    _settled(b)
    assert b.local == (OLD, "alpha note", 90) and b.issue == (OLD, "alpha note", 1)


def test_a_priority_beside_a_send_that_did_not_show_is_imported_after_an_agent_release(b):
    """That hold names no field. Nothing of a priority was sent, so the one in Linear can only be the person's."""
    update, record = b.fake._IssueUpdate, b.fake._AttachmentCreate
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", lambda v: ({"issueUpdate": {"success": True, "issue": b.fake._stored(v["id"])}}, None))
    b.monkeypatch.setattr(b.fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": {"success": True}}, None))
    with contextlib.closing(kb.connect()) as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")
    assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH]
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", update)
    b.monkeypatch.setattr(b.fake, "_AttachmentCreate", record)
    b.fake.person_edit(b.iid, priority=1)
    _release(b, "agent")
    _settled(b)
    assert (b.local[2], b.issue[2]) == (90, 1)


@pytest.mark.parametrize("mine,held", [(None, "person_edit title"), ("10", "person_edit title priority local=10 linear=1")])
def test_a_hold_from_before_the_key_names_what_both_changed_before_it_is_said(b, mine, held):
    b.switch(False)
    _collide(b, *(("--priority", mine) if mine else ()), priority=1)
    assert b.held == [f"person_edit title priority local={mine or 75} linear=1"] and b.said() == []
    b.switch(True)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == [held] and len(b.said()) == 1
    _release(b, "agent")
    _settled(b)
    assert (b.local[2], b.issue[2]) == ((10, 4) if mine else (90, 1))


# --- 2. a hold of the priority alone is said too --------------------------------------------------------------------------

@STANDS
def test_a_hold_of_the_priority_alone_is_said(b, stands):
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit priority local=10 linear=1"] and len(b.said()) == 1
    (said,) = b.said()
    assert "The priority here in Linear and on the kanban board are not the same" in said and "text" not in said
    assert "Until the hold is released" in said and "The board's priority: Low" in said and "Typing" not in said
    _release(b, stands)
    _settled(b)
    assert _ended(b) == [f"Hold ended: it was released with `--stands {stands}`, which keeps "
                         f"{'this issue' if stands == 'person' else 'the board'}'s priority."]


# --- 3. the end of a hold is said ---------------------------------------------------------------------------------------

@STANDS
def test_a_release_is_said_once_after_the_hold_and_the_first_comment_stays(b, stands):
    _collide(b)
    (said,) = _comments(b)
    _release(b, stands)
    assert _comments(b) == [said]                                  # by linear-sync, whose share of the quota it is
    _settled(b, 3)
    assert _comments(b) == [said, f"Hold ended: it was released with `--stands {stands}`, which keeps "
                                  f"{'this issue' if stands == 'person' else 'the board'}'s title."]
    assert b.notes() == [] and b.sent("CommentUpdate") == []


@pytest.mark.parametrize("held,mine,theirs", [("title", (AGENT,), HUMAN), ("title untaken", (), LONG)])
def test_a_hold_that_ends_with_equal_texts_is_said(b, held, mine, theirs):
    if mine:
        b.edit("--title", *mine)
    b.fake.person_edit(b.iid, title=theirs)
    assert b.sync()["exit"] == 3 and b.held == [f"person_edit {held}"]
    b.fake.person_edit(b.iid, title=b.local[0])
    _settled(b)
    assert _comments(b)[1:] == ["Hold ended: the title here in Linear and on the kanban board are the same now."]


def test_the_end_of_a_hold_is_said_before_the_next_hold(b):
    """The title is settled, the priority both changed is not. The first try of the comment between them is lost."""
    _collide(b, "--priority", "10", priority=1)
    b.fake.person_edit(b.iid, title=AGENT)
    real = b.fake._CommentCreate

    def down(v):
        b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
        raise OSError("synthetic outage")
    b.monkeypatch.setattr(b.fake, "_CommentCreate", down)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit priority local=10 linear=1"] and len(_comments(b)) == 1
    for _ in range(2):
        assert b.sync()["exit"] == 3
        assert [text.partition(": ")[0] for text in _comments(b)] == ["On hold", "Hold ended", "On hold"]


def test_a_lost_reply_to_the_end_of_a_hold_is_sent_again_under_the_same_id(b):
    _collide(b)
    _release(b, "agent")
    b.fake.lose.add("CommentCreate")
    _settled(b, 3)
    assert len(_ended(b)) == 1 and len({v["input"]["id"] for v in b.sent("CommentCreate")}) == 2


def test_the_end_of_a_hold_that_linear_refuses_is_not_sent_again(b):
    _collide(b)
    _release(b, "agent")
    b.monkeypatch.setattr(b.fake, "_CommentCreate", lambda v: (
        {"commentCreate": None}, _error("synthetic refusal", "FORBIDDEN", "commentCreate")))
    _settled(b, 3)
    assert len(b.sent("CommentCreate")) == 2 and _ended(b) == []


def test_a_hold_nobody_was_told_of_ends_without_a_word(b):
    real = b.fake._CommentCreate
    b.monkeypatch.setattr(b.fake, "_CommentCreate", lambda v: (
        {"commentCreate": None}, _error("synthetic refusal", "FORBIDDEN", "commentCreate")))
    _collide(b)
    b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
    _release(b, "agent")
    _settled(b)
    assert _comments(b) == []


# --- 4. and 6. the ways out, as the comment has them --------------------------------------------------------------------

def test_the_comment_says_that_the_boards_text_ends_the_hold_and_the_older_one_does_not(b):
    _collide(b)
    (said,) = b.said()
    assert "Typing the board's title here ends the hold too" in said
    assert "Putting back the title from before both edits does not end it." in said
    b.fake.person_edit(b.iid, title=OLD)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.fake.person_edit(b.iid, title=said.rpartition("\n\n")[2])   # as it is there
    _settled(b)


def test_the_comment_says_that_linear_may_reformat_a_typed_description(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism e1e9070fc23b: typed as it is there, it is stored with a blank line more, and only a release is left."""
    b = Board(tmp_path, monkeypatch, real=True)                    # else no description is shown
    b.edit("--body", "# alpha\nstep")
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3
    assert "Linear may reformat a description as it saves it: if the hold stays, use a command above." in b.said()[0]
    b.fake.person_edit(b.iid, description=linear_markdown("# alpha\nstep"))
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]


@STANDS
def test_the_commands_in_the_comment_name_the_board_and_run_as_they_are(b, stands):
    _collide(b)
    (said,) = b.said()
    commands = re.findall(r"`hermes kanban ([^`]*)`", said)
    assert commands == [f"--board default linear-release {b.card} --stands {s}" for s in ("person", "agent")]
    root = argparse.ArgumentParser()
    kanban_parser.build_parser(root.add_subparsers(dest="command"))
    args = root.parse_args(["kanban", *commands[stands == "agent"].split()])
    assert (args.board, args.task_id, args.stands) == ("default", b.card, stands)


# --- 5. who wrote what a person release took ------------------------------------------------------------------------------

def test_a_person_release_names_the_person_whose_text_it_took(b):
    _collide(b, "--priority", "10", priority=1)
    b.fake.person_edit(b.iid, who=OTHER, state=b.fake.issues[b.iid]["state"])   # the last to change the issue, not the title
    _release(b, "person")
    assert b.events("edited")[-1] == ({"fields": ["title"]}, f"linear:{PERSON}")
    assert b.events("reprioritized")[-1] == ({"priority": 90}, f"linear:{PERSON}")


@pytest.mark.parametrize("field,mine,theirs", [
    ("body", ("--body", "alpha step"), {"description": "bravo step"}), ("priority", ("--priority", "10"), {"priority": 0})])
def test_a_person_release_names_who_wrote_the_description_or_set_the_priority(b, field, mine, theirs):
    b.edit(*mine)
    b.fake.person_edit(b.iid, who=OTHER, **theirs)
    b.fake.person_edit(b.iid, title=OLD)
    assert b.sync()["exit"] == 3
    _release(b, "person")
    assert b.events("reprioritized" if field == "priority" else "edited")[-1][1] == f"linear:{OTHER}"


@pytest.mark.parametrize("last", ["nobody", "us", "not_in_history"])
def test_a_person_release_names_nobody_when_the_last_change_of_the_text_has_no_person(b, last):
    """Prism 8fa5a52cc30a: an older editor of the title, or one of another field, did not write what is taken."""
    b.fake.person_edit(b.iid, who=OTHER, title="bravo draft")
    _collide(b)
    rows = b.fake.edits[b.iid]
    if last == "not_in_history":
        rows[:] = [row for row in rows if row["toTitle"] is None]
        b.fake.person_edit(b.iid, who=OTHER, priority=2)
    else:
        rows[-1]["actor"] = {"id": ME} if last == "us" else None
    _release(b, "person")
    assert b.local[0] == HUMAN and b.events("edited")[-1] == ({"fields": ["title"]}, "linear:unknown")


@pytest.mark.parametrize("who,actor", [(PERSON, PERSON), (OTHER, "unknown")])
def test_a_person_release_of_both_texts_names_one_person_or_nobody(b, who, actor):
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.person_edit(b.iid, who=who, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title body"]
    _release(b, "person")
    assert b.events("edited")[-1][1] == f"linear:{actor}"


def test_a_person_release_goes_on_when_linear_does_not_say_who_it_was(b):
    _collide(b)
    b.fake.lose.add("IssueEditors")
    _release(b, "person")
    _settled(b)
    assert b.local[0] == HUMAN and b.events("edited")[-1][1] == "linear:unknown"
