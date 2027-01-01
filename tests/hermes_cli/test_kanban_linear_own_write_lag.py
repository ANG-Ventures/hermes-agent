"""t_c1caab00: reads of Linear that are older than our own accepted write.

2026-12-30 09:00:26Z one batch moved five cards' status and each was held ``person_edit status`` until an operator released
it. Each receipt had the status that Linear showed afterwards, and Linear's history has no other writer, so the read that was
compared with it was from before the write. One sender is enough for that: a flush reads, sends and reads back under the
board's one sync lock. Real SQLite, real verbs, the recorded GraphQL fake with a replica that is behind; made-up text, no
network.
"""
from __future__ import annotations

import contextlib
import copy
import json
import sys
from datetime import datetime, timezone

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_quota as lq, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import PERSON, linear_markdown
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, Board

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
READS = ("ReadBatch", "Issue", "Issues", "Comment", "StatusMoves", "IssueNativeObservation")
LARGE = "        enrollment_profile: large\n"


class Lagging:
    """``fake`` behind a read replica. From the next write request on, ``behind`` reads answer from before that write."""

    def __init__(self, fake, monkeypatch):
        self.fake, self.behind, self.old, self.answer = fake, 0, None, fake._answer
        keys = ("id", "title", "description", "priority", "state", "team", "updatedAt")
        monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in keys})
        monkeypatch.setattr(fake, "_answer", self._answer)

    def _answer(self, url, body, headers, timeout):
        op = json.loads(body)["operationName"]
        if self.behind and self.old is None and op == "WriteBatch":
            self.old = copy.deepcopy(self.fake.issues)
        if op not in READS or self.old is None:
            return self.answer(url, body, headers, timeout)
        now, self.fake.issues = self.fake.issues, self.old
        try:
            return self.answer(url, body, headers, timeout)
        finally:
            self.fake.issues = now
            self.behind -= 1
            if not self.behind:
                self.old = None


@pytest.fixture(params=["split", "large"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    """A confirmed card, blocked on both sides, on a board with the default board's profile (``split``)."""
    split = request.param == "split"
    board = Board(tmp_path, monkeypatch, split=split, real=True, on=False, extra="" if split else LARGE)
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,) * 4)   # as many read-backs as live
    board.lag, board.late = Lagging(board.fake, monkeypatch), 1   # seconds between Linear's last change and now
    monkeypatch.setattr(lq, "now", lambda: datetime(2026, 12, 16, 10, tzinfo=timezone.utc).timestamp() + board.fake._tick + board.late)
    _set(board, "blocked")
    assert board.sync()["exit"] == 0 and _state(board) == ("blocked", "state-blocked", lo.CONFIRMED, [])
    return board


def _state(b):
    (local,), = b.rows("SELECT status FROM tasks WHERE id = ?", b.card)
    return local, b.fake.issues[b.iid]["state"], b.state, b.held


def _set(b, status):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, b.card))


def _no_record(b):
    """The next issue write lands and its record, in a request of its own as for a long text, does not: the receipt stays."""
    split = lt.LinearTransport._write_requests
    b.monkeypatch.setattr(lt.LinearTransport, "_write_requests", lambda self, queued, order: [
        request for n in order for request in split(self, queued, [n])])
    b.fake.fail_alias["AttachmentCreate"] = "synthetic failure"


def test_a_status_we_sent_is_not_a_persons_edit_while_reads_are_behind(b):
    """The live fault: nobody but this app wrote, and only one sender did."""
    _set(b, "ready")
    b.lag.behind = 4   # every read-back of the batch
    step = b.sync()
    assert b.lag.behind == 0 and _state(b) == ("ready", "state-ready", lo.PENDING, []), step
    assert b.sync()["exit"] == 0 and _state(b) == ("ready", "state-ready", lo.CONFIRMED, [])
    assert b.rows("SELECT * FROM kanban_linear_out_issue_ack") == []
    assert b.run("claim", b.card)["exit"] == 0


