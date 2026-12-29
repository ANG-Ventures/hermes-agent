"""t_22229858: ``person_edits`` judges the title and the description each on its own. The whole state table, both releases of
every hold in it, and what the earlier rules got wrong. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import random
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person
from hermes_cli import kanban_ruling_citation as citation
from hermes_cli.kanban_linear_mask import MARK
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, OLD, Board, _new_card_unread
from tests.hermes_cli.test_kanban_linear_person_edits_alone import REAL_TEXT, _drop, _native_card, _rule, _writes
from tests.hermes_cli.test_kanban_linear_transport import _rid

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
TABLES = ("tasks", "kanban_linear_out_text", "task_events", "kanban_linear_out_conflict", "kanban_capture_dirty")


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch)


def _everything(b):
    return [b.rows(f"SELECT * FROM {table} ORDER BY 1, 2") for table in TABLES], b.issue


# --- the state table ----------------------------------------------------------------------------------------------------

TAKE, SEND, AGREE, COLLISION, UNTAKEN, OWN = "take", "send", "agree", "collision", "untaken", "own"
RULED = "ruled out text"                                           # a rule of the board refuses it
MINE = {"title": AGENT, "body": "alpha step"}
THEIRS = {"title": HUMAN, "body": "bravo step"}
IN_LINEAR = {"title": "title", "body": "description"}
REFUSED = ("secret", "rule", "origin", "mark")                     # what the board cannot take
REMOTE = ("same", "edited", *REFUSED, "empty", "as_board")
IDLE = (AGREE, TAKE, UNTAKEN, UNTAKEN, UNTAKEN, UNTAKEN, TAKE, AGREE)
BOTH = (COLLISION,) * 6
TABLE = {                                                          # what the board did to the field: by REMOTE
    "clean": IDLE,
    "edited": (SEND, *BOTH, AGREE),
    "unsendable": (OWN, COLLISION, AGREE, *BOTH[:4], AGREE),       # "secret": the same text on both sides
    "sent_unread": IDLE,
    "sent_unread_then_edited": (SEND, *BOTH, AGREE),
    "other_field_edited": IDLE,
    "priority_edited": IDLE,
}
STATES = [(field, local, remote, outcome) for field in lo.TEXT_FIELDS for local, row in TABLE.items()
          for remote, outcome in zip(REMOTE, row, strict=True)
          if field == "body" or remote not in ("origin", "mark", "empty")]   # a title has none of these
RELEASES = [(*state, stands) for state in STATES if state[3] in (COLLISION, UNTAKEN) for stands in ("person", "agent")]


@pytest.fixture
def table(tmp_path, monkeypatch, all_assignees_spawnable):
    """A plain ``real_text`` board, as every live one is, with a rule that refuses :data:`RULED`."""
    real = citation.validate_fields

    def rule(conn, fields):
        if any(RULED in (text or "") for _, text in fields):
            raise ValueError("synthetic rule")
        return real(conn, fields)
    monkeypatch.setattr(citation, "validate_fields", rule)
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())
    b = Board(tmp_path, monkeypatch)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + REAL_TEXT)
    assert b.sync()["exit"] == 0
    return b


def _deaf(b):
    """The next send lands in Linear and its read-back is lost. Returns what ends that."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(query, v):
        reply = write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        return reply

    def up():
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)
    return up


def _unread(b, *argv):
    """The edit lands in Linear and its read-back is lost."""
    up = _deaf(b)
    b.edit(*argv)
    assert b.sync()["exit"] == 3 and b.state == lo.PENDING
    up()


def _crossed(b):
    """A person's edit of the description comes between the next send and its read-back. Returns what ends that."""
    write = b.fake._write_batch

    def up():
        b.monkeypatch.setattr(b.fake, "_write_batch", write)

    def then_person(query, v):
        up()
        reply = write(query, v)
        b.fake.person_edit(b.iid, description="bravo step")
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_person)
    return up


