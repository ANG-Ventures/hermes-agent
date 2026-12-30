"""t_e8b33dc7: a card is held, then its Linear issue loses our record. No sync puts the record back, for every flush skips a held
card, so ``linear-release`` does it: either side ends the hold, for an issue of ours and for one a person created. Offline: the
recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_person_edits as cards
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_lost_record import SEND, Answers
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_native_priority import BOARDS, _settled_before_the_field
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, Board
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
LOCAL = {0: 0, 1: 90, 2: 70}   # the local priority of an imported bucket


class Card:
    """A confirmed card: of an issue of ours (priority 75, bucket 2), or of one a person created (priority 0, bucket 2)."""

    def __init__(self, fake, card, iid, priority):
        self.fake, self.card, self.iid, self.priority = fake, card, iid, priority
        self.start = len(fake.requests)
        assert (self.local[1], self.live[1], self.state) == (priority, 2, (lo.CONFIRMED, None))

    @property
    def local(self):
        with kb.connect_closing() as conn:
            task = kb.get_task(conn, self.card)
        return task.title, task.priority

    @property
    def live(self):
        issue = self.fake.issues[self.iid]
        return issue["title"], issue["priority"]

    @property
    def state(self):
        with kb.connect_closing() as conn:
            row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (self.card,)).fetchone()
            return lo.card_state(conn, self.card), row and row[0]

    @property
    def records(self):
        return self.fake.issues[self.iid]["attachments"]

    def edit(self, **fields):
        with kb.connect_closing() as conn:
            kb.edit_task(conn, self.card, **fields)

    def person(self, **fields):
        self.fake.person_edit(self.iid, **fields)

    def sync(self, runs=3):
        lt._MEMO.clear()
        return [cli("linear-sync") for _ in range(runs)]

    def release(self, stands):
        lt._MEMO.clear()   # a verb is a new process
        return cli("linear-release", self.card, "--stands", stands)

    def held_for_its_title(self):
        self.edit(title=AGENT)
        self.person(title=HUMAN)
        steps = self.sync(1)
        assert self.state == (lo.CONFLICT, "person_edit title"), steps

    def sent(self, op):
        return [v for o, v in self.fake.requests[self.start:] if o == op]


def _own(board, tmp_path, monkeypatch):
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())   # readable stores
    monkeypatch.setattr(cards, "FakeLinear", Answers)
    b = Board(tmp_path, monkeypatch, on=board == "person_edits", extra=BOARDS.get(board, "").replace(SEND, ""))
    return Card(b.fake, b.card, b.iid, 75)


def _persons(board, tmp_path, monkeypatch):
    fake = Answers()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + BOARDS[board], encoding="utf-8")
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with kb.connect_closing() as conn:
        card = _candidate(conn)
    return Card(fake, card, NATIVE, 0)


KINDS = {"own": _own, "persons": _persons}
ALL = [(kind, board) for kind in KINDS for board in BOARDS] + [("own", "person_edits")]   # refused beside a person's issue


@pytest.fixture(params=ALL, ids="-".join)
def c(request, tmp_path, monkeypatch, all_assignees_spawnable):
    kind, board = request.param
    card = KINDS[kind](board, tmp_path, monkeypatch)
    card.kind, card.board, card.monkeypatch = kind, board, monkeypatch
    return card


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_release_ends_the_hold(c, stands):
    c.held_for_its_title()
    c.records.clear()
    c.sync()
    assert c.state == (lo.CONFLICT, "person_edit title") and not c.records
    step = c.release(stands)
    assert step["exit"] == 0, step
    steps = c.sync()
    title = AGENT if stands == "agent" else HUMAN
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (title, c.priority), (title, 2)), (step, steps)
    (record,) = c.records.values()
    assert record["metadata"]["card"]["title"] == title


# --- what else moved while the card was held ---------------------------------------------------------------------------

@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_priority_the_hold_does_not_name_never_goes_over_the_persons_unsaid(c, stands):
    """The person moves the priority after the hold was made. An agent release sends the board's over it and says so."""
    c.held_for_its_title()
    c.person(priority=1)
    c.records.clear()
    step = c.release(stands)
    assert step["exit"] == 0, step
    steps = c.sync()
    decided = c.board != "person_edits"   # there a release decides what its hold names, and the poll imports the rest
    if stands == "agent" and decided:
        assert "over Linear's: title and priority" in step["stdout"]
        assert (c.local, c.live) == ((AGENT, c.priority), (AGENT, {75: 2, 0: 0}[c.priority])), steps
    else:
        assert "priority" not in step["stdout"]
        assert (c.local[1], c.live[1]) == (LOCAL[1], 1), steps
    assert c.state == (lo.CONFIRMED, None), steps


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_priority_only_the_board_moved(c, stands):
    """Ours was 2 on both sides, so the board's goes out. Of a person's issue the lost record alone said that 2 was theirs from the
    start: the release decides on it, and says so."""
    c.held_for_its_title()
    c.edit(priority=10)
    c.records.clear()
    step = c.release(stands)
    assert step["exit"] == 0, step
    steps = c.sync()
    if stands == "agent":
        assert c.kind == "own" and c.board == "person_edits" or "over Linear's: title and priority" in step["stdout"], step
    local, bucket = (LOCAL[2], 2) if (c.kind, stands) == ("persons", "person") else (10, 4)
    assert (c.state, c.local[1], c.live[1]) == ((lo.CONFIRMED, None), local, bucket), (step, steps)