def test_a_claim_that_reads_behind_the_syncs_write_waits_and_sends_nothing(b):
    """The second sender, a claim door seconds after the sync: refused as pending, never as a conflict."""
    _set(b, "ready")
    b.lag.behind = 5   # the read-backs and the claim's own read
    b.sync()
    n = len(b.sent("IssueUpdate"))
    assert b.run("claim", b.card)["exit"] != 0 and b.lag.behind == 0
    assert _state(b) == ("ready", "state-ready", lo.PENDING, []) and len(b.sent("IssueUpdate")) == n
    assert b.run("claim", b.card)["exit"] == 0


def test_a_title_we_sent_is_not_a_persons_edit_while_reads_are_behind(b):
    b.edit("--title", AGENT)
    b.lag.behind = 4
    assert b.sync()["exit"] == 3 and b.lag.behind == 0 and (b.state, b.held) == (lo.PENDING, [])
    assert b.sync()["exit"] == 0 and b.local[0] == b.issue[0] == AGENT


def test_a_read_that_shows_our_status_and_not_yet_our_record_is_no_conflict(b):
    _set(b, "ready")
    attach = b.fake._AttachmentCreate

    def then_behind(v):
        b.lag.old, b.lag.behind = copy.deepcopy(b.fake.issues), 4
        return attach(v)
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_AttachmentCreate", then_behind)
        step = b.sync()
    assert b.lag.behind == 0 and _state(b) == ("ready", "state-ready", lo.PENDING, []), step
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED


@pytest.mark.parametrize("theirs", ["blocked", "done"])
def test_a_persons_move_after_our_write_is_asked_about_and_not_written_over(b, theirs):
    """Also back to the status before our write, which the record that did not land still has."""
    _set(b, "ready")
    _no_record(b)
    assert b.sync()["exit"] == 3 and _state(b) == ("ready", "state-ready", lo.PENDING, [])
    b.fake.person_edit(b.iid, state=f"state-{theirs}")
    n = len(b.sent("IssueUpdate"))
    assert b.sync()["exit"] == 3 and b.held == [f"status_request local=ready linear={theirs.capitalize()}"]
    assert b.fake.issues[b.iid]["state"] == f"state-{theirs}" and len(b.sent("IssueUpdate")) == n
    b.fake.person_edit(b.iid, state="state-ready")
    assert b.sync()["exit"] == 0 and _state(b) == ("ready", "state-ready", lo.CONFIRMED, [])


def test_the_board_can_follow_a_persons_move_after_our_write(b):
    """The receipt names a status that neither side has any more: it must not keep the card pending for good."""
    _set(b, "ready")
    _no_record(b)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, state="state-blocked")
    _set(b, "blocked")
    b.edit("--title", AGENT)
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("blocked", "state-blocked", lo.CONFIRMED, []) and b.issue[0] == AGENT, step


def test_a_persons_title_after_our_write_is_still_held(b):
    _set(b, "ready")
    _no_record(b)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.issue[0] == HUMAN


@pytest.mark.parametrize("late,edit,held", [
    (299, "status", []), (301, "status", ["status_request local=ready linear=Blocked"]),
    (299, "title", []), (301, "title", ["person_edit title"])])
def test_the_wait_for_a_late_read_ends(b, late, edit, held):
    """From 300 seconds after our write on, what Linear shows is taken as what it holds."""
    _set(b, "ready") if edit == "status" else b.edit("--title", AGENT)
    b.lag.behind = 5   # the read-backs, and the next run's own read
    b.sync()
    assert b.lag.behind == 1 and (b.state, b.held) == (lo.PENDING, [])
    (at,), = b.rows("SELECT updated_at FROM linear_in_watermarks WHERE field = 'written'")
    b.monkeypatch.setattr(lq, "now", lambda: datetime.fromisoformat(at).timestamp() + late)
    n = len(b.sent("IssueUpdate"))
    assert b.run("claim", b.card)["exit"] != 0 and b.lag.behind == 0
    assert b.held == held and len(b.sent("IssueUpdate")) == n


