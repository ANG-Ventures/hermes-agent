"""t_e11befad: the priority of a card taken in from a person's Linear issue, on a board without ``person_edits``.

Prism raised these on hermes-agent#2282 for ``person_edits`` boards; the code is the plain path's. From 5 on (t_3b8eaee7):
such a card ends settled, or in one hold a release can end, also after its record on the issue was lost. Offline: the
recorded GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli.kanban_linear_transport import linear_id
from tests.hermes_cli.linear_fake import PERSON, RewritingLinear
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board, _candidate, _native, _record
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


class Linear(RewritingLinear):
    refuse_record = 0   # the next N record writes are refused

    def _AttachmentCreate(self, v):
        if self.refuse_record:
            self.refuse_record -= 1
            return {"attachmentCreate": None}, "synthetic attachment write failure"
        return super()._AttachmentCreate(v)


REAL = '        real_text: {approved_ref: "12345678901234567"}\n'
BOARDS = {"plain": "", "house-voice": REAL + "        recovery_checkpoint: true\n",   # as that live board has it
          "large": REAL + "        enrollment_profile: large\n        send: deferred\n"}


@pytest.fixture(params=BOARDS)
def bound(request, tmp_path, monkeypatch, all_assignees_spawnable):
    """``(fake, card)``: a confirmed native card, local priority 0, the person's issue in bucket 2."""
    fake = Linear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + BOARDS[request.param], encoding="utf-8")
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with kb.connect_closing() as conn:
        card = _candidate(conn)
    assert _state(card) == (0, lo.CONFIRMED, None)
    assert _record(fake)["native_kept"] == {"status": "Todo", "priority": 2}
    return fake, card


def _state(card):
    """``(local priority, outbound state, hold reason)``."""
    with kb.connect_closing() as conn:
        row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
        return kb.get_task(conn, card).priority, lo.card_state(conn, card), row and row[0]


def _edit(card, **fields):
    with kb.connect_closing() as conn:
        kb.edit_task(conn, card, **fields)


def _settle():
    return [cli("linear-sync") for _ in range(3)]


# --- 1. 6dfb7e8ae898, ad64efd72966, 6c4758401dc9 ---------------------------------------------------------------------

def test_an_agent_release_sends_the_boards_priority_over_the_persons(bound):
    fake, card = bound
    _edit(card, title="bravo charlie card")
    fake.person_edit(NATIVE, title="charlie card", priority=1)
    assert cli("linear-sync")["exit"] == 3
    assert _state(card) == (0, lo.CONFLICT, "person_edit title priority local=0 linear=1")
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    steps = _settle()
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 0), steps
    assert _state(card) == (0, lo.CONFIRMED, None)


def test_an_agent_release_stands_when_its_record_write_is_lost(bound):
    fake, card = bound
    _edit(card, title="bravo charlie card")
    fake.person_edit(NATIVE, title="charlie card", priority=1)
    assert cli("linear-sync")["exit"] == 3
    fake.refuse_record = 99
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0   # one that is not deferred sends at once
    cli("linear-sync")
    assert fake.issues[NATIVE]["priority"] == 0 and _record(fake)["native_kept"]["priority"] == 2
    fake.refuse_record = 0
    if _state(card)[1] == lo.CONFLICT:   # but for a large board, any send that landed by half is held
        assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 0


def test_a_board_that_takes_an_import_back_before_its_record_sends_its_own(bound):
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    fake.refuse_record = 99
    cli("linear-sync")
    fake.refuse_record = 0
    assert _state(card)[:2] == (90, lo.PENDING)
    _edit(card, priority=0)
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 0


