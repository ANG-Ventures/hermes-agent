"""Linear backend B3 (t_4cd5ea54): a pending card's send never overwrites a person's newer priority in Linear.

Prism 8aff83cc2396 on #1108: a card edited while pending, a person sets the issue's priority in Linear, the next flush
sent ``IssueUpdate`` with the old local priority and confirmed. Priority is now decided as text is, in the one pre-read
decision both flushes use (``kanban_linear_out._before_send``) and in the send itself:

1. ``IssueUpdate`` carries priority only when the local priority differs from the one this board last wrote.
2. Linear moved and the local one did not: nothing of priority is sent; the card confirms; inbound imports it.
3. Both moved to different values: held as ``person_edit`` with both values in the conflict record; ``linear-release``
   either way.

Offline: W1's recorded GraphQL fake (``FakeLinear``). Synthetic boards in ``tmp_path``; no network, no credentials.
"""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_b2 import _fresh_process, _id, _linear_home
from tests.hermes_cli.test_kanban_linear_transport import (  # noqa: F401
    PERSON, FakeLinear, _rid, _transport, board)
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


def _updates(fake, since: int) -> list:
    return [v["input"] for op, v in fake.requests[since:] if op == "IssueUpdate"]


# --- Prism's repro: deferred board, and inline with Linear down then up ---------------------------------------------

@pytest.mark.parametrize("mode", ["deferred", "inline_down"])
def test_a_person_priority_set_while_the_card_is_pending_stays_in_linear_and_is_imported(
        tmp_path, monkeypatch, all_assignees_spawnable, mode):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred" if mode == "deferred" else None)
    tid = _id(cli("create", "alpha card", "--assignee", "lane-a", "--priority", "75", "--json"))
    _fresh_process(monkeypatch)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
    assert fake.issues[iid]["priority"] == 2

    if mode == "inline_down":
        real = fake.post
        fake.post = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("synthetic: down"))
    _fresh_process(monkeypatch)
    step = cli("edit", tid, "--title", "alpha card two")
    assert step["exit"] == 0, step
    if mode == "inline_down":
        assert "flush_failed" in step["stdout"], step
        fake.post = real
    fake.person_edit(iid, priority=1)                       # a person sets the priority in Linear

    _fresh_process(monkeypatch)
    n = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0
    sent = _updates(fake, n)
    assert sent and all("priority" not in u for u in sent), sent   # the title went, nothing of priority
    assert fake.issues[iid]["title"] == "alpha card two" and fake.issues[iid]["priority"] == 1
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED

    _fresh_process(monkeypatch)
    assert cli("linear-sync")["exit"] == 0                  # the inbound poll imports the person's value
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, tid).priority == 90 and lo.card_state(conn, tid) == lo.CONFIRMED
    assert fake.issues[iid]["priority"] == 1

    _fresh_process(monkeypatch)                             # imported = seen: a later local change sends, no hold
    assert cli("edit", tid, "--priority", "40")["exit"] == 0
    _fresh_process(monkeypatch)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED
    assert fake.issues[iid]["priority"] == 3


# --- both moved: held, both values kept, released either way --------------------------------------------------------

def _both_moved(board, fake, flush):
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid = _rid(board, "card", a)
    kb.edit_task(board, a, priority=40)                      # local: bucket 3
    fake.person_edit(iid, priority=1)                        # Linear: bucket 1
    n = len(fake.requests)
    out = flush(board, a, tr)
    assert (out.status, out.reason) == (lo.CONFLICT, "person_edit")
    assert _updates(fake, n) == [] and fake.issues[iid]["priority"] == 1   # nothing sent
    reason = board.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (a,)).fetchone()[0]
    assert reason == "person_edit priority local=40 linear=1"              # both values in the conflict record
    assert kb.get_task(board, a).priority == 40
    return tr, a, iid


_FLUSHES = {"single": lo.flush, "batch": lambda conn, card, tr: lo.flush_cards(conn, [card], tr)[card]}


@pytest.mark.parametrize("path", sorted(_FLUSHES))
def test_both_moved_is_held_and_release_person_takes_linears_value(board, path):
    fake = FakeLinear()
    tr, a, iid = _both_moved(board, fake, _FLUSHES[path])
    lo.clear_conflict(board, a, tr, stands="person")
    assert kb.get_task(board, a).priority == 90
    assert _FLUSHES[path](board, a, tr).status == lo.CONFIRMED
    assert fake.issues[iid]["priority"] == 1 and lo.card_state(board, a) == lo.CONFIRMED


@pytest.mark.parametrize("path", sorted(_FLUSHES))
def test_both_moved_is_held_and_release_agent_sends_the_local_value(board, path):
    fake = FakeLinear()
    tr, a, iid = _both_moved(board, fake, _FLUSHES[path])
    lo.clear_conflict(board, a, tr, stands="agent")
    n = len(fake.requests)
    assert _FLUSHES[path](board, a, tr).status == lo.CONFIRMED
    assert [u["priority"] for u in _updates(fake, n)] == [3]
    assert fake.issues[iid]["priority"] == 3 and kb.get_task(board, a).priority == 40