def test_a_board_edit_between_the_issue_write_and_its_record_is_no_conflict(b):
    """2026-12-30 02:39 PST: a new card's body was edited while its create went out. The card was held ``readback_mismatch``
    with its receipt left, and could not be claimed until an operator released it."""
    card = _id(b.run("create", "new card", "--body", "first note", "--assignee", "lane-a", "--json"))
    attach = b.fake._AttachmentCreate

    def after_an_edit(v):
        with contextlib.closing(kb.connect()) as conn:
            assert kb.edit_task(conn, card, body="second note")
        return attach(v)

    def look():
        with contextlib.closing(kb.connect()) as conn:
            return lo.card_state(conn, card), b.held, len(b.rows("SELECT * FROM kanban_linear_out_issue_ack"))
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_AttachmentCreate", after_an_edit)
        step = b.sync()
    assert look() == (lo.PENDING, [], 1), step
    step = b.sync()
    issue, = (i for i in b.fake.issues.values() if i["title"] == "new card")
    record, = (a["metadata"] for u, a in issue["attachments"].items() if u.endswith(card))
    assert step["exit"] == 0 and look() == (lo.CONFIRMED, [], 0), step
    assert issue["description"] == record["card"][lt._WIRE_BODY] == "second note"
    assert b.run("claim", card)["exit"] == 0


def test_a_persons_move_after_a_write_of_the_title_alone_is_not_written_over(b):
    """Prism 09c91419ea2b: the record still has the status they moved it back to, the receipt of the title has the later one."""
    _set(b, "ready")
    b.fake.person_edit(b.iid, state="state-ready")
    b.edit("--title", AGENT)
    _no_record(b)
    assert b.sync()["exit"] == 3 and b.rows("SELECT written, status FROM kanban_linear_out_issue_ack") == [("title", "Ready")]
    b.fake.person_edit(b.iid, state="state-blocked")
    n = len(b.sent("IssueUpdate"))
    assert b.sync()["exit"] == 3 and b.held == ["status_request local=ready linear=Blocked"]
    assert b.fake.issues[b.iid]["state"] == "state-blocked" and len(b.sent("IssueUpdate")) == n
    # Prism 574a453aa3ca: a listed person's move is judged against the receipt too, so it is taken and not undone
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    step = b.sync()
    assert f"applied as linear:{PERSON}" in step["stdout"] and _state(b)[:2] == ("blocked", "state-blocked"), step
    assert b.sync()["exit"] == 0 and _state(b) == ("blocked", "state-blocked", lo.CONFIRMED, [])


@pytest.mark.parametrize("record", [True, False], ids=["with_record", "first_record_lost"])
@pytest.mark.parametrize("theirs,held", [("done", ["status_request local=blocked linear=Done"]), ("blocked", [])])
def test_a_move_between_the_judged_read_and_the_sends_own_is_not_written_over(b, record, theirs, held):
    """Prism cb7fcbd96e4c: a flush of one card reads again before it sends. That read is judged by the same rule."""
    card, iid = b.card, b.iid
    if record:
        _set(b, "ready")
    else:
        card = _id(b.run("create", "new card", "--body", "first note", "--assignee", "lane-a", "--json"))
    _no_record(b)
    assert b.sync()["exit"] == 3
    (iid, status), = b.rows("SELECT linear_id, status FROM kanban_linear_out_issue_ack")
    assert status == "Ready"
    answer, reads = b.fake._Issue, []

    def moved_after_the_first(v):
        got = copy.deepcopy(answer(v))
        reads.append(v)
        if len(reads) == 1:
            b.fake.person_edit(iid, state=f"state-{theirs}")
        return got
    with contextlib.closing(kb.connect()) as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (card,))
        lt._MEMO.clear()
        tr = lo.linear_gate(conn).transport.bind(conn)
        n = len(b.sent("IssueUpdate"))
        with b.monkeypatch.context() as m:
            m.setattr(b.fake, "_Issue", moved_after_the_first)
            out = lo.flush(conn, card, tr)
    assert len(reads) > 1 and len(b.sent("IssueUpdate")) == n, out
    assert b.fake.issues[iid]["state"] == f"state-{theirs}" and b.held == held, out


