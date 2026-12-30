"""t_e8b33dc7: a card is held, then its Linear issue loses our record. No sync puts the record back, for every flush skips a held
card, so ``linear-release --stands agent`` does it, for an issue of ours and for one a person created. ``--stands person`` is
refused: nothing says any more which of Linear's values a person set. Offline: the recorded GraphQL fake, synthetic boards and
text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_person_edits as cards
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_lost_record import SEND, Answers
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_native_priority import BOARDS
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, Board
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
TITLE_HELD = (lo.CONFLICT, "person_edit title")
SAME = "; the priority is the same on both sides"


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

    def set_status(self, status):
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, self.card))

    def agree(self):
        """A person's issue keeps the state it was taken in with, and beside a lost record that differs like any other."""
        with kb.connect_closing() as conn:
            self.person(state=f"state-{kb.get_task(conn, self.card).status}")

    def lose_record(self):
        """The hold for the title, both sides with one status, and no record any more."""
        self.held_for_its_title()
        self.agree()
        self.records.clear()
        self.start = len(self.fake.requests)

    def link(self):
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="bravo card", body="")
            kb.link_tasks(conn, parent, self.card, kind="derived-from")
        return f"{parent}>{self.card}"

    def refused(self, stands, code):
        """The release is refused with ``code``, nothing is sent and the hold stays."""
        records, issue, state = dict(self.records), dict(self.fake.issues[self.iid]), self.state
        start = len(self.fake.requests)
        step = self.release(stands)
        assert step["exit"] == 2 and f"linear-release: {code}: " in step["stderr"], step
        assert [op for op, _ in self.fake.requests[start:] if op not in ("Viewer", "Issue")] == []
        assert (self.records, self.fake.issues[self.iid], self.state) == (records, issue, state)
        return step["stderr"]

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
ALL = [(kind, board) for kind in KINDS for board in BOARDS]


@pytest.fixture(params=ALL, ids="-".join)
def c(request, tmp_path, monkeypatch, all_assignees_spawnable):
    kind, board = request.param
    card = KINDS[kind](board, tmp_path, monkeypatch)
    card.kind, card.board, card.monkeypatch = kind, board, monkeypatch
    return card


def test_an_agent_release_ends_the_hold(c):
    c.lose_record()
    c.sync()
    assert c.state == TITLE_HELD and not c.records
    step = c.release("agent")
    assert step["exit"] == 0, step
    steps = c.sync()
    bucket = {75: 2, 0: 0}[c.priority]
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, c.priority), (AGENT, bucket)), (step, steps)
    (record,) = c.records.values()
    assert record["metadata"]["card"]["title"] == AGENT and record["metadata"]["card"]["priority"] == c.priority


def test_a_person_release_is_refused_and_says_what_to_do(c):
    """Prism 5b93466d6dd4, 55f2c5cf7520 and 6a632b4aeef5: nothing of an issue without our record goes into the card."""
    c.lose_record()
    c.edit(priority=10)
    c.person(priority=0, description="alpha https://example.test/alpha", state="state-done")
    before = c.local
    for state in ("done", "agreed"):   # also after a release that was refused for the status
        if state == "agreed":
            c.agree()
        said = c.refused("person", person.LOST_RECORD)
        assert "lost our record" in said and "--stands agent" in said and "Edit the card" in said
        c.sync()
    assert c.local == before and (c.live, c.sent("IssueUpdate")) == ((HUMAN, 0), [])


# --- every refusal comes before the record -------------------------------------------------------------------------------

def test_a_status_that_differs_refuses_the_release_until_both_agree(c):
    c.lose_record()
    c.set_status("ready")
    c.person(state="state-done")
    assert "Linear: Done, board: Ready" in c.refused("agent", "linear_status_request")
    c.sync()
    assert c.records == {} and c.sent("IssueUpdate") == [] and c.fake.issues[c.iid]["state"] == "state-done"
    c.person(state="state-ready")
    c.sync()
    assert c.state == TITLE_HELD
    assert c.release("agent")["exit"] == 0
    steps = c.sync()
    assert (c.state, c.live[0], c.fake.issues[c.iid]["state"]) == ((lo.CONFIRMED, None), AGENT, "state-ready"), steps


