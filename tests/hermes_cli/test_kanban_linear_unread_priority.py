"""t_989554ba: a priority send that landed in Linear and whose read-back was lost, on a board without ``person_edits``.

Prism 6e872cd593ad (hermes-agent#2282). Offline: the recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board, _candidate, _native, _record
from tests.hermes_cli.test_kanban_linear_native_priority import BOARDS, Linear, _edit, _state, bound  # noqa: F401
from tests.hermes_cli import test_kanban_linear_person_edits as cards
from tests.hermes_cli.test_kanban_linear_person_edits import Board
from tests.hermes_cli.test_kanban_linear_person_edits_one_rule import _deaf
from tests.hermes_cli.test_kanban_linear_person_edits_priority import _down
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SEND = "        send: deferred\n"   # ``Board`` writes it too


class Answers(Linear):
    """Each issue mutation answers with what a large board asks for: that reply is its receipt."""

    def _stored(self, iid):
        return {**super()._stored(iid), **{k: v for k, v in self._node(self.issues[iid]).items()
                                           if k in ("title", "priority", "state", "team")}}


class Native(Board):
    """The same card, on an issue a person created."""

    def __init__(self, tmp_path, monkeypatch, extra):
        self.monkeypatch, self.fake, self.iid = monkeypatch, Answers(), NATIVE
        _inject(monkeypatch, self.fake)
        _board(tmp_path, monkeypatch, creators=[PERSON])
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + extra + SEND, encoding="utf-8")
        _native(self.fake)
        assert cli("linear-sync")["exit"] == 0
        with kb.connect_closing() as conn:
            self.card = _candidate(conn)
        self.edit("--priority", "75")
        assert self.sync()["exit"] == 0
        self.start = len(self.fake.requests)


@pytest.fixture(params=[(kind, name) for kind in ("ours", "native") for name in BOARDS], ids="-".join)
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    """A confirmed card, priority 75 and bucket 2."""
    kind, name = request.param
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())   # readable stores
    monkeypatch.setattr(cards, "FakeLinear", Answers)
    extra = BOARDS[name].replace(SEND, "")
    board = Native(tmp_path, monkeypatch, extra) if kind == "native" else Board(tmp_path, monkeypatch, on=False, extra=extra)
    board.large = name == "large"
    assert (board.local[2], board.issue[2], board.state, board.held) == (75, 2, lo.CONFIRMED, [])
    return board


def _unread(b, lost):
    """The board sets 10. Linear has it, and the board hears nothing, or only that Linear took it."""
    up = _down(b, landed=True) if lost == "reply" else _deaf(b)
    b.edit("--priority", "10")
    b.sync()
    up()
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 4, lo.PENDING, [])


LOST = pytest.mark.parametrize("lost", ["read", "reply"])


def _settle(b):
    return [b.sync() for _ in range(3)]


@LOST
def test_a_priority_the_board_takes_back_after_an_unread_send_reaches_linear(b, lost):
    _unread(b, lost)
    b.edit("--priority", "75")
    for _ in range(3):
        step = b.sync()
        assert step["exit"] == 0 and (b.local[2], b.issue[2], b.state, b.held) == (75, 2, lo.CONFIRMED, []), step
    assert not b.rows("SELECT 1 FROM task_events WHERE kind = 'reprioritized' AND actor_profile LIKE 'linear:%'")


@LOST
def test_a_priority_a_person_sets_after_the_board_took_its_own_back(b, lost):
    """Linear had said that it took 10: both sides changed that. Else nothing says so, and only the person changed 75."""
    _unread(b, lost)
    b.edit("--priority", "75")
    b.fake.person_edit(b.iid, priority=1)
    steps = _settle(b)
    if lost == "read":
        assert b.held == ["person_edit priority local=75 linear=1"] and (b.local[2], b.issue[2]) == (75, 1), steps
    else:
        assert (b.local[2], b.issue[2], b.state, b.held) == (90, 1, lo.CONFIRMED, []), steps


@pytest.mark.parametrize("theirs,local", [(2, 70), (1, 90)], ids=["the_old_one", "another"])
def test_a_priority_a_person_sets_after_an_unread_send_is_never_sent_over(b, theirs, local):
    """Linear said that it took the board's, so a person had that one before them, as after a send that was read back."""
    _unread(b, "read")
    b.fake.person_edit(b.iid, priority=theirs)
    steps = _settle(b)
    if b.large:
        assert b.held == [f"person_edit priority local=10 linear={theirs}"] and (b.local[2], b.issue[2]) == (10, theirs), steps
    else:
        assert (b.local[2], b.issue[2], b.state, b.held) == (local, theirs, lo.CONFIRMED, []), steps


def test_both_changed_the_priority_after_an_unread_send(b):
    _unread(b, "read")
    b.edit("--priority", "40")
    b.fake.person_edit(b.iid, priority=2)
    steps = _settle(b)
    assert b.held == ["person_edit priority local=40 linear=2"] and (b.local[2], b.issue[2]) == (40, 2), steps


def test_a_priority_linear_did_not_take_is_sent_again(b):
    """Prism 746f7c07c5c7: ``success: false`` with no error, and the read-back lost."""
    up = _deaf(b)
    with b.monkeypatch.context() as m:
        m.setattr(b.fake, "_IssueUpdate", lambda v: ({"issueUpdate": {"success": False}}, None))
        b.edit("--priority", "10")
        b.sync()
    up()
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 2, lo.PENDING, [])
    steps = _settle(b)
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 4, lo.CONFIRMED, []), steps