def test_a_late_look_at_who_moved_a_card_settles_nothing(b):
    """Prism 3e98b0893ca1: it shows the status from before our write, with its history entry, and a person has just moved the
    card back to that one."""
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    old, answer = (copy.deepcopy(b.fake.issues), copy.deepcopy(b.fake.moves)), b.fake._StatusMoves
    _set(b, "ready")
    _no_record(b)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, state="state-blocked")

    def late(v):
        now = b.fake.issues, b.fake.moves
        b.fake.issues, b.fake.moves = old
        try:
            return answer(v)
        finally:
            b.fake.issues, b.fake.moves = now
    n = len(b.sent("IssueUpdate"))
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_StatusMoves", late)
        step = b.sync()
    assert len(b.sent("IssueUpdate")) == n and b.fake.issues[b.iid]["state"] == "state-blocked", step
    assert b.held == ["status_request local=ready linear=Blocked"], step
    step = b.sync()
    assert f"applied as linear:{PERSON}" in step["stdout"] and _state(b)[:2] == ("blocked", "state-blocked"), step


# --- a small board: no receipt of its issue writes (t_e67f0ca8) ---------------------------------------------------------

@pytest.fixture(params=["inline", "deferred"])
def small(request, tmp_path, monkeypatch, all_assignees_spawnable):
    """A confirmed scheduled card on a board as house-voice is: ``real_text`` and a recovery checkpoint, no large profile."""
    board = Board(tmp_path, monkeypatch, real=True, on=False, send=request.param if request.param == "deferred" else None,
                  extra="        recovery_checkpoint: true\n")
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,) * 4)
    board.lag = Lagging(board.fake, monkeypatch)
    monkeypatch.setattr(lq, "now", lambda: datetime(2026, 12, 16, 10, tzinfo=timezone.utc).timestamp() + board.fake._tick + 1)
    board.inline = request.param == "inline"
    with contextlib.closing(kb.connect()) as conn:
        assert kb.schedule_task(conn, board.card, reason="synthetic", until="2099-01-01T00:00:00Z")
    assert board.sync()["exit"] == 0 and _state(board) == ("scheduled", "state-scheduled", lo.CONFIRMED, [])
    return board


def _verb(b, *argv):
    """The verb and the send of what it wrote: its own, or the next sync's."""
    step = b.run(*argv)
    assert step["exit"] == 0, step
    return step if b.inline else b.sync()


@pytest.mark.parametrize("shown", ["nothing", "issue", "record"])
def test_a_finished_card_is_not_held_while_reads_are_behind(small, shown):
    """The live fault (HV-84, 2026-12-30 16:00 PST): a comment, 25 seconds later the card is done, and no read-back shows
    all of it yet."""
    b = small
    _verb(b, "comment", b.card, "synthetic note")
    assert b.state == lo.CONFIRMED
    b.fake._tick += 25
    node = b.fake._node

    def behind(issue):
        old, now = node(b.lag.old[b.iid]) if b.lag.old else None, node(issue)
        return now if old is None else {**now, "attachments": old["attachments"]} if shown == "issue" else {
            **old, "attachments": now["attachments"]}
    if shown == "nothing":
        b.lag.behind = 4
        step = _verb(b, "complete", b.card, "--summary", "synthetic")
        assert b.lag.behind == 0
    else:
        with b.monkeypatch.context() as m:
            b.lag.old = copy.deepcopy(b.fake.issues)
            m.setattr(b.fake, "_answer", b.lag.answer)
            m.setattr(b.fake, "_node", behind)
            m.setattr(b.fake, "_stored", lambda iid: type(b.fake)._stored(b.fake, iid))
            step = _verb(b, "complete", b.card, "--summary", "synthetic")
        b.lag.old = None
    assert _state(b) == ("done", "state-done", lo.PENDING, []), step
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []), step