def _reach(b, field, local, remote):
    """Both sides' texts of ``field`` in that state, before any sync looks at it."""
    other, = set(MINE) - {field}
    if local == "edited":
        b.edit(f"--{field}", MINE[field])
    elif local == "unsendable":
        b.edit(f"--{field}", LINE)
    elif local.startswith("sent_unread"):
        _unread(b, f"--{field}", MINE[field])
        if local.endswith("edited"):
            b.edit(f"--{field}", MINE[field] + " three")
    elif local == "other_field_edited":
        b.edit(f"--{other}", MINE[other])
    elif local == "priority_edited":
        b.edit("--priority", "10")
    text = {"edited": THEIRS[field], "secret": LINE, "rule": RULED, "origin": "origin: vendor\n\nbravo",
            "mark": f"bravo\n\n{MARK}", "empty": "", "as_board": _texts(b, field)[0]}.get(remote)
    if text is not None:
        b.fake.person_edit(b.iid, **{IN_LINEAR[field]: text})
    return _texts(b, field)


def _texts(b, field):
    at = lo.TEXT_FIELDS.index(field)
    return b.local[at], b.issue[at]


def _settled(b, field, outcome, mine, theirs):
    """After a sync: what the table says, and the text of neither side is gone without a word."""
    step = b.sync()
    seen = b.held, len(b.said()), _texts(b, field)
    if outcome in (COLLISION, UNTAKEN):
        reason = f"person_edit {field}{f' {person.UNTAKEN}' if outcome == UNTAKEN else ''}"
        assert seen == ([reason], 1, (mine, theirs)) and step["exit"] == 3, step
    elif outcome == OWN:
        assert seen == ([], 0, (mine, theirs)) and step["exit"] == 3 and f":{field}" in step["stdout"], step
    else:
        assert seen == ([], 0, (theirs, theirs) if outcome == TAKE else (mine, mine)), step
    return seen


def test_the_table_has_every_state():
    assert len(STATES) == len(set(STATES)) == 91


@pytest.mark.parametrize("field,local,remote,outcome", STATES)
def test_a_field_is_judged_by_who_changed_it_and_whether_the_board_can_take_it(table, field, local, remote, outcome):
    b = table
    mine, theirs = _reach(b, field, local, remote)
    seen = _settled(b, field, outcome, mine, theirs)
    writes = _writes(b)
    for _ in range(3):                                             # idle: nothing is sent, nothing is said again
        assert _settled(b, field, outcome, mine, theirs) == seen
    assert _writes(b) == writes
    if local == "priority_edited" and outcome != UNTAKEN:
        assert (b.local[2], b.issue[2]) == (10, 4)
    if local == "other_field_edited" and outcome != UNTAKEN:
        other, = set(MINE) - {field}
        assert _texts(b, other) == (MINE[other], MINE[other])


@pytest.mark.parametrize("field,local,remote,outcome,stands", RELEASES)
def test_a_release_settles_the_held_field_or_changes_nothing(table, field, local, remote, outcome, stands):
    b = table
    mine, theirs = _reach(b, field, local, remote)
    _settled(b, field, outcome, mine, theirs)
    before = _everything(b)
    step = b.run("linear-release", b.card, "--stands", stands)
    if remote in REFUSED if stands == "person" else local == "unsendable":
        assert step["exit"] == 2 and "Nothing changed" in step["stderr"] and _everything(b) == before, step
        assert {"title": "title", "body": "description"}[field] in step["stderr"]
        return
    assert step["exit"] == 0 and b.held == [], step
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and len(b.said()) == 1
        assert _texts(b, field) == ((theirs, theirs) if stands == "person" else (mine, mine))


# --- what the earlier rules got wrong -------------------------------------------------------------------------------------

def test_a_release_of_the_title_is_not_refused_for_a_description_its_hold_does_not_name(b):
    """Prism de5dc4b2bc3b."""
    _rule(b.monkeypatch, "ruled")
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, description="ruled")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 3 and b.held == ["person_edit body untaken"], step   # its flush holds what is left
    assert b.local[:2] == (HUMAN, "alpha note") and b.issue[:2] == (HUMAN, "ruled")
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "bravo step")


def test_a_priority_write_that_does_not_show_is_no_collision(b):
    """Prism 8be9417c88ca. Nobody changed it in Linear, and it is not given up: it goes out again."""
    _drop(b, "_IssueUpdate", "_AttachmentCreate")
    b.edit("--priority", "40")
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH] and len(b.said()) == 1
    assert b.events(person.PRIORITY_EVENT) == [] and (b.local[2], b.issue[2]) == (40, 2)


def test_an_agent_release_takes_no_title_its_hold_does_not_name(b):
    """Prism 43ac02460846: only the person changed the title, so the board takes it at once."""
    _rule(b.monkeypatch, "ruled", body_rule=True)
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, title=HUMAN, description="ruled")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and b.local[0] == HUMAN
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED
    assert b.local == (HUMAN, "alpha note", 10) and b.issue == (HUMAN, "alpha note", 4)