def test_a_priority_linear_took_beside_one_it_did_not(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism e5006b68b74b: in one request Linear takes this card's and answers ``success: false`` for another card's."""
    b = Board(tmp_path, monkeypatch, on=False)
    other = cards._id(cli("create", "bravo card", "--assignee", "lane-a", "--priority", "75", "--json"))
    assert b.sync()["exit"] == 0
    up, take = _deaf(b), b.fake._IssueUpdate
    with monkeypatch.context() as m:
        m.setattr(b.fake, "_IssueUpdate", lambda v: take(v) if v["id"] == b.iid else ({"issueUpdate": {"success": False}}, None))
        b.edit("--priority", "10")
        assert b.run("edit", other, "--priority", "40")["exit"] == 0
        b.sync()
    up()
    (theirs,) = (i for i in b.fake.issues.values() if i["id"] != b.iid)
    assert (b.issue[2], theirs["priority"], b.state) == (4, 2, lo.PENDING)
    b.fake.person_edit(b.iid, priority=2)
    steps = _settle(b)
    assert (b.local[2], b.issue[2], theirs["priority"], b.held) == (70, 2, 3, []), steps


@pytest.mark.parametrize("fails", ["no_reply", "refused"])
def test_a_priority_linear_took_before_a_later_request_of_the_flush_failed(b, fails):
    """Prism 746f7c07c5c7 at 4c878ca52f6: the comment's index write fails after the priority was taken, and so does the
    read-back. The one cannot undo the other."""
    write, read, writes = b.fake._write_batch, b.fake._ReadBatch, []

    def lost(*_):
        raise OSError("synthetic outage")

    def index_fails(query, v):
        writes.append(query)
        if len(writes) == 1:
            return write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        if fails == "no_reply":
            lost()
        b.fake.fail_alias["AttachmentCreate"] = "synthetic refusal"
        return write(query, v)
    b.monkeypatch.setattr(b.fake, "_write_batch", index_fails)
    b.edit("--priority", "10")
    assert b.run("comment", b.card, "alpha comment")["exit"] == 0
    b.sync()
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    assert "issueUpdate" in writes[0] and "commentCreate" in writes[0] and "attachmentCreate" in writes[1]
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 4, lo.PENDING, [])
    b.fake.person_edit(b.iid, priority=2)
    start = len(b.fake.requests)
    steps = _settle(b)
    assert [v for op, v in b.fake.requests[start:] if op == "IssueUpdate"] == [], steps
    if b.large:
        assert b.held == ["person_edit priority local=10 linear=2"] and (b.local[2], b.issue[2]) == (10, 2), steps
    else:
        assert (b.local[2], b.issue[2], b.state, b.held) == (70, 2, lo.CONFIRMED, []), steps


def test_a_read_back_without_the_issue_is_an_unread_one(b):
    """Prism 746f7c07c5c7 at a3b5c364972: the reply is a good one and the issue is not in it."""
    read = b.fake._ReadBatch
    write = b.fake._write_batch

    def then_empty(query, v):
        reply = write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lambda v: ({"issues": {"nodes": []}, "comments": {"nodes": []}}, None))
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_empty)
    b.edit("--priority", "10")
    b.sync()
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 4, lo.PENDING, [])
    b.fake.person_edit(b.iid, priority=2)
    steps = _settle(b)
    if b.large:
        assert b.held == ["person_edit priority local=10 linear=2"] and (b.local[2], b.issue[2]) == (10, 2), steps
    else:
        assert (b.local[2], b.issue[2], b.state, b.held) == (70, 2, lo.CONFIRMED, []), steps


@pytest.mark.parametrize("read", [True, False], ids=["read_back", "unread"])
def test_a_title_sent_beside_a_persons_priority_leaves_it_out(b, read):
    """Prism 3fdcf8409151: the board's own priority is the confirmed one, so only the title goes out."""
    if read:
        b.edit("--priority", "10")
        b.sync()
    else:
        _unread(b, "read")
    b.fake.person_edit(b.iid, priority=1)
    start = len(b.fake.requests)
    b.edit("--title", "bravo charlie card")
    steps = _settle(b)
    sent = [sorted(v["input"]) for op, v in b.fake.requests[start:] if op == "IssueUpdate"]
    if b.large and not read:
        assert b.held == ["person_edit priority local=10 linear=1"] and (b.issue[2], sent) == (1, []), steps
    else:
        assert (b.local[2], b.issue[2], b.state, b.held, sent) == (90, 1, lo.CONFIRMED, [], [["title"]]), steps


@pytest.fixture
def stores(monkeypatch):
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())


def test_a_title_sent_beside_a_persons_priority_on_their_own_issue(stores, bound):   # noqa: F811
    """The same where the record still keeps Linear's first priority (``native_kept``): the board never sent one."""
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    start = len(fake.requests)
    _edit(card, title="bravo charlie card")
    steps = [cli("linear-sync") for _ in range(3)]
    assert [sorted(v["input"]) for op, v in fake.requests[start:] if op == "IssueUpdate"] == [["title"]], steps
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 1), steps
    assert _state(card) == (90, lo.CONFIRMED, None) and _record(fake)["native_kept"] == {"status": "Todo"}, steps


def test_a_first_record_whose_read_back_is_lost_sent_no_priority(tmp_path, monkeypatch, all_assignees_spawnable):
    """The record of a person's issue was lost and is written again: that says nothing of the priority Linear has."""
    b = Native(tmp_path, monkeypatch, "")
    b.fake.issues[NATIVE]["attachments"].clear()
    up = _deaf(b)
    b.edit("--priority", "10")
    b.sync()
    up()
    assert b.state == lo.PENDING and b.fake.issues[NATIVE]["attachments"]
    steps = _settle(b)
    assert (b.local[2], b.issue[2], b.state, b.held) == (10, 4, lo.CONFIRMED, []), steps