def test_a_text_linear_rewrote_is_not_held_while_only_our_record_is_behind(small):
    """The issue shows the new description in Linear's own form, the record still has the source of the one before."""
    b, node, update = small, small.fake._node, small.fake._IssueUpdate
    text = "# Synthetic\nalpha_beta step"
    assert linear_markdown(text) != text
    record = copy.deepcopy(b.fake.issues[b.iid]["attachments"])

    def rewritten(v):
        inp = v["input"]
        return update({**v, "input": {**inp, "description": linear_markdown(inp["description"])}} if "description" in inp else v)
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", rewritten)
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_node", lambda issue: node({**issue, "attachments": record}))
        step = _verb(b, "edit", b.card, "--body", text)
    assert (b.state, b.held) == (lo.PENDING, []) and b.issue[1] == linear_markdown(text), step
    step = b.sync()
    assert step["exit"] == 0 and (b.state, b.held) == (lo.CONFIRMED, []), step


@pytest.mark.parametrize("late,edit,held", [(299, "status", []), (299, "title", []), (301, "title", ["person_edit title"])])
def test_a_small_boards_next_run_that_reads_behind_sends_nothing(small, late, edit, held):
    b = small
    _verb(b, "edit", b.card, "--title", AGENT)
    old = copy.deepcopy(b.fake.issues)
    _verb(b, "edit", b.card, "--title", "alpha card three")
    assert b.state == lo.CONFIRMED
    (at,), = b.rows("SELECT updated_at FROM linear_in_watermarks WHERE field = 'written'")
    b.monkeypatch.setattr(lq, "now", lambda: datetime.fromisoformat(at).timestamp() + late)
    if edit == "status":
        _set(b, "ready")
    else:
        with contextlib.closing(kb.connect()) as conn:
            assert kb.edit_task(conn, b.card, title="alpha card four")
    old[b.iid]["title"] = "alpha card"
    b.lag.old, b.lag.behind, n = old, 99, len(b.sent("IssueUpdate"))
    step = b.sync()
    assert b.held == held and len(b.sent("IssueUpdate")) == n and b.state != lo.CONFIRMED, step


@pytest.mark.parametrize("late", [False, True], ids=["seen", "read_behind"])
@pytest.mark.parametrize("ours,theirs,held", [
    (("edit", "--title", AGENT), {"title": HUMAN}, "person_edit title"),
    (("edit", "--title", AGENT), {"description": "bravo step"}, "person_edit title body"),
    (("complete", "--summary", "synthetic"), {"state": "state-blocked"}, "status_request local=done linear=Blocked")],
    ids=["title", "body", "status"])
def test_a_persons_change_right_after_our_write_on_a_small_board_is_held(small, ours, theirs, held, late):
    """In the same window, between our write and its read-back. While reads are behind it is not known, and nothing is sent."""
    b, write = small, small.fake._write_batch
    _verb(b, "comment", b.card, "synthetic note")

    def then_person(query, v):
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        reply = write(query, v)
        b.fake.person_edit(b.iid, **theirs)
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_person)
    b.lag.behind = 4 if late else 0
    step = _verb(b, ours[0], b.card, *ours[1:])
    now = [] if late else [held if "state" in theirs else "readback_mismatch"]
    assert b.lag.behind == 0 and b.held == now and b.state == (lo.PENDING if late else lo.CONFLICT), step
    n = len(b.sent("IssueUpdate"))
    step = b.sync()
    seen = "person_edit body" if "description" in theirs else held   # our title is in Linear, and known to be ours
    assert b.held == ([seen] if late else now) and len(b.sent("IssueUpdate")) == n, step
    assert {k: b.fake.issues[b.iid][k] for k in theirs} == theirs