@pytest.mark.parametrize("c", [("persons", board) for board in BOARDS], indirect=True, ids="-".join)
def test_the_state_a_persons_issue_was_taken_in_with_differs_too(c):
    """Prism 8cf8df3cf073: Linear's status is no baseline of its own, so nothing says that the person never moved it."""
    c.held_for_its_title()
    c.records.clear()
    assert "Linear: Todo, board: Triage" in c.refused("agent", "linear_status_request")
    c.agree()
    assert c.release("agent")["exit"] == 0
    steps = c.sync()
    assert (c.state, c.live[0], c.fake.issues[c.iid]["state"]) == ((lo.CONFIRMED, None), AGENT, "state-triage"), steps


@pytest.mark.parametrize("seen", ["later_page", "foreign"])
def test_no_record_is_written_over_one_that_may_be_there(c, seen):
    c.held_for_its_title()
    c.agree()
    kept = dict(c.records)
    if seen == "later_page":
        c.fake.later_page = True
    else:
        c.records.clear()
        url = f"{lt.URL_ROOT}synthetic-other/t_00000009"
        c.records[url] = {**next(iter(kept.values())), "url": url}
    assert "card_attachments_unproven" in c.refused("agent", "linear_conflict_unstable")
    if seen == "later_page":
        c.fake.later_page = False
        assert c.release("agent")["exit"] == 0


@pytest.mark.parametrize("c", [("own", "plain"), ("own", "house-voice")], indirect=True, ids="-".join)
def test_a_link_alone_on_a_first_page_refuses_the_release(c):
    """Prism fca19d87978d: the two reads show a text, and more attachments are to come."""
    c.records.clear()
    c.link()
    c.sync()
    c.held_for_its_title()
    assert ["card" in r["metadata"] for r in c.records.values()] == [False]
    node = type(c.fake)._node

    def more(self, i):
        got = node(self, i)
        got["attachments"] = {**got["attachments"], "pageInfo": {"hasNextPage": True}}
        return got
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(c.fake), "_node", more)
        c.refused("agent", "linear_conflict_unstable")
    assert c.state == TITLE_HELD


def test_an_edit_between_the_last_two_reads_refuses_the_release(c):
    c.lose_record()
    node, reads = type(c.fake)._node, []

    def moved(self, i):
        reads.append(i["id"])
        return {**node(self, i), **({"title": "a third title"} if len(reads) > 3 else {})}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(c.fake), "_node", moved)
        assert "issue_not_stable" in c.refused("agent", "linear_conflict_unstable")
    assert len(reads) == 4


def test_a_card_that_is_not_included_refuses_the_release(c):
    c.lose_record()
    included = lo.included
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lo, "included", lambda conn, card: card != c.card and included(conn, card))
        assert "card_not_included" in c.refused("agent", "linear_conflict_unstable")


@pytest.mark.parametrize("landed", [False, True], ids=["not_landed", "reply_lost"])
def test_a_record_write_that_fails_leaves_the_hold_and_only_an_agent_release(c, landed):
    """Prism 5b93466d6dd4: a release that stopped after its write leaves a record that says nothing of whose anything is."""
    c.lose_record()
    c.edit(priority=10)
    c.person(priority=0)
    create = type(c.fake)._AttachmentCreate

    def fails(self, v):
        if landed:
            create(self, v)
        return {"attachmentCreate": None}, "synthetic attachment write failure"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(c.fake), "_AttachmentCreate", fails)
        step = c.release("agent")
    assert step["exit"] == 2 and "linear_conflict_unstable" in step["stderr"] and len(c.records) == landed, step
    steps = c.sync()
    assert c.state == TITLE_HELD and (c.local[1], c.live) == (10, (HUMAN, 0)), steps
    c.refused("person", person.LOST_RECORD)
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: title and priority\n" in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, 10), (AGENT, 4)), steps