def test_release_person_of_a_text_hold_keeps_the_local_priority_linear_never_moved(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid = _rid(board, "card", a)
    kb.edit_task(board, a, title="alpha card two", priority=40)
    fake.person_edit(iid, title="bravo card")
    assert lo.flush(board, a, tr).reason == "person_edit"
    lo.clear_conflict(board, a, tr, stands="person")
    assert (kb.get_task(board, a).title, kb.get_task(board, a).priority) == ("bravo card", 40)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert (fake.issues[iid]["title"], fake.issues[iid]["priority"]) == ("bravo card", 3)


def test_a_create_without_its_record_is_never_updated_over_a_persons_priority(board):
    """No record = no priority this board can show it wrote: a differing one is refused, as differing text is."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    fake.lose.add("IssueCreate")
    lo.flush(board, a, tr)
    iid = _rid(board, "card", a)
    fake.issues[iid]["attachments"].clear()
    fake.person_edit(iid, priority=1)
    assert lo.flush(board, a, tr).status != lo.CONFIRMED and "IssueUpdate" not in fake.ops()
    assert fake.issues[iid]["priority"] == 1 and "unconfirmed_create_differs" in tr.last_refusal


def test_both_moved_to_the_same_bucket_is_not_a_conflict(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid = _rid(board, "card", a)
    kb.edit_task(board, a, priority=95)
    fake.person_edit(iid, priority=1)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert fake.issues[iid]["priority"] == 1


# --- neither moved: the request sequence is main's ------------------------------------------------------------------

# Recorded on main 4a58f9c1 with the same steps (single-card flush, then the batch flush).
MAIN_SINGLE = ["Issue", "Issue", "IssueUpdate", "AttachmentCreate", "Issue"]
MAIN_BATCH = ["ReadBatch", "IssueUpdate", "AttachmentCreate", "ReadBatch"]


def test_neither_moved_sends_the_same_requests_as_main_and_no_priority(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    b = kb.create_task(board, title="bravo card", body="", priority=75)
    assert lo.flush_cards(board, [a, b], tr) == {a: lo.Outcome(lo.CONFIRMED, "", 1, 1),
                                                 b: lo.Outcome(lo.CONFIRMED, "", 1, 1)}
    kb.edit_task(board, a, title="alpha card two")
    n = len(fake.requests)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert fake.ops()[n:] == MAIN_SINGLE
    kb.edit_task(board, b, title="bravo card two")
    m, h = len(fake.requests), len(fake.http)
    assert lo.flush_cards(board, [b], tr)[b].status == lo.CONFIRMED
    assert fake.http[h:] == ["ReadBatch", "WriteBatch", "ReadBatch"]
    assert fake.ops()[m:] == MAIN_BATCH
    assert all("priority" not in u for u in _updates(fake, n))
    assert {fake.issues[_rid(board, "card", c)]["priority"] for c in (a, b)} == {lt.out_priority(75)}


# --- round 2 (Prism 177076a3b91b, 6fc7e6d59077, bde097d694fe): one baseline, the last accepted Linear bucket --------

def _synced_card(tmp_path, monkeypatch, fake, priority=75):
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    tid = _id(cli("create", "alpha card", "--assignee", "lane-a", "--priority", str(priority), "--json"))
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
    assert fake.issues[iid]["priority"] == 2
    return tid, iid


def _sync(expect: int = 0) -> dict:
    lt._MEMO.clear()
    step = cli("linear-sync")
    assert step["exit"] == expect, step
    return step


def _local(tid):
    with contextlib.closing(kb.connect()) as conn:
        return kb.get_task(conn, tid).priority, lo.card_state(conn, tid)


def test_prism_177076_a_title_only_flush_after_an_import_keeps_the_persons_latest_priority(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    fake.person_edit(iid, priority=1)
    _sync()
    assert _local(tid) == (90, lo.CONFIRMED)                 # imported
    assert cli("edit", tid, "--title", "alpha card two")["exit"] == 0
    fake.person_edit(iid, priority=2)                        # the person goes back to the old bucket
    n = len(fake.requests)
    _sync()
    assert all("priority" not in u for u in _updates(fake, n)), _updates(fake, n)
    assert fake.issues[iid]["priority"] == 2 and fake.issues[iid]["title"] == "alpha card two"
    _sync()
    assert _local(tid) == (70, lo.CONFIRMED) and fake.issues[iid]["priority"] == 2


def test_prism_6fc7e6_release_person_of_a_priority_hold_takes_linears_value_even_the_old_bucket(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    assert cli("edit", tid, "--priority", "40")["exit"] == 0
    fake.person_edit(iid, priority=1)
    _sync(3)                                                 # held: both moved
    assert _local(tid) == (40, lo.CONFLICT) and fake.issues[iid]["priority"] == 1
    fake.person_edit(iid, priority=2)                        # back to the bucket this board last accepted
    n = len(fake.requests)
    lt._MEMO.clear()
    step = cli("linear-release", tid, "--stands", "person")
    assert step["exit"] == 0, step
    assert _updates(fake, n) == [] and fake.issues[iid]["priority"] == 2
    assert _local(tid) == (70, lo.CONFIRMED)
    _sync()
    assert _local(tid) == (70, lo.CONFIRMED) and fake.issues[iid]["priority"] == 2


def test_prism_6fc7e6_release_agent_of_a_priority_hold_sends_the_local_value(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    assert cli("edit", tid, "--priority", "40")["exit"] == 0
    fake.person_edit(iid, priority=1)
    _sync(3)
    fake.person_edit(iid, priority=2)
    lt._MEMO.clear()
    assert cli("linear-release", tid, "--stands", "agent")["exit"] == 0
    _sync()
    assert _local(tid) == (40, lo.CONFIRMED) and fake.issues[iid]["priority"] == 3


def test_prism_bde097_a_same_bucket_confirm_keeps_the_exact_local_priority(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    assert cli("edit", tid, "--priority", "95")["exit"] == 0
    fake.person_edit(iid, priority=1)
    _sync()
    assert _local(tid) == (95, lo.CONFIRMED)
    _sync()
    assert _local(tid) == (95, lo.CONFIRMED) and fake.issues[iid]["priority"] == 1
    fake.person_edit(iid, priority=3)                        # a later person move is still imported
    _sync()
    assert _local(tid) == (40, lo.CONFIRMED) and fake.issues[iid]["priority"] == 3


# --- round 3 (Prism 34d74fc9c617, 9b3f304b529b): priority is the third field of the guarded tuple -------------------

def test_prism_34d74f_one_release_applies_the_persons_side_to_text_and_priority(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    assert cli("edit", tid, "--title", "alpha card two", "--priority", "40")["exit"] == 0
    fake.person_edit(iid, title="bravo card", priority=1)
    _sync(3)                                                 # one hold, both fields in its record
    with contextlib.closing(kb.connect()) as conn:
        reason = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (tid,)).fetchone()[0]
    assert reason == "person_edit title priority local=40 linear=1"
    n = len(fake.requests)
    lt._MEMO.clear()
    step = cli("linear-release", tid, "--stands", "person")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert (kb.get_task(conn, tid).title, kb.get_task(conn, tid).priority) == ("bravo card", 90)
    assert _updates(fake, n) == [] and (fake.issues[iid]["title"], fake.issues[iid]["priority"]) == ("bravo card", 1)
    _sync()
    assert _local(tid) == (90, lo.CONFIRMED) and fake.issues[iid]["priority"] == 1


def test_prism_34d74f_one_release_applies_the_agents_side_to_text_and_priority(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    assert cli("edit", tid, "--title", "alpha card two", "--priority", "40")["exit"] == 0
    fake.person_edit(iid, title="bravo card", priority=1)
    _sync(3)
    lt._MEMO.clear()
    assert cli("linear-release", tid, "--stands", "agent")["exit"] == 0
    _sync()
    assert _local(tid) == (40, lo.CONFIRMED)
    assert (fake.issues[iid]["title"], fake.issues[iid]["priority"]) == ("alpha card two", 3)


def test_prism_9b3f30_an_import_records_the_priority_it_passed_not_a_later_local_write(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """A local edit committed between the import's edit_task and its acknowledgment stays the local side's change."""
    fake = FakeLinear()
    tid, iid = _synced_card(tmp_path, monkeypatch, fake)
    fake.person_edit(iid, priority=1)
    real_edit, real_txn, armed = kb.edit_task, kb.write_txn, []

    def edit(conn, task_id, **kw):
        out = real_edit(conn, task_id, **kw)
        if kw.get("priority") == 90:   # the import's own write
            armed.append(True)
        return out

    def txn(conn, *a, **kw):
        if armed:                      # the import's acknowledgment is next: a local write gets in first
            armed.clear()
            with contextlib.closing(kb.connect()) as other:
                real_edit(other, tid, priority=40)
        return real_txn(conn, *a, **kw)

    monkeypatch.setattr(kb, "edit_task", edit)
    monkeypatch.setattr(kb, "write_txn", txn)
    _sync()
    monkeypatch.setattr(kb, "edit_task", real_edit)
    monkeypatch.setattr(kb, "write_txn", real_txn)
    # the import recorded bucket 1 (what it passed), so the local 40 is a change of the local side: sent, bucket 3
    assert _local(tid) == (40, lo.CONFIRMED) and fake.issues[iid]["priority"] == 3
    _sync()
    assert _local(tid) == (40, lo.CONFIRMED) and fake.issues[iid]["priority"] == 3