def _writes(b):
    return [op for op, _ in b.fake.requests if op.endswith(("Create", "Update", "Archive", "Unarchive"))]


def _behind(b, *argv):
    """The verb's send lands and every read-back of it is from before it."""
    b.lag.behind = 4
    _verb(b, *argv)
    assert b.lag.behind == 0 and (b.state, b.held) == (lo.PENDING, [])


@contextlib.contextmanager
def _old_record(b, record, after=0):
    """Every read shows the issue as it is, with ``record`` in place of ours. ``after`` that many more writes."""
    node, after = b.fake._node, len(_writes(b)) + after
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_node", lambda issue: node(
            {**issue, "attachments": record} if issue["id"] == b.iid and len(_writes(b)) >= after else issue))
        yield


def _record(b):
    return copy.deepcopy(b.fake.issues[b.iid]["attachments"])


def _sends_nothing(b):
    n = len(_writes(b))
    step = b.sync()
    assert len(_writes(b)) == n and (b.state, b.held) == (lo.PENDING, []), step


def test_a_persons_undo_of_a_title_is_not_written_over_while_we_wait(small):
    """Prism 00fd4f4ce8ce. Once our record shows, the title from before our write is known to be theirs."""
    b, record = small, _record(small)
    old = b.issue[0]
    _behind(b, "edit", b.card, "--title", AGENT)
    b.fake.person_edit(b.iid, title=old)
    with _old_record(b, record):
        _sends_nothing(b)
    n = len(_writes(b))
    step = b.sync()
    assert b.held == ["person_edit title"] and b.issue[0] == old and len(_writes(b)) == n, step


def test_a_move_back_after_a_write_without_a_status_is_not_written_over(small):
    """Prism 07e12df0753f: Ready came from both sides, our write is of the title alone, and the old record says Blocked."""
    b = small
    _set(b, "blocked")
    assert b.sync()["exit"] == 0
    record = _record(b)
    _set(b, "ready")
    b.fake.person_edit(b.iid, state="state-ready")
    with _old_record(b, record):
        with contextlib.closing(kb.connect()) as conn:
            assert kb.edit_task(conn, b.card, title=AGENT)
        b.sync()
        assert _state(b) == ("ready", "state-ready", lo.PENDING, []) and b.issue[0] == AGENT
        assert "stateId" not in b.sent("IssueUpdate")[-1]["input"]
        b.fake.person_edit(b.iid, state="state-blocked")
        _sends_nothing(b)
    n = len(_writes(b))
    step = b.sync()
    assert b.held == ["status_request local=ready linear=Blocked"] and len(_writes(b)) == n, step
    assert b.fake.issues[b.iid]["state"] == "state-blocked"


@pytest.mark.parametrize("newer", [False, True], ids=["alone", "with_a_newer_comment"])
def test_a_confirmed_comment_stays_in_our_record_while_we_wait(small, newer):
    """Prism f2c062a2facb: a send on top of the old record would drop the comment's entry, and so would a new comment's."""
    b, record = small, _record(small)
    _verb(b, "comment", b.card, "synthetic note")
    assert b.state == lo.CONFIRMED

    def entries():
        return [set(a["metadata"]["comments"]) for a in b.fake.issues[b.iid]["attachments"].values()]
    (bound,) = entries()
    assert len(bound) == 1
    with _old_record(b, record, after=2):   # the issue and its record: what our send is put together from is current
        _verb(b, "complete", b.card, "--summary", "synthetic")
        assert _state(b) == ("done", "state-done", lo.PENDING, [])
        if newer:
            n = len(_writes(b))
            b.run("comment", b.card, "synthetic second note")
            with contextlib.closing(kb.connect()) as conn:
                assert kb.edit_task(conn, b.card, title=AGENT)   # the card's revision is now the newer one
            assert len(_writes(b)) == n
        _sends_nothing(b)
    assert entries() == [bound]
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []), step
    assert bound <= entries()[0] and len(entries()[0]) == 1 + newer and b.issue[0] == b.local[0]