@pytest.mark.parametrize("theirs", [0, 1])
def test_the_persons_priority_stands_with_their_text_when_the_board_moved_its_own(c, theirs):
    """0 is what the board had confirmed of an untouched card of a person's issue: it looks as if nobody had moved Linear's."""
    c.held_for_its_title()
    c.person(priority=theirs)
    c.edit(priority=10)
    c.records.clear()
    step = c.release("person")
    assert step["exit"] in (0, 3), step
    if c.board == "person_edits":   # both changed it and the hold does not name it: a hold of its own
        assert c.sync() and c.state == (lo.CONFLICT, f"person_edit priority local=10 linear={theirs}")
        assert c.live == (HUMAN, theirs)
        assert c.release("person")["exit"] == 0
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (HUMAN, LOCAL[theirs]), (HUMAN, theirs)), (step, steps)


def test_a_hold_of_the_priority_ends_too(c):
    title, issue_title = c.local[0], c.live[0]
    c.edit(priority=10)
    c.person(priority=1)
    steps = c.sync(1)
    assert c.state == (lo.CONFLICT, "person_edit priority local=10 linear=1"), steps
    c.records.clear()
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: priority\n" in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (title, 10), (issue_title, 4)), steps


# --- a status that differs: only the lost record said whose move it was -------------------------------------------------

def _status_differs(c):
    c.held_for_its_title()
    with kb.connect_closing() as conn, kb.write_txn(conn):   # out of intake: Linear's first state is no answer any more
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (c.card,))
    c.person(state="state-done")
    c.records.clear()


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_status_that_differs_is_never_sent_unsaid_and_ends_when_both_agree(c, stands):
    _status_differs(c)
    step = c.release(stands)
    assert step["exit"] == 2 and "linear_status_request" in step["stderr"], step
    assert c.state[0] == lo.CONFLICT and c.sent("IssueUpdate") == [] and c.fake.issues[c.iid]["state"] == "state-done"
    c.person(state="state-ready")
    c.sync()
    if c.state[0] == lo.CONFLICT:
        assert c.state[1] == "person_edit title"
        step = c.release(stands)
        assert step["exit"] == 0, step
    steps = c.sync()
    title = AGENT if stands == "agent" else HUMAN
    assert (c.state, c.local[0], c.live[0]) == ((lo.CONFIRMED, None), title, title), (step, steps)


@pytest.mark.parametrize("c", [("own", board) for board in (*BOARDS, "person_edits")], indirect=True, ids="-".join)
def test_an_agent_release_of_the_status_and_then_of_the_title_ends_it(c):
    _status_differs(c)
    assert c.release("agent")["exit"] == 2
    assert c.state == (lo.CONFLICT, f"status_request local=ready linear=Done{lo.LOST}")
    step = c.release("agent")
    assert step["exit"] == 0 and "the agent's status stands" in step["stdout"], step
    steps = c.sync()
    assert c.state == (lo.CONFLICT, "person_edit title") and c.live[0] == HUMAN, steps   # asked about, not written over
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: title" in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.live[0], c.fake.issues[c.iid]["state"]) == ((lo.CONFIRMED, None), AGENT, "state-ready"), steps


@pytest.mark.parametrize("c", [("own", board) for board in BOARDS], indirect=True, ids="-".join)
@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_priority_never_confirmed_is_still_the_releases_once_the_status_was_asked_about(c, stands):
    """The first release writes the record, and with it goes the last sign that nobody can tell whose Linear's priority is."""
    _status_differs(c)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM kanban_linear_out_text WHERE card = ? AND field IN ('priority', 'linears_priority')", (c.card,))
    c.person(priority=1)
    assert c.release(stands)["exit"] == 2 and len(c.records) == 1
    c.person(state="state-ready")
    steps = c.sync()
    assert c.live == (HUMAN, 1) and c.sent("IssueUpdate") == [], steps   # neither is written over unasked
    step = c.release(stands)
    assert step["exit"] == 0 and ("over Linear's: title and priority" in step["stdout"]) == (stands == "agent"), step
    steps = c.sync()
    local, live = ((AGENT, 75), (AGENT, 2)) if stands == "agent" else ((HUMAN, LOCAL[1]), (HUMAN, 1))
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), local, live), steps