@pytest.mark.parametrize("text", ["origin: bravo", "x" * 50001], ids=["origin", "long"])
def test_an_agent_release_on_an_issue_a_person_created_is_sent(tmp_path, monkeypatch, all_assignees_spawnable, text):
    """Handback a of #1936: released with 0, and the send then refused Linear's old text at every sync."""
    b = _native_card(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, description=text)
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[1] == b.issue[1] == "alpha step"


def test_a_hold_from_before_the_key_does_not_let_the_boards_title_over_a_persons_undo(b):
    """Prism 807917dcaecf. Linear reads as before our send: nobody can tell an undo from a read that lags."""
    write = b.fake._write_batch

    def undone(query, v):
        reply = write(query, v)
        b.fake.person_edit(b.iid, title=OLD)
        return reply
    b.switch(False)
    b.edit("--title", AGENT)
    b.monkeypatch.setattr(b.fake, "_write_batch", undone)
    assert b.sync()["exit"] == 3 and b.held == [person.MISMATCH]
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.switch(True)
    b.edit("--body", "alpha step")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 1
        assert (b.local[0], b.issue[0]) == (AGENT, OLD)


# --- a card with no baseline ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("unsent", [True, False], ids=["unsent", "nothing_unsent"])
@pytest.mark.parametrize("stands", ["person", "agent"])
def test_a_persons_edit_of_a_card_that_was_never_confirmed_is_left_to_the_flush(b, unsent, stands):
    """The first send landed, its reply and its read-back were lost: the poll has nothing to measure the person's texts
    against. The flush has what was sent. A title that differs is the person's; a description can also be Linear's own form
    of ours, so it is held with both texts."""
    _new_card_unread(b, "alpha note")
    assert b.rows("SELECT hash FROM kanban_linear_out_text WHERE card = ? AND hash IS NOT NULL", b.card) == []
    if not unsent:
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM kanban_capture_dirty WHERE key = ?", (b.card,))
    b.fake.person_edit(b.iid, title=HUMAN, description="bravo step")
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 1, step
        assert (b.local[:2], b.issue[:2]) == ((HUMAN, "alpha note"), (HUMAN, "bravo step"))
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0 and b.sync()["exit"] == 0
    assert b.held == [] and b.state == lo.CONFIRMED
    assert b.local[:2] == b.issue[:2] == (HUMAN, "bravo step" if stands == "person" else "alpha note")


@pytest.mark.parametrize("unsent", [True, False], ids=["unsent", "nothing_unsent"])
def test_a_persons_title_on_a_card_that_was_never_confirmed_is_taken(b, unsent):
    _new_card_unread(b, "alpha note")
    if not unsent:
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM kanban_capture_dirty WHERE key = ?", (b.card,))
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.said() == []
        assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha note")


# --- a card created without a description ------------------------------------------------------------------------------------

def _without_body(b):
    b.card = _id(b.run("create", OLD, "--assignee", "lane-a", "--priority", "75", "--json"))
    assert b.sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        b.iid = _rid(conn, "card", b.card)
    return b.rows("SELECT body FROM tasks WHERE id = ?", b.card)[0][0]


@pytest.mark.parametrize("by", ["poll", "flush", "release"])
def test_a_persons_first_description_goes_under_the_boards_own_line(b, by):
    """Prism 1493261a2ff2, 10c52405c47e: it became part of the ``origin:`` line, so the board sent an empty one over it."""
    line = _without_body(b)
    assert line.startswith("origin: ") and "\n" not in line
    if by == "flush":
        b.edit("--title", AGENT)
    elif by == "release":                                          # the agent took its own description off again
        b.edit("--body", f"{line}\n\nalpha step")
        assert b.sync()["exit"] == 0 and b.issue[1] == "alpha step"
        b.edit("--body", line)
    b.fake.person_edit(b.iid, description="bravo step")
    if by == "release":
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
        assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    for _ in range(3):
        assert b.sync()["exit"] == 0 and b.held == [] and b.local[1] == b.issue[1] == "bravo step"
    assert b.rows("SELECT body FROM tasks WHERE id = ?", b.card)[0][0].split("\n\n") == [line, "bravo step"]
    b.edit("--title", "alpha card three")
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == ("alpha card three", "bravo step")