def test_a_link_of_another_card_waits_for_our_record_too(small):
    """It lives in our record on the child's issue, which would be written on top of the old one."""
    b, record = small, _record(small)
    parent = _id(b.run("create", "parent card", "--assignee", "lane-a", "--json"))
    assert b.sync()["exit"] == 0
    with _old_record(b, record, after=2):
        _verb(b, "edit", b.card, "--title", AGENT)
        assert (b.state, b.held) == (lo.PENDING, [])
        n = len(_writes(b))
        assert b.run("link", parent, b.card)["exit"] == 0
        b.sync()
        assert len(_writes(b)) == n
    step = b.sync()
    (record,) = (a["metadata"] for a in b.fake.issues[b.iid]["attachments"].values())
    assert step["exit"] == 0 and list(record["links"]) == [f"{parent}>{b.card}"] and record["card"]["title"] == AGENT, step


def test_a_persons_move_back_is_not_written_over_while_our_record_is_behind(small):
    """Prism ac351b413e2f: the next run reads the issue moved back to Scheduled, with the record from before our Done."""
    b, record = small, _record(small)
    _behind(b, "complete", b.card, "--summary", "synthetic")
    b.fake.person_edit(b.iid, state="state-scheduled")
    with _old_record(b, record):
        _sends_nothing(b)
    n = len(_writes(b))
    step = b.sync()
    assert b.fake.issues[b.iid]["state"] == "state-scheduled" and len(_writes(b)) == n, step
    assert b.held == ["status_request local=done linear=Scheduled"] and b.state != lo.CONFIRMED, step
    b.fake.person_edit(b.iid, state="state-done")
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []), step
    assert b.rows("SELECT field FROM linear_in_watermarks WHERE field = 'unrecorded'") == []


def test_a_listed_persons_move_back_is_applied_once_our_record_shows(small):
    b = small
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    _set(b, "blocked")
    assert b.sync()["exit"] == 0
    record = _record(b)
    _set(b, "ready")
    b.lag.behind = 4
    assert b.sync()["exit"] == 3 and _state(b) == ("ready", "state-ready", lo.PENDING, [])
    b.fake.person_edit(b.iid, state="state-blocked")
    with _old_record(b, record):
        _sends_nothing(b)
    step = b.sync()
    assert f"applied as linear:{PERSON}" in step["stdout"] and _state(b)[:2] == ("blocked", "state-blocked"), step
    assert b.sync()["exit"] == 0 and _state(b) == ("blocked", "state-blocked", lo.CONFIRMED, [])


def test_a_board_change_while_we_wait_goes_out_after_it(small):
    """Also when it comes between our write and its read-back: the status Linear shows is then ours, no person's move."""
    b, record, write = small, _record(small), small.fake._write_batch

    def then_board(query, v):
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        reply = write(query, v)
        _set(b, "ready")
        return reply
    with _old_record(b, record):
        b.monkeypatch.setattr(b.fake, "_write_batch", then_board)
        _verb(b, "complete", b.card, "--summary", "synthetic")
        assert _state(b) == ("ready", "state-done", lo.PENDING, [])
        _sends_nothing(b)
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("ready", "state-ready", lo.CONFIRMED, []), step


def test_the_wait_for_our_record_ends(small):
    """The issue shows all we sent and the record never does. Nothing is sent, and after ``li.BEHIND_WITHIN`` the card is held;
    a release sends it again and waits anew."""
    b, clock, record = small, [lq.now()], _record(small)
    b.monkeypatch.setattr(lq, "now", lambda: clock[0])
    with _old_record(b, record):
        _verb(b, "complete", b.card, "--summary", "synthetic")
        assert _state(b) == ("done", "state-done", lo.PENDING, [])
        for wait in (100, 100, 99):
            clock[0] += wait
            _sends_nothing(b)
        clock[0] += 1
        n = len(_writes(b))
        step = b.sync()
        assert _state(b) == ("done", "state-done", lo.CONFLICT, ["readback_mismatch"]) and len(_writes(b)) == n, step
        assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
        b.sync()
        assert (b.state, b.held) == (lo.PENDING, []) and len(_writes(b)) > n
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []), step


