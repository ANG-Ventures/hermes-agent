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

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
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
    board.lag = Lagging(board.fake, monkeypatch)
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