def test_an_agent_that_leaves_only_the_boards_own_line_has_no_collision(tmp_path, monkeypatch, all_assignees_spawnable):
    """On an issue a person created the card has its text encoded: Linear's still reads as that one under such a line."""
    b = _native_card(tmp_path, monkeypatch)
    b.edit("--body", "origin: alpha")
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.local[1] == b.issue[1] == ""


def test_a_card_with_no_body_at_all_does_not_stall_the_poll(b):
    """Prism f1d582ce85a4: no body and an empty description are the same text."""
    _without_body(b)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET body = NULL WHERE id = ?", (b.card,))
    assert b.sync()["exit"] == 0
    b.fake.person_edit(b.iid, priority=1)
    b.fake.person_comment(b.iid, "comment-1", "bravo note")
    assert b.sync()["exit"] == 0 and b.local == (OLD, "", 90) and b.held == [] and len(b.notes()) == 1


# --- a rule of the board that nobody asked before the write ----------------------------------------------------------------

@pytest.mark.parametrize("agent", [(), ("--priority", "10")], ids=["poll", "flush"])
def test_a_text_that_only_the_write_refuses_is_held_and_the_other_is_taken(b, agent):
    edit = kb.edit_task

    def refuses(conn, card, **fields):
        if "bravo step" in (fields.get("body") or ""):
            raise ValueError("synthetic rule")
        return edit(conn, card, **fields)
    b.monkeypatch.setattr(kb, "edit_task", refuses)
    if agent:
        b.edit(*agent)
    b.fake.person_edit(b.iid, title=HUMAN, description="bravo step")
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
        assert b.local[:2] == (HUMAN, "alpha note") and b.issue[:2] == (HUMAN, "bravo step")
    b.fake.person_edit(b.iid, description="bravo note")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "bravo note")


# --- priority -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("native,theirs,value", [(False, 1, 90), (True, 1, 90), (True, 0, 0)],
                         ids=["ours", "a_persons_issue", "a_persons_issue_cleared"])
def test_a_priority_both_changed_is_the_boards_and_one_event_has_both(tmp_path, monkeypatch, all_assignees_spawnable, native,
                                                                      theirs, value):
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    write = b.fake._write_batch

    def down(query, v):
        raise OSError("synthetic outage")
    monkeypatch.setattr(b.fake, "_write_batch", down)
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=theirs)
    for _ in range(2):                                             # not sent yet: said once all the same
        assert b.sync()["exit"] == 3 and b.held == []
    monkeypatch.setattr(b.fake, "_write_batch", write)
    for _ in range(3):
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.said() == [] and (b.local[2], b.issue[2]) == (10, 4), step
    (event, actor), = b.events(person.PRIORITY_EVENT)
    assert (event["person"], event["agent"], actor) == (value, 10, None)


def test_a_priority_only_the_person_changed_is_imported(b):
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and (b.local[2], b.issue[2]) == (90, 1)
    assert b.events("reprioritized")[-1] == ({"priority": 90}, f"linear:{PERSON}")
    b.edit("--title", AGENT)                                       # and beside an edit of the agent's
    b.fake.person_edit(b.iid, priority=3)
    assert b.sync()["exit"] == 0 and b.local == (AGENT, "alpha note", 40) and b.issue == (AGENT, "alpha note", 3)
    assert b.events(person.PRIORITY_EVENT) == []


@pytest.mark.parametrize("native", [False, True], ids=["ours", "a_persons_issue"])
def test_a_priority_the_board_took_back_before_it_was_sent_is_not_sent(tmp_path, monkeypatch, all_assignees_spawnable, native):
    """Prism abe1d0114144: a hold kept it from being sent, so the person's was never overwritten."""
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    before = b.local[2]
    b.edit("--title", AGENT, "--priority", "10")
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.events(person.PRIORITY_EVENT) == []
    b.edit("--priority", str(before))
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    for _ in range(2):
        b.sync()
    assert b.held == [] and b.events(person.PRIORITY_EVENT) == []
    assert (b.local[0], b.local[2]) == (AGENT, 90) and (b.issue[0], b.issue[2]) == (AGENT, 1)