def test_a_later_send_gets_a_wait_of_its_own(small):
    """The record of an earlier send came late: the send after it does not get what is left of its wait."""
    b, clock = small, [lq.now()]
    b.monkeypatch.setattr(lq, "now", lambda: clock[0])
    with _old_record(b, _record(b)):
        _verb(b, "edit", b.card, "--title", AGENT)
        assert (b.state, b.held) == (lo.PENDING, [])
    clock[0] += 400
    with _old_record(b, _record(b)):
        step = _verb(b, "complete", b.card, "--summary", "synthetic")
        assert _state(b) == ("done", "state-done", lo.PENDING, []), step


def _unread(b, *argv):
    """The verb's send is accepted, the issue and our record, and every read-back of it fails."""
    answer, n = b.fake._answer, len(_writes(b))

    def no_read(url, body, headers, timeout):
        if len(_writes(b)) > n and json.loads(body)["operationName"] in READS:
            raise TimeoutError("synthetic lost read")
        return answer(url, body, headers, timeout)
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_answer", no_read)
        step = _verb(b, *argv)
    assert (b.state, b.held) == (lo.PENDING, []), step


def test_a_move_back_is_not_written_over_after_a_failed_read_back(small):
    """Prism 367b36ba5326: no read-back told that our record is behind, and the next run reads the person's move beside the
    record from before our Done. Past ``li.BEHIND_WITHIN`` the card is held."""
    b, clock, record = small, [lq.now()], _record(small)
    b.monkeypatch.setattr(lq, "now", lambda: clock[0])
    _unread(b, "complete", b.card, "--summary", "synthetic")
    assert _state(b)[:2] == ("done", "state-done") and _record(b) != record
    b.fake.person_edit(b.iid, state="state-scheduled")
    with _old_record(b, record):
        for wait in (1, 298):
            clock[0] += wait
            _sends_nothing(b)
        clock[0] += 1
        n = len(_writes(b))
        step = b.sync()
        assert b.state == lo.CONFLICT and len(b.held) == 1 and len(_writes(b)) == n, step
    assert b.fake.issues[b.iid]["state"] == "state-scheduled"


def test_a_title_after_a_failed_read_back_is_taken_in_once_our_record_shows(small):
    """Prism 99df37d09006: our send was of the status alone, so a title changed since is theirs to import and no conflict."""
    b = small
    _unread(b, "complete", b.card, "--summary", "synthetic")
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert b.held == [] and b.local[0] == b.issue[0] == HUMAN, step
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []) and b.issue[0] == HUMAN, step


def test_a_move_back_beside_our_record_is_not_written_over_after_a_failed_read_back(small):
    b = small
    _unread(b, "complete", b.card, "--summary", "synthetic")
    b.fake.person_edit(b.iid, state="state-scheduled")
    n = len(b.sent("IssueUpdate"))
    for _ in range(2):
        step = b.sync()
        assert b.held == ["status_request local=done linear=Scheduled"] and len(b.sent("IssueUpdate")) == n, step
    assert b.fake.issues[b.iid]["state"] == "state-scheduled"


def test_a_failed_read_back_alone_costs_one_run(small):
    """Our record shows in the next run: it ends the wait, and a later comment's write of that record starts none."""
    b = small
    _unread(b, "complete", b.card, "--summary", "synthetic")
    step = b.sync()
    assert step["exit"] == 0 and _state(b) == ("done", "state-done", lo.CONFIRMED, []), step
    _verb(b, "comment", b.card, "synthetic note")
    assert b.state == lo.CONFIRMED and b.rows("SELECT field FROM linear_in_watermarks WHERE field = 'unrecorded'") == []