@pytest.mark.parametrize("c", [("own", board) for board in ("plain", "house-voice", "person_edits")], indirect=True, ids="-".join)
@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_link_sent_since_the_record_was_lost_is_no_record_and_is_kept(c, stands):
    c.records.clear()
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="bravo card", body="")
        kb.link_tasks(conn, parent, c.card, kind="derived-from")
    c.sync()
    c.held_for_its_title()
    (record,) = c.records.values()
    assert "card" not in record["metadata"]
    step = c.release(stands)
    assert step["exit"] == 0, step
    steps = c.sync()
    title = AGENT if stands == "agent" else HUMAN
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (title, 75), (title, 2)), steps
    (record,) = c.records.values()
    assert list(record["metadata"]["links"]) == [f"{parent}>{c.card}"] and record["metadata"]["card"]["title"] == title


# --- when the record cannot go back --------------------------------------------------------------------------------------

@pytest.mark.parametrize("seen", ["later_page", "foreign"])
def test_no_record_is_written_over_one_that_may_be_there(c, seen):
    c.held_for_its_title()
    kept = dict(c.records)
    if seen == "later_page":
        c.fake.later_page = True
    else:
        c.records.clear()
        url = f"{lt.URL_ROOT}synthetic-other/t_00000009"
        c.records[url] = {**next(iter(kept.values())), "url": url}
    before = dict(c.records)
    step = c.release("agent")
    assert step["exit"] == 2 and "card_attachments_unproven" in step["stderr"], step
    assert c.records == before and c.state == (lo.CONFLICT, "person_edit title") and c.live[0] == HUMAN
    if seen == "later_page":
        c.fake.later_page = False
        assert c.release("agent")["exit"] == 0


def test_a_refused_record_write_leaves_the_hold_and_the_next_release_ends_it(c):
    c.held_for_its_title()
    c.records.clear()
    c.fake.refuse_record = 1
    step = c.release("agent")
    assert step["exit"] == 2 and "AttachmentCreate: not applied" in step["stderr"], step
    assert c.state == (lo.CONFLICT, "person_edit title") and c.live[0] == HUMAN
    assert c.release("agent")["exit"] == 0
    steps = c.sync()
    assert (c.state, c.live[0]) == ((lo.CONFIRMED, None), AGENT), steps


def test_a_text_that_may_not_go_into_a_record_does_not_keep_the_hold(c):
    c.edit(body="alpha step")
    assert c.sync(1)[0]["exit"] == 0
    c.edit(body="alpha step two")
    c.person(description=LINE)
    c.sync(1)
    assert c.state[0] == lo.CONFLICT
    c.records.clear()
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: description" in step["stdout"], step
    assert LINE not in str(c.records)
    if c.kind == "own":   # a person's issue with such a text is held again until they correct it, as with the record there
        steps = c.sync()
        assert (c.state, c.fake.issues[c.iid]["description"]) == ((lo.CONFIRMED, None), "alpha step two"), steps


@pytest.mark.parametrize("c", [("persons", board) for board in BOARDS], indirect=True, ids="-".join)
@pytest.mark.parametrize("stands,priority", [("agent", (0, 0)), ("person", (70, 2))])
def test_a_first_priority_nothing_is_left_to_tell_by_goes_with_the_release(c, stands, priority):
    """Of a card settled before ``linears_priority`` existed nobody can tell that Linear's is the one it was taken in with."""
    c.held_for_its_title()
    _settled_before_the_field(c.card)
    c.records.clear()
    step = c.release(stands)
    assert step["exit"] == 0 and ("over Linear's: title and priority" in step["stdout"]) == (stands == "agent"), step
    steps = c.sync()
    assert (c.state, (c.local[1], c.live[1])) == ((lo.CONFIRMED, None), priority), steps


# --- a large board's receipt without a record --------------------------------------------------------------------------------

LARGE = pytest.mark.parametrize("c", [("own", "large"), ("persons", "large")], indirect=True, ids="-".join)


def _receipt_alone(c):
    """Our title landed, its read-back was lost, and then the record."""
    up = _deaf(c)
    c.edit(title=AGENT)
    assert c.sync(1)[0]["exit"] == 3 and c.live[0] == AGENT
    up()
    c.records.clear()


@LARGE
def test_a_receipt_without_a_record_asks_about_no_status_nobody_moved(c):
    """Prism 4e5900ece3da: an issue a person created keeps the state it was taken in with, and the new record goes out."""
    _receipt_alone(c)
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, c.priority), (AGENT, 2)), steps
    assert len(c.records) == 1


@LARGE
@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_release_ends_a_hold_beside_a_receipt_without_a_record(c, stands):
    _receipt_alone(c)
    c.person(title=HUMAN)
    steps = c.sync()
    assert c.state == (lo.CONFLICT, "person_edit title"), steps
    step = c.release(stands)
    assert step["exit"] == 0, step
    steps = c.sync()
    title = AGENT if stands == "agent" else HUMAN
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (title, c.priority), (title, 2)), steps


@LARGE
def test_a_status_the_person_did_move_is_asked_about_beside_a_receipt_without_a_record(c):
    _receipt_alone(c)
    c.person(state="state-done")
    steps = c.sync()
    assert c.state == (lo.CONFLICT, f"status_request local={'ready' if c.kind == 'own' else 'triage'} linear=Done"), steps
    assert c.fake.issues[c.iid]["state"] == "state-done"