def test_a_priority_beside_a_description_the_board_cannot_take_is_imported(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 3185651733c7: on an issue a person created, as on one of ours."""
    b = _native_card(tmp_path, monkeypatch)
    mine = b.local
    b.fake.person_edit(b.iid, description="origin: bravo", priority=1)
    for _ in range(3):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
        assert b.local == (*mine[:2], 90) and b.issue == (OLD, "origin: bravo", 1)
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local == (mine[0], "bravo step", 90) and b.issue == (OLD, "bravo step", 1)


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


OURS_OR_NATIVE = pytest.mark.parametrize("native", [False, True], ids=["ours", "a_persons_issue"])


@OURS_OR_NATIVE
def test_a_priority_the_board_took_back_after_a_send_that_failed_is_not_sent(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                             native):
    """Prism 6e3de43763eb: the failed send had made the person's the baseline, so the old one looked like a new edit."""
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    before, up = b.local[2], _down(b)
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 3 and b.held == []
    up()
    b.edit("--priority", str(before))
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and (b.local[2], b.issue[2]) == (90, 1)


@OURS_OR_NATIVE
def test_a_priority_that_landed_unheard_is_the_boards_own(tmp_path, monkeypatch, all_assignees_spawnable, native):
    """The board takes it back: that goes out, and what Linear has is not imported as a person's."""
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    before, up = b.local[2], _down(b, landed=True)
    b.edit("--priority", "10")
    assert b.sync()["exit"] == 3 and b.issue[2] == 4
    up()
    b.edit("--priority", str(before))
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.events(person.PRIORITY_EVENT) == []
        assert (b.local[2], b.issue[2]) == (before, lo.priority_bucket(before))


@OURS_OR_NATIVE
def test_an_overwritten_priority_is_told_once_for_each_time_it_is_overwritten(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                              native):
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    up = _down(b)
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 3
    b.edit("--title", AGENT)                                       # the card is another one, the priority is not
    assert b.sync()["exit"] == 3
    up()
    assert b.sync()["exit"] == 0 and b.issue[2] == 4 and len(b.events(person.PRIORITY_EVENT)) == 1
    b.edit("--priority", "50")
    assert b.sync()["exit"] == 0
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and (b.local[2], b.issue[2]) == (10, 4) and len(b.events(person.PRIORITY_EVENT)) == 2


@OURS_OR_NATIVE
@pytest.mark.parametrize("stands", [None, "agent"], ids=["corrected", "released"])
def test_every_priority_a_person_sets_while_the_card_is_held_is_taken(tmp_path, monkeypatch, all_assignees_spawnable, native,
                                                                      stands):
    """Prism 449d2d242852: on an issue they created only the first one was, and the card then stayed pending for good."""
    b = _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, description="origin: bravo", priority=1)
    assert b.sync()["exit"] == 3 and b.local[2] == 90
    b.fake.person_edit(b.iid, priority=3)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and (b.local[2], b.issue[2]) == (40, 3)
    assert b.events("reprioritized")[-1] == ({"priority": 40}, f"linear:{PERSON}")
    if stands:
        assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0
    else:
        b.fake.person_edit(b.iid, description="bravo step")
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (40, 3)
    assert b.events(person.PRIORITY_EVENT) == []


def test_a_priority_the_board_refuses_is_not_told_as_overwritten(b):
    """Only the person changed it: the send of the agent's title leaves it alone."""
    edit = kb.edit_task

    def refuses(conn, card, **fields):
        if "priority" in fields:
            raise ValueError("synthetic rule")
        return edit(conn, card, **fields)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, priority=1)
    b.monkeypatch.setattr(kb, "edit_task", refuses)
    b.sync()
    assert b.held == [] and b.events(person.PRIORITY_EVENT) == [] and b.issue == (AGENT, "alpha note", 1) and b.local[2] == 75


# --- priority beside a held text: one baseline, what both sides last agreed on ----------------------------------------------

def _card(tmp_path, monkeypatch, native):
    return _native_card(tmp_path, monkeypatch) if native else Board(tmp_path, monkeypatch)


@OURS_OR_NATIVE
@pytest.mark.parametrize("stands", ["person", "agent"])
def test_a_priority_both_set_to_the_same_beside_a_held_text_is_the_baseline(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                             native, stands):
    """Prism 5304b56462f9: the next one only the person set was judged as set by both, and the board's went over it."""
    b = _card(tmp_path, monkeypatch, native)
    b.edit("--title", AGENT, "--priority", "40")
    b.fake.person_edit(b.iid, title=HUMAN, priority=3)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and (b.local[2], b.issue[2]) == (40, 3)
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and (b.local[2], b.issue[2]) == (90, 1)
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (90, 1)
    assert b.events(person.PRIORITY_EVENT) == []


