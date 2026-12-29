"""t_e11befad: the priority of a card taken in from a person's Linear issue, on a board without ``person_edits``.

Prism raised these on hermes-agent#2282 for ``person_edits`` boards; the code is the plain path's. Offline: the recorded
GraphQL fake, synthetic boards and text under ``tmp_path``.
"""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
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


def test_a_boards_priority_is_sent_when_the_record_was_lost(bound):
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    assert cli("linear-sync")["exit"] == 0
    assert _state(card) == (90, lo.CONFIRMED, None)
    _lose_the_record(fake)
    _edit(card, priority=10)
    steps = _settle()
    assert fake.issues[NATIVE]["priority"] == 4, steps
    assert _state(card) == (10, lo.CONFIRMED, None)
    assert _record(fake)["card"]["priority"] == 10


def test_a_priority_sent_before_its_new_record_was_refused_is_sent_once(bound):
    """The board's priority goes out ahead of the new record. Without that one, the next sync writes the record alone."""
    fake, card = bound
    fake.person_edit(NATIVE, priority=1)
    assert cli("linear-sync")["exit"] == 0
    _lose_the_record(fake)
    _edit(card, priority=10)
    fake.refuse_record = 1
    cli("linear-sync")
    assert _state(card) == (10, lo.PENDING, None) and not fake.issues[NATIVE]["attachments"]
    assert fake.issues[NATIVE]["priority"] == 4 and fake.ops().count("IssueUpdate") == 1
    step = cli("linear-sync")
    assert step["exit"] == 0 and _state(card) == (10, lo.CONFIRMED, None), step
    assert _record(fake)["card"]["priority"] == 10 and _record(fake)["native_kept"] == {"status": "Todo"}
    _settle()
    assert fake.issues[NATIVE]["priority"] == 4 and fake.ops().count("IssueUpdate") == 1


@pytest.mark.parametrize("stands,local,bucket", [("agent", 10, 4), ("person", 70, 2)])
def test_without_the_record_a_priority_never_agreed_on_is_held(bound, stands, local, bucket):
    """Only the lost record said that bucket 2 came with the issue: it may as well be a person's later move."""
    fake, card = bound
    _lose_the_record(fake)
    _edit(card, priority=10)
    _settle()
    assert _state(card) == (10, lo.CONFLICT, "readback_mismatch") and fake.issues[NATIVE]["priority"] == 2
    assert cli("linear-release", card, "--stands", stands)["exit"] == 0
    steps = _settle()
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