# --- 2. c6bad851ed2b -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("lost", ["read", "record"])
def test_a_second_priority_after_an_import_without_its_record_is_imported(bound, lost):
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    fake.fail_read, fake.refuse_record = (99, 0) if lost == "read" else (0, 99)
    cli("linear-sync")
    fake.fail_read = fake.refuse_record = 0
    assert _state(card)[:2] == (90, lo.PENDING)
    fake.person_edit(NATIVE, priority=3)
    steps = _settle()
    assert _state(card) == (40, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 3 and "IssueUpdate" not in fake.ops()


# --- 3. acb034911f44 -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("lost,outages", [("read", 1), ("record", 2)])
def test_a_priority_put_back_after_an_import_without_its_record_is_imported(bound, lost, outages):
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    fake.fail_read, fake.refuse_record = (99, 0) if lost == "read" else (0, 99)
    cli("linear-sync")
    assert _state(card)[:2] == (90, lo.PENDING)
    fake.person_edit(NATIVE, priority=2)
    if outages == 2:
        cli("linear-sync")
    fake.fail_read = fake.refuse_record = 0
    steps = _settle()
    assert _state(card) == (70, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 2 and "IssueUpdate" not in fake.ops()


# --- 4. 607862f9b251 -------------------------------------------------------------------------------------------------

def _lose_the_record(fake):
    fake.issues[NATIVE]["attachments"].clear()


@pytest.mark.parametrize("stands", ["agent", "person"])
@pytest.mark.parametrize("agreed,moved", [(None, None), (1, None), (None, 0)], ids=["never", "agreed", "moved"])
def test_a_boards_priority_is_held_when_the_record_was_lost(bound, agreed, moved, stands):
    """Only the lost record said whether the confirmed bucket was ever Linear's: that of an untouched card is the board's
    alone, and Linear may have it by a person's later move (``moved``, Prism 558e2ac5ca1f). So nothing is sent over it."""
    fake, card = bound
    if agreed is not None:
        fake.person_edit(NATIVE, priority=agreed)
        assert cli("linear-sync")["exit"] == 0
        assert _state(card) == (90, lo.CONFIRMED, None)
    _lose_the_record(fake)
    if moved is not None:
        fake.person_edit(NATIVE, priority=moved)
    theirs = fake.issues[NATIVE]["priority"]
    _edit(card, priority=10)
    steps = _settle()
    assert _state(card) == (10, lo.CONFLICT, f"person_edit priority local=10 linear={theirs}"), steps
    assert fake.issues[NATIVE]["priority"] == theirs and "IssueUpdate" not in fake.ops()
    assert cli("linear-release", card, "--stands", stands)["exit"] == 0
    steps = _settle()
    local, bucket = (10, 4) if stands == "agent" else ({0: 0, 1: 90, 2: 70}[theirs], theirs)
    assert _state(card) == (local, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == bucket


def test_a_lost_record_leaves_the_priority_of_an_untouched_card(bound):
    fake, card = bound
    _lose_the_record(fake)
    assert cli("linear-sync")["exit"] == 0
    with kb.connect_closing() as conn, kb.write_txn(conn):
        lo.mark_card(conn, card)
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert _record(fake)["native_kept"] == {"status": "Todo", "priority": 2}
    assert fake.issues[NATIVE]["priority"] == 2 and "IssueUpdate" not in fake.ops()


def _release(card, stands):
    step = cli("linear-release", card, "--stands", stands)
    assert step["exit"] == 0, step
    return _settle()


# --- 5. the board raises the priority of an untouched card, the person sets "No priority" -----------------------------

@pytest.mark.parametrize("stands,local,bucket", [("agent", 10, 4), ("person", 0, 0)])
def test_one_release_ends_the_hold_of_a_priority_set_to_none(bound, stands, local, bucket):
    fake, card = bound
    fake.person_edit(NATIVE, priority=0)
    _edit(card, priority=10)
    cli("linear-sync")
    assert _state(card) == (10, lo.CONFLICT, "person_edit priority local=10 linear=0")
    steps = _release(card, stands)
    assert _state(card) == (local, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == bucket


# --- 6. the record is lost, then the person changes the priority ------------------------------------------------------

@pytest.mark.parametrize("agreed", [None, 3], ids=["untouched", "agreed"])
def test_a_priority_changed_after_the_record_was_lost_is_imported(bound, agreed):
    fake, card = bound
    if agreed is not None:
        fake.person_edit(NATIVE, priority=agreed)
        assert cli("linear-sync")["exit"] == 0
        assert _state(card) == (40, lo.CONFIRMED, None)
    _lose_the_record(fake)
    fake.person_edit(NATIVE, priority=1)
    steps = _settle()
    assert _state(card) == (90, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 1 and "IssueUpdate" not in fake.ops()


def test_another_edit_after_the_record_was_lost_leaves_the_priority_of_an_untouched_card(bound):
    fake, card = bound
    _lose_the_record(fake)
    fake.person_edit(NATIVE)
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert _record(fake)["native_kept"] == {"status": "Todo", "priority": 2}
    assert "IssueUpdate" not in fake.ops()


# --- 7. the record is lost, then the board changes the title ----------------------------------------------------------

def test_a_title_changed_after_the_record_was_lost_is_sent(bound):
    fake, card = bound
    _lose_the_record(fake)
    _edit(card, title="bravo charlie card")
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 2)


@pytest.mark.parametrize("stands", ["agent", "person"])
def test_a_title_both_changed_after_the_record_was_lost_ends_by_one_release(bound, stands):
    fake, card = bound
    _lose_the_record(fake)
    _edit(card, title="bravo charlie card")
    fake.person_edit(NATIVE, title="charlie card")
    steps = _settle()
    assert _state(card)[1:] == (lo.CONFLICT, "person_edit title"), steps
    assert fake.issues[NATIVE]["title"] == "charlie card" and "IssueUpdate" not in fake.ops()
    steps = _release(card, stands)
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["title"] == ("bravo charlie card" if stands == "agent" else "charlie card")


@pytest.mark.parametrize("theirs", [None, 0], ids=["never", "moved"])
def test_a_title_and_a_priority_the_board_changed_after_the_record_was_lost_wait_for_a_release(bound, theirs):
    """The priority as in ``test_a_boards_priority_is_held_when_the_record_was_lost``: a title beside it lets nothing out."""
    fake, card = bound
    _lose_the_record(fake)
    if theirs is not None:
        fake.person_edit(NATIVE, priority=theirs)
    _edit(card, title="bravo charlie card", priority=10)
    live = fake.issues[NATIVE]["priority"]
    steps = _settle()
    assert _state(card) == (10, lo.CONFLICT, f"person_edit priority local=10 linear={live}"), steps
    assert "IssueUpdate" not in fake.ops()
    steps = _release(card, "agent")
    assert _state(card) == (10, lo.CONFIRMED, None), steps
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 4)


def test_a_title_only_the_person_changed_after_the_record_was_lost_is_imported(bound):
    fake, card = bound
    _lose_the_record(fake)
    fake.person_edit(NATIVE, title="charlie card")
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, card).title == "charlie card"
    assert "IssueUpdate" not in fake.ops()


# --- 8. the person puts the first priority back while the card is held ------------------------------------------------

def test_an_agent_release_sends_the_boards_priority_over_the_first_one_put_back(bound):
    fake, card = bound
    _edit(card, title="bravo charlie card")
    fake.person_edit(NATIVE, title="charlie card", priority=1)
    assert cli("linear-sync")["exit"] == 3
    fake.person_edit(NATIVE, priority=2)
    steps = _release(card, "agent")
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 0)


def test_an_agent_release_of_a_priority_the_board_took_back_sends_it(bound):
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    _edit(card, priority=10)
    cli("linear-sync")
    assert _state(card)[1] == lo.CONFLICT
    _edit(card, priority=0)
    fake.person_edit(NATIVE, priority=2)
    steps = _release(card, "agent")
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 0


# --- 9. the person sets the board's own priority, its record write is refused, then they put the first one back -------

@pytest.mark.parametrize("settled", ["now", "before the field"])   # the second: 5586c6bf1209, see 10
def test_a_first_priority_put_back_after_an_unrecorded_import_of_the_boards_own_is_imported(bound, settled):
    fake, card = bound
    if settled != "now":
        _settled_before_the_field(card)
    fake.person_edit(NATIVE, priority=0)
    fake.refuse_record = 99
    cli("linear-sync")
    fake.refuse_record = 0
    assert _state(card)[:2] == (0, lo.PENDING)
    fake.person_edit(NATIVE, priority=2)
    steps = _settle()
    assert _state(card) == (70, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == 2 and "IssueUpdate" not in fake.ops()


# --- 10. Prism on hermes-agent#2379: a card settled before the field ``linears_priority`` existed, then its record is lost -

def _settled_before_the_field(card):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM kanban_linear_out_text WHERE card = ? AND field = ?", (card, lo.LINEARS_PRIORITY))


@pytest.mark.parametrize("agreed,theirs,local", [(3, 1, 90), (3, 3, 40), (None, 2, 70)], ids=["changed", "same", "untouched"])
def test_a_card_settled_before_the_field_existed_is_judged_by_its_confirmed_priority(bound, agreed, theirs, local):
    """52d4bdc555de. Of an untouched card nothing says any more that Linear's is its first one: it is imported too."""
    fake, card = bound
    if agreed is not None:
        fake.person_edit(NATIVE, priority=agreed)
        assert cli("linear-sync")["exit"] == 0
        assert _state(card) == (40, lo.CONFIRMED, None)
    _settled_before_the_field(card)
    _lose_the_record(fake)
    fake.person_edit(NATIVE, priority=theirs)
    steps = _settle()
    assert _state(card) == (local, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["priority"] == theirs and "IssueUpdate" not in fake.ops()


# --- 11. the record is lost, then the board changes the title and the person the priority -----------------------------

def test_a_title_sent_after_the_record_was_lost_leaves_the_persons_priority(bound):
    """c380244199a2"""
    fake, card = bound
    _lose_the_record(fake)
    _edit(card, title="bravo charlie card")
    fake.person_edit(NATIVE, priority=1)
    steps = _settle()
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["priority"]) == ("bravo charlie card", 1), steps
    assert _state(card) == (90, lo.CONFIRMED, None), steps


@pytest.mark.parametrize("bound", ["house-voice", "large"], indirect=True)   # the other one sends no such text
@pytest.mark.parametrize("edit", [{"body": "Second paragraph"}, {"title": "bravo charlie card"}], ids=["body", "title"])
def test_a_description_linear_stores_in_its_own_form_is_no_edit_after_the_record_was_lost(bound, edit):
    """1a6ade3f9039"""
    fake, card = bound
    _edit(card, body="# Heading\nFirst paragraph")
    assert _settle()[-1]["exit"] == 0
    stored = "# Heading\n\nFirst paragraph"
    assert fake.issues[NATIVE]["description"] == stored
    _lose_the_record(fake)
    _edit(card, **edit)
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["description"] == edit.get("body", stored)
    assert fake.issues[NATIVE]["title"] == edit.get("title", "alpha bravo card")


@pytest.mark.parametrize("title", [None, "bravo charlie card"], ids=["alone", "with a title"])
def test_a_status_linear_was_not_sent_before_the_record_was_lost_is_no_silent_confirm(bound, title):
    """4eeaaa03e04b: whose move Linear's state is went with the record, so it is asked, and nothing is written over it."""
    fake, card = bound
    _lose_the_record(fake)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (card,))
    if title:
        _edit(card, title=title)
    steps = _settle()
    assert _state(card) == (0, lo.CONFLICT, "status_request local=ready linear=Todo"), steps
    assert fake.issues[NATIVE]["state"] == "state-todo"
    fake.person_edit(NATIVE, state="state-ready")
    steps = _settle()
    assert _state(card) == (0, lo.CONFIRMED, None), steps
    assert fake.issues[NATIVE]["title"] == (title or "alpha bravo card")


# --- 12. whose priority the store keeps beside the confirmed one ------------------------------------------------------

def test_only_a_card_on_a_persons_issue_keeps_what_linear_had(bound):
    fake, card = bound
    with kb.connect_closing() as conn:
        other = kb.create_task(conn, title="delta card", assignee="coder", priority=40)
    assert cli("linear-sync")["exit"] == 0
    _settled_before_the_field(card)
    with kb.connect_closing() as conn:
        issue = linear_id(conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                                          (other,)).fetchone()[0])
    for iid in (NATIVE, issue):
        fake.person_edit(iid, priority=1)
    steps = _settle()
    assert _state(card) == _state(other) == (90, lo.CONFIRMED, None), steps
    with kb.connect_closing() as conn:
        assert [lo.confirmed_guard(conn, c, lo.LINEARS_PRIORITY) for c in (card, other)] == ["1", None]