@OURS_OR_NATIVE
@pytest.mark.parametrize("collision", [False, True], ids=["untaken", "collision"])
@pytest.mark.parametrize("moves", [(1, 0, 2), (0, 2)], ids=["twice_imported", "once_imported"])
def test_a_persons_move_back_to_the_first_priority_beside_a_held_text_is_taken(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                                native, moves, collision):
    """Prism d8f3c2e97a0a: on an issue they created it read as never moved, and the card was confirmed with the older one.
    Beside a collision the card has something unsent from the start, so the poll takes none of them."""
    b = _card(tmp_path, monkeypatch, native)
    if collision:
        b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, **({"title": HUMAN} if collision else {"description": "origin: bravo"}))
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title" if collision else "person_edit body untaken"]
    for bucket in moves:
        b.fake.person_edit(b.iid, priority=bucket)
        assert b.sync()["exit"] == 3 and lo.priority_bucket(b.local[2]) == b.issue[2] == bucket
    if collision:
        assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    else:
        b.fake.person_edit(b.iid, description="alpha note")
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (70, 2)
    assert b.events(person.PRIORITY_EVENT) == []


@OURS_OR_NATIVE
@pytest.mark.parametrize("theirs", [None, 3, 2], ids=["agent_only", "both", "both_and_theirs_is_the_first"])
def test_the_boards_priority_beside_a_held_text_reaches_linear(tmp_path, monkeypatch, all_assignees_spawnable, native, theirs):
    """Prism 25dc4f9900dd: on an issue a person created, one equal to our old record there was left out of the send."""
    b = _card(tmp_path, monkeypatch, native)
    before = b.local[2] if native else 0
    b.fake.person_edit(b.iid, description="origin: bravo", priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and b.local[2] == 90
    b.edit("--priority", str(before))
    if theirs is not None:
        b.fake.person_edit(b.iid, priority=theirs)
    assert b.sync()["exit"] == 3 and (b.local[2], b.issue[2]) == (0, 1 if theirs is None else theirs)
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (0, 0)
    told = [(event["person"], event["agent"]) for event, _ in b.events(person.PRIORITY_EVENT)]
    assert told == ([] if theirs is None else [({3: 40, 2: 70}[theirs], 0)])


@OURS_OR_NATIVE
@pytest.mark.parametrize("read_back", [True, False])
def test_a_priority_taken_back_after_a_send_without_its_record_reaches_linear(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                               native, read_back):
    """Linear has the board's priority and still our old record, which has the one the board goes back to."""
    b = _card(tmp_path, monkeypatch, native)
    before, record = b.local[2], b.fake._AttachmentCreate
    _drop(b, "_AttachmentCreate")
    if read_back:
        b.edit("--priority", "10")
        assert b.sync()["exit"] == (3 if native else 0)
    else:
        _unread(b, "--priority", "10")
    assert b.issue[2] == 4
    monkeypatch.setattr(b.fake, "_AttachmentCreate", record)
    b.edit("--priority", str(before))
    for _ in range(2):
        b.sync()
    assert b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (before, lo.priority_bucket(before))
    assert b.events(person.PRIORITY_EVENT) == []


def test_a_first_priority_nobody_moved_is_not_taken_for_a_persons(tmp_path, monkeypatch, all_assignees_spawnable):
    """The card has another one than the issue came with, and a send of a text that a person's edit crosses says nothing of it."""
    b = _native_card(tmp_path, monkeypatch)
    _crossed(b)
    b.edit("--title", AGENT)
    assert b.sync()["exit"] == 3 and b.held == []
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.local[::2] == (AGENT, 0) and b.issue == (AGENT, "bravo step", 2)


@pytest.mark.parametrize("held", [False, True], ids=["alone", "beside_a_held_text"])
@pytest.mark.parametrize("first", [_deaf, _crossed], ids=["unread", "crossed"])
def test_a_bind_that_was_not_confirmed_says_nothing_of_the_priority(tmp_path, monkeypatch, all_assignees_spawnable, first, held):
    """Prism 3866697695d8: the first send of a card a person's issue became writes only our record. The issue's own priority was
    then taken for a person's edit, and went over the board's."""
    b = _native_card(tmp_path, monkeypatch, first=first)
    if held:
        b.fake.person_edit(b.iid, description="origin: bravo")
    for _ in range(2):
        assert b.sync()["exit"] == (3 if held else 0) and bool(b.held) == held and (b.local[2], b.issue[2]) == (0, 2)
    b.fake.person_edit(b.iid, priority=1)                          # one a person does set is taken
    b.sync()
    assert (b.local[2], b.issue[2]) == (90, 1) and b.events(person.PRIORITY_EVENT) == []


@pytest.mark.parametrize("theirs", [None, 3], ids=["agent_only", "both"])
def test_the_boards_priority_is_sent_after_a_lost_record_was_written_again(tmp_path, monkeypatch, all_assignees_spawnable, theirs):
    """Somebody deleted our record on the issue: the next send writes only that, and the one after it the board's priority."""
    b = _native_card(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and (b.local[2], b.issue[2]) == (90, 1)
    b.fake.issues[b.iid]["attachments"].clear()
    b.edit("--priority", "10")
    if theirs is not None:
        b.fake.person_edit(b.iid, priority=theirs)
    for _ in range(3):
        b.sync()
    assert b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (10, 4)
    told = [(event["person"], event["agent"]) for event, _ in b.events(person.PRIORITY_EVENT)]
    assert told == ([] if theirs is None else [(40, 10)])


def _confirmed_at(b, how):
    """A card and its issue, which a person created, have the same priority: the board's own send of it was confirmed, or
    they never had (``first``: the issue still has the one it came with)."""
    if how == "sent_after_a_hold":
        b.edit("--title", AGENT, "--priority", "90")
        b.fake.person_edit(b.iid, title=HUMAN)
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
        assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    elif how == "sent":
        b.edit("--priority", "90")
    b.sync()
    assert b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == ((0, 2) if how == "first" else (90, 1))


@pytest.mark.parametrize("how", ["sent", "sent_after_a_hold", "first"])
def test_a_priority_changed_after_our_record_was_lost_reaches_linear(tmp_path, monkeypatch, all_assignees_spawnable, how):
    """Prism 86b981b94ae0: the record written again kept Linear's priority as the first one, which hid that the board's was never
    sent. Of an issue's first one nobody can say any more who set it, so an event has it."""
    b = _native_card(tmp_path, monkeypatch)
    _confirmed_at(b, how)
    b.fake.issues[b.iid]["attachments"].clear()
    b.edit("--priority", "10")
    for _ in range(3):
        b.sync()
    assert b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (10, 4)
    told = [(event["person"], event["agent"]) for event, _ in b.events(person.PRIORITY_EVENT)]
    assert told == ([(70, 10)] if how == "first" else [])


@pytest.mark.parametrize("how", ["sent", "sent_after_a_hold"])
def test_a_persons_priority_set_while_our_record_was_lost_is_taken(tmp_path, monkeypatch, all_assignees_spawnable, how):
    """Prism 86b981b94ae0, the other side: a send the board had confirmed is a priority both sides had."""
    b = _native_card(tmp_path, monkeypatch)
    _confirmed_at(b, how)
    b.fake.issues[b.iid]["attachments"].clear()
    b.fake.person_edit(b.iid, priority=3)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        lo.mark_card(conn, b.card)
    for _ in range(3):
        b.sync()
    assert b.held == [] and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (40, 3)
    assert b.events(person.PRIORITY_EVENT) == []


def test_a_priority_a_send_of_the_record_alone_left_out_is_not_the_boards(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 3866697695d8 at 7a20012aeaa4: it was stored as sent, so a person who then chose the same one was overwritten."""
    b = _native_card(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and (b.local[2], b.issue[2]) == (90, 1)
    b.fake.issues[b.iid]["attachments"].clear()
    b.edit("--priority", "10")
    b.sync()
    assert b.issue[2] == 1                                         # only the record went out
    b.edit("--priority", "90")
    b.fake.person_edit(b.iid, priority=4)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (10, 4)
    assert b.events(person.PRIORITY_EVENT) == []


def test_the_poll_takes_a_move_back_to_the_first_priority_after_a_hold_it_ended(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism c3c4d867c10f: the poll ends a hold by a second read, which can agree on a priority with nothing left to send. Our
    record stays as it was, so the poll has to know as well that the priority it keeps no longer counts."""
    b = _native_card(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, description="origin: bravo")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    again = person.take_corrected

    def corrected(conn, transport):
        monkeypatch.setattr(person, "take_corrected", again)
        b.fake.person_edit(b.iid, description="alpha note", priority=0)
        return again(conn, transport)
    monkeypatch.setattr(person, "take_corrected", corrected)
    b.sync()
    assert b.held == [] and (b.local[2], b.issue[2]) == (0, 0)
    b.fake.person_edit(b.iid, priority=2)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (70, 2)


@OURS_OR_NATIVE
def test_a_priority_only_the_poll_has_seen_is_the_baseline_too(tmp_path, monkeypatch, all_assignees_spawnable, native):
    """The flush after it could read nothing, so our record in Linear is as old as beside a held text."""
    b = _card(tmp_path, monkeypatch, native)
    read = b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")
    monkeypatch.setattr(b.fake, "_ReadBatch", lost)
    b.fake.person_edit(b.iid, priority=0)
    b.sync()
    assert (b.local[2], b.issue[2]) == (0, 0)
    monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.fake.person_edit(b.iid, priority=2)
    for _ in range(2):
        assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and (b.local[2], b.issue[2]) == (70, 2)


def test_a_release_with_nothing_left_to_take_has_its_flush_judge_the_other_text(b):
    """Prism c95613ad9f75: with nothing unsent that flush had no work, and the description waited for another poll."""
    b.fake.person_edit(b.iid, title="")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, description="bravo step")
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.held == [] and b.state == lo.CONFIRMED and b.local[:2] == b.issue[:2] == (OLD, "bravo step")


LOCAL = {0: 0, 1: 90, 2: 70, 3: 40, 4: 10}                          # the board's priority of each of Linear's


class Priorities:
    """What both sides must have, said a second time: the last pair they agreed on, and who moved off it since. ``base``: the
    board's and Linear's, which are two on an issue a person created until both sides have the same once."""

    def __init__(self, b):
        self.b, self.log, self.events = b, [], []
        self.mine, self.theirs = self.base = lo.priority_bucket(b.local[2]), b.issue[2]

    def move(self, mine, theirs):
        if mine is not None:
            self.b.edit("--priority", str(LOCAL[mine]))
            self.mine = mine
        if theirs is not None:
            self.b.fake.person_edit(self.b.iid, priority=theirs)
            self.theirs = theirs
        self.log.append((mine, theirs))

    def sync(self, held):
        moved = self.mine != self.base[0], self.theirs != self.base[1]
        if self.mine != self.theirs and moved == (False, True):
            self.mine = self.theirs
        elif self.mine != self.theirs and moved[0] and not held:
            self.events += [(LOCAL[self.theirs], LOCAL[self.mine])] if moved[1] else []
            self.theirs = self.mine
        if self.mine == self.theirs:
            self.base = self.mine, self.theirs
        step = self.b.sync()
        self.log.append(("held" if held else "sent", self.base))
        assert bool(self.b.held) == held and step["exit"] == (3 if held else 0), (self.log, step)
        assert (lo.priority_bucket(self.b.local[2]), self.b.issue[2]) == (self.mine, self.theirs), self.log
        told = [(event["person"], event["agent"]) for event, _ in self.b.events(person.PRIORITY_EVENT)]
        assert told == self.events, self.log


def _walk_priorities(b, seed, rounds=4):
    rng, model = random.Random(seed), Priorities(b)
    for n in range(rounds):
        text = b.issue[1]
        if collision := rng.random() < 0.5:
            b.edit("--title", f"alpha card {n}")
            b.fake.person_edit(b.iid, title=f"bravo card {n}")
        else:
            b.fake.person_edit(b.iid, description="origin: bravo")
        for _ in range(rng.randint(1, 4)):
            mine, theirs = rng.randrange(5), rng.randrange(5)
            model.move(*rng.choice([(mine, None), (None, theirs), (mine, theirs), (mine, mine)]))
            model.sync(held=True)
        if not collision and rng.random() < 0.5:
            b.fake.person_edit(b.iid, description=text)
        else:
            stands = rng.choice(("person", "agent")) if collision else "agent"   # nobody can take the description
            assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0, model.log
        model.sync(held=False)
        model.sync(held=False)


@OURS_OR_NATIVE
@pytest.mark.parametrize("seed", [0, 1, 10, 13])
def test_priorities_moved_beside_a_held_text_are_judged_by_what_both_last_had(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                               native, seed):
    _walk_priorities(_card(tmp_path, monkeypatch, native), seed)