# --- what the release says ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("theirs,confirmed", [(1, True), (0, True), (2, True), (1, False)])
def test_the_priority_is_named_whatever_the_hold_names(c, theirs, confirmed):
    """Of a person's issue 0 is what the board had confirmed, so it looks as if nobody had moved Linear's."""
    c.lose_record()
    if not confirmed:
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM kanban_linear_out_text WHERE card = ? AND field IN ('priority', 'linears_priority')", (c.card,))
    c.person(priority=theirs)
    bucket = {75: 2, 0: 0}[c.priority]
    step = c.release("agent")
    said = f"title{SAME}" if theirs == bucket else "title and priority"
    assert step["exit"] == 0 and f"over Linear's: {said}\n" in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, c.priority), (AGENT, bucket)), steps


def test_a_hold_of_the_priority_ends_too(c):
    title, issue_title = c.local[0], c.live[0]
    c.edit(priority=10)
    c.person(priority=1)
    steps = c.sync(1)
    assert c.state == (lo.CONFLICT, "person_edit priority local=10 linear=1"), steps
    c.agree()
    c.records.clear()
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: priority\n" in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (title, 10), (issue_title, 4)), steps


DEFERRED = pytest.mark.parametrize("c", [*(("own", board) for board in BOARDS), ("persons", "large")], indirect=True, ids="-".join)


@DEFERRED   # elsewhere the release is sent at once
def test_an_edit_after_the_release_is_held_and_not_written_over(c):
    c.lose_record()
    assert c.release("agent")["exit"] == 0
    c.person(title="a third title")
    steps = c.sync()
    assert c.state == TITLE_HELD and c.live[0] == "a third title", steps


@DEFERRED
def test_a_move_after_the_release_is_asked_about(c):
    c.lose_record()
    c.set_status("ready")
    c.agree()
    assert c.release("agent")["exit"] == 0
    c.person(state="state-done")
    steps = c.sync()
    lost = "" if c.board == "large" else lo.LOST   # its record says that both had one status at the release
    assert c.state == (lo.CONFLICT, f"status_request local=ready linear=Done{lost}"), steps
    assert c.fake.issues[c.iid]["state"] == "state-done" and c.live[0] == HUMAN
    if lost:
        step = c.release("agent")
        assert step["exit"] == 0 and "the agent's status stands" in step["stdout"], step
    else:
        c.agree()
    steps = c.sync()
    assert (c.state, c.live[0], c.fake.issues[c.iid]["state"]) == ((lo.CONFIRMED, None), AGENT, "state-ready"), steps


def test_comments_that_waited_do_not_keep_a_released_card_back(c):
    """Prism 4a1cf7ccf258: more of them than one batch takes, all older than the release."""
    c.lose_record()
    with kb.connect_closing() as conn:
        for n in range(lt.BATCH + 1):
            kb.add_comment(conn, c.card, "lane-a", f"alpha note {n}")
    assert c.release("agent")["exit"] == 0
    steps = c.sync()
    assert (c.state, c.live[0]) == ((lo.CONFIRMED, None), AGENT), steps
    (record,) = c.records.values()
    assert record["metadata"]["card"]["title"] == AGENT and len(c.fake.comments) == lt.BATCH + 1


def test_a_card_edited_to_what_linear_has_gets_a_whole_record_again(c):
    """What the refused person release asks for."""
    c.lose_record()
    c.edit(title=HUMAN)
    step = c.release("agent")
    assert step["exit"] == 0 and "title" not in step["stdout"], step
    steps = c.sync()
    assert (c.state, c.local[0], c.live[0]) == ((lo.CONFIRMED, None), HUMAN, HUMAN), steps
    (record,) = c.records.values()
    card = record["metadata"]["card"]
    assert (card["title"], card["status"], card["priority"]) == (HUMAN, "ready" if c.kind == "own" else "triage", c.priority)


def test_a_text_that_may_not_go_into_a_record_does_not_keep_the_hold(c):
    c.edit(body="alpha step")
    assert c.sync(1)[0]["exit"] == 0
    c.edit(body="alpha step two")
    c.person(description=LINE)
    c.sync(1)
    assert c.state[0] == lo.CONFLICT
    c.agree()
    c.records.clear()
    step = c.release("agent")
    assert step["exit"] == 0 and "over Linear's: description" in step["stdout"], step
    assert LINE not in str(c.records)
    if c.kind == "own":   # a person's issue with such a text is held again until they correct it, as with the record there
        steps = c.sync()
        assert (c.state, c.fake.issues[c.iid]["description"]) == ((lo.CONFIRMED, None), "alpha step two"), steps


@pytest.mark.parametrize("c", [("own", "plain"), ("own", "house-voice")], indirect=True, ids="-".join)
def test_a_link_sent_since_the_record_was_lost_is_no_record_and_is_kept(c):
    c.records.clear()
    link = c.link()
    c.sync()
    c.held_for_its_title()
    (record,) = c.records.values()
    assert "card" not in record["metadata"]
    c.refused("person", person.LOST_RECORD)
    step = c.release("agent")
    assert step["exit"] == 0, step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, 75), (AGENT, 2)), steps
    (record,) = c.records.values()
    assert list(record["metadata"]["links"]) == [link] and record["metadata"]["card"]["title"] == AGENT


@pytest.mark.parametrize("c", [("own", "person_edits")], indirect=True, ids="-".join)
@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_person_edits_board_has_no_such_release(c, stands):
    """Prism 498197e6bf85: there a release decides what its hold names, and nothing would name the priority."""
    c.lose_record()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM kanban_linear_out_text WHERE card = ? AND field = 'priority'", (c.card,))
    c.person(priority=1)
    assert "Nothing changed" in c.refused(stands, person.LOST_PERSON_EDITS)
    c.sync()
    assert c.state == TITLE_HELD and (c.local, c.live) == ((AGENT, 75), (HUMAN, 1))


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
def test_a_receipt_without_a_record_asks_about_a_status_that_differs_only(c):
    """Prism 4e5900ece3da: that of a person's issue does from the start, and nothing says any more that they never moved it."""
    _receipt_alone(c)
    steps = c.sync()
    if c.kind == "persons":
        assert c.state == (lo.CONFLICT, "status_request local=triage linear=Todo") and not c.records, steps
        c.refused("agent", "linear_status_request")
        c.agree()
        steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, c.priority), (AGENT, 2)), steps
    assert len(c.records) == 1


@LARGE
def test_an_agent_release_ends_a_hold_beside_a_receipt_without_a_record(c):
    _receipt_alone(c)
    c.agree()
    c.person(title=HUMAN)
    steps = c.sync()
    assert c.state == TITLE_HELD, steps
    c.refused("person", person.LOST_RECORD)
    step = c.release("agent")
    assert step["exit"] == 0, step
    steps = c.sync()
    assert (c.state, c.local, c.live) == ((lo.CONFIRMED, None), (AGENT, c.priority), (AGENT, {75: 2, 0: 0}[c.priority])), steps


@LARGE
def test_a_status_the_person_did_move_is_asked_about_beside_a_receipt_without_a_record(c):
    _receipt_alone(c)
    c.person(state="state-done")
    steps = c.sync()
    assert c.state == (lo.CONFLICT, f"status_request local={'ready' if c.kind == 'own' else 'triage'} linear=Done"), steps
    assert c.fake.issues[c.iid]["state"] == "state-done"
