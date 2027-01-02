"""``review_cycles`` and ``pr_verdicts`` (ontology D1, slice A2): which writes leave which row, and what the reads answer."""
from __future__ import annotations

import ast
import collections
import contextlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_records_reviews as krv

REPO = "ANG-Ventures/hermes-home"
OWN, OTHER = f"{REPO}#11", f"{REPO}#12"
HEAD, BASE = "a" * 40, "b" * 40
LENSES = {"lenses": dict.fromkeys(("contract", "execution", "mutation"), "done"), "findings": 1,
          "items": ["one finding"], "review_minutes": 1, "batch_id": "n/a: one reader", "head_sha": HEAD}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, reviews="shadow", prs="shadow")
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


@pytest.fixture
def older_writers():
    with rec.older_writers():
        yield


@pytest.fixture
def operator(monkeypatch):
    """This process is the operator's gateway: it can prove ``apollo`` and ``default``."""
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name in ("apollo", "default"))


def _cycles(conn, tid=None):
    return [tuple(r) for r in conn.execute("SELECT implementer, reviewer, outcome FROM review_cycles "
                                           "WHERE ? IS NULL OR task_id = ? ORDER BY id", (tid, tid))]


def _verdicts(conn, *cols):
    return [tuple(r) for r in conn.execute(f"SELECT {', '.join(cols)} FROM pr_verdicts ORDER BY id")]


def _card(conn, title="t", assignee="worker"):
    tid = kb.create_task(conn, title=title, assignee=assignee)
    assert kb.claim_task(conn, tid)
    return tid


def _review(conn, tid, reviewer="human:one", **kw):
    assert kb.request_review(conn, tid, summary="ready", reviewer=reviewer, force=True, **kw)


def _in_review(conn, **kw):
    tid = _card(conn)
    _review(conn, tid, **kw)
    return tid


def _send_back(conn, tid, extra=None, **kw):
    ok, why = kb.request_changes(conn, tid, reason="fix x", claimer="reviewer",
                                 coverage=json.dumps({**LENSES, **(extra or {})}), **kw)
    assert ok, why


def _raw(conn, tid, status):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))


def _coverage(**record):
    return "review_coverage: " + json.dumps(record)


APPROVE = _coverage(verdict="APPROVE", head_sha=HEAD, pr=OWN)


# --- review_cycles --------------------------------------------------------------------------------

def test_two_hand_overs_and_a_send_back_leave_one_cycle_with_the_first_implementer(conn):
    tid = _in_review(conn)
    assert kb.assign_task(conn, tid, "human:two")
    assert _cycles(conn) == [("worker", "human:two", None)]
    assert kb.claim_review_task(conn, tid)              # the reviewer's own run passes it on
    _review(conn, tid, reviewer="human:three")
    assert _cycles(conn) == [("worker", "human:three", None)]
    _send_back(conn, tid)
    assert _cycles(conn) == [("worker", "human:three", "changes_requested")]
    events = {e.id: e.kind for e in kb.list_events(conn, tid)}
    first, last = conn.execute("SELECT open_event, close_event FROM review_cycles").fetchone()
    assert (events[first], events[last]) == ("review_requested", "changes_requested")


def test_the_next_hand_back_opens_a_second_cycle_and_the_approval_closes_it(conn):
    tid = _in_review(conn)
    _send_back(conn, tid)
    conn.execute("UPDATE tasks SET assignee = 'second' WHERE id = ?", (tid,))
    assert kb.claim_task(conn, tid)
    _review(conn, tid)
    assert kb.complete_task(conn, tid, summary="approved")
    assert _cycles(conn) == [("worker", "human:one", "changes_requested"), ("second", "human:one", "approved")]


@pytest.mark.parametrize("entry", ["update", "insert"])
def test_a_raw_entry_into_review_has_no_implementer(conn, entry):
    tid = _card(conn)
    if entry == "insert":
        conn.execute("INSERT INTO tasks (id, title, status, assignee, created_at) VALUES ('t_0000000a', 'x', 'review', "
                     "'worker', 1)")
        tid = "t_0000000a"
    else:
        _raw(conn, tid, "review")
    assert _cycles(conn, tid) == [(None, "worker", None)]
    opened = conn.execute("SELECT open_event FROM review_cycles").fetchone()[0]
    assert [e.id for e in kb.list_events(conn, tid) if e.kind == "review_requested"] == [opened]
    assert kb.assign_task(conn, tid, "human:two")
    assert _cycles(conn, tid) == [(None, "human:two", None)]


@pytest.mark.parametrize("kind", ["needs_input", "deferred", "dependency"])
def test_a_card_parked_in_review_comes_back_to_the_same_cycle(conn, kind):
    tid = _in_review(conn)
    if kind == "dependency":
        parent = kb.create_task(conn, title="p", assignee="worker")
        kb.link_tasks(conn, parent, tid)
    until = {"until": int(kb.time.time()) + 3600} if kind == "deferred" else {}
    assert kb.block_task(conn, tid, kind=kind, reason="wait", **until)
    assert _cycles(conn, tid) == [("worker", "human:one", None if kind == "deferred" else "withdrawn")]
    if kind == "dependency":
        assert kb.complete_task(conn, parent, summary="done")
        kb.recompute_ready(conn)
    else:
        assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    assert _cycles(conn, tid) == [("worker", "human:one", None)]


def test_a_block_of_a_working_run_does_not_bring_an_older_review_back(conn):
    tid = _in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    conn.execute("UPDATE tasks SET status = 'ready', assignee = 'worker' WHERE id = ?", (tid,))
    assert kb.claim_task(conn, tid)
    assert kb.block_task(conn, tid, kind="capability", reason="wait")
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "ready"
    assert _cycles(conn) == [("worker", "human:one", "withdrawn")]


@pytest.mark.parametrize("where", ["blocked", "todo", "scheduled"])
def test_a_reviewer_changed_outside_review_is_the_cycle_s_when_the_card_is_back(conn, where):
    tid = _in_review(conn)
    if where == "todo":
        parent = kb.create_task(conn, title="p", assignee="worker")
        kb.link_tasks(conn, parent, tid)
        assert not kb.claim_review_task(conn, tid)
    else:
        until = {"until": int(kb.time.time()) + 3600} if where == "scheduled" else {}
        assert kb.block_task(conn, tid, kind="deferred" if until else "needs_input", reason="wait", **until)
    assert kb.get_task(conn, tid).status == where
    assert kb.assign_task(conn, tid, "human:two")
    if where != "blocked":   # the cycle is still open, and human:two has not held it yet
        assert _cycles(conn, tid) == [("worker", "human:one", None)]
    if where == "todo":
        assert kb.complete_task(conn, parent, summary="done")
        kb.recompute_ready(conn)
    else:
        assert kb.unblock_task(conn, tid)
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("review", "human:two")
    assert _cycles(conn, tid) == [("worker", "human:two", None)]
    _send_back(conn, tid)
    assert _cycles(conn, tid) == [("worker", "human:two", "changes_requested")]


@pytest.mark.parametrize("where", ["scheduled", "todo"])
@pytest.mark.parametrize("to", ["done", "archived"])
def test_a_triage_decision_ends_the_review(conn, where, to):
    from hermes_cli import kanban_status_move as move

    tid = _in_review(conn)
    if where == "todo":
        kb.link_tasks(conn, kb.create_task(conn, title="p", assignee="worker"), tid)
        assert not kb.claim_review_task(conn, tid)
    else:
        assert kb.block_task(conn, tid, kind="deferred", reason="wait", until=int(kb.time.time()) + 3600)
    assert kb.get_task(conn, tid).status == where
    assert move._set_status_direct(conn, tid, "triage")
    ok, why = kb.triage_resolve_task(conn, tid, to=to, reason="ok", actor="worker")
    assert ok, why
    assert _cycles(conn, tid) == [("worker", "human:one", "withdrawn")]


def test_only_an_approval_of_a_review_is_approved(conn):
    built, replaced = _card(conn), _in_review(conn)
    assert kb.complete_task(conn, built, summary="done", metadata={"x": 1}, force=True)
    assert _cycles(conn, built) == []
    assert kb.complete_task(conn, replaced, superseded_by="t_0000000b")
    assert _cycles(conn, replaced) == [("worker", "human:one", "withdrawn")]


def test_a_voided_approval_goes_on_in_review_or_was_withdrawn(conn):
    again, back, never = _in_review(conn), _in_review(conn), _card(conn, assignee="builder")
    for tid in (again, back):
        assert kb.complete_task(conn, tid, summary="approved")
    assert kb.complete_task(conn, never, summary="done", metadata={"x": 1}, force=True)
    for tid, to in ((again, "review"), (back, "ready"), (never, "review")):
        ok, why = kb.reopen_task(conn, tid, actor="apollo", reason="wrong", to_status=to)
        assert ok, why
    assert [c[::2] for c in _cycles(conn, again)] == [("worker", None)]
    assert [c[::2] for c in _cycles(conn, back)] == [("worker", "withdrawn")]
    assert [c[::2] for c in _cycles(conn, never)] == [("builder", None)]


@pytest.mark.parametrize("before", ["running", "review", "blocked"])
def test_a_park_on_a_successor_is_a_review(conn, before):
    from hermes_cli import kanban_superseded_open as so

    tid = _card(conn) if before == "running" else _in_review(conn)
    if before == "blocked":
        assert kb.assign_task(conn, tid, "human:two")
        assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert so.park(conn, tid, [{"closed": OWN, "successor": OTHER, "token": "CLOSED: SUPERSEDED-BY #12"}], force=True,
                   own_prs=[OWN])
    assert [c[::2] for c in _cycles(conn)] == [("worker", None)]


def test_a_producer_s_sendback_and_an_archive_end_the_review(conn):
    a, b = _in_review(conn), _in_review(conn)
    ok, why = kb.request_sendback(conn, a, payload={"source": "ci-red", "reason": "red", "summary": "s"})
    assert ok, why
    assert kb.archive_task(conn, b)
    assert [c[2] for c in _cycles(conn)] == ["changes_requested", "withdrawn"]


@pytest.mark.usefixtures("older_writers")
def test_a_cycle_that_ended_while_the_switch_was_off_lends_no_name(home, conn):
    tid = _in_review(conn)
    rec.switch(home, reviews="off")
    _send_back(conn, tid)
    conn.execute("UPDATE tasks SET assignee = 'second' WHERE id = ?", (tid,))
    assert kb.claim_task(conn, tid)
    _review(conn, tid)
    rec.switch(home, reviews="shadow")
    assert kb.assign_task(conn, tid, "human:two")
    assert _cycles(conn) == [("worker", "human:one", "changes_requested"), (None, "human:two", None)]


def _raw_ready(conn, tid):
    conn.execute("UPDATE tasks SET status = 'ready', assignee = 'second' WHERE id = ?", (tid,))


def _other(home, conn, *acts):
    """What a process of an older build does to the board, with the switch off."""
    rec.switch(home, reviews="off")
    with rec.older_writers(), kb.connect_closing() as c:
        for act in acts:
            act(c)
    rec.switch(home, reviews="shadow")


@pytest.mark.parametrize("ended, outcome", [
    ([lambda c, t: _send_back(c, t)], "changes_requested"),
    ([lambda c, t: kb.complete_task(c, t, summary="ok"), _raw_ready], "approved"),
    ([_raw_ready], "withdrawn"),
    ([lambda c, t: _raw(c, t, "done"), _raw_ready], "withdrawn"),
    ([lambda c, t: _raw(c, t, "blocked"), lambda c, t: _raw(c, t, "review"), lambda c, t: _send_back(c, t)], "withdrawn"),
])
def test_a_verdict_never_joins_a_review_that_another_process_ended(home, conn, ended, outcome):
    tid = _in_review(conn)
    _other(home, conn, *[lambda c, e=e: e(c, tid) for e in ended],
           lambda c: c.execute("UPDATE tasks SET assignee = 'second' WHERE id = ?", (tid,)),
           lambda c: kb.claim_task(c, tid), lambda c: _review(c, tid, reviewer="human:two"))
    assert kb.get_task(conn, tid).assignee == "human:two" and _cycles(conn) == [("worker", "human:one", None)]
    kb.add_comment(conn, tid, "worker", APPROVE)
    end = "changes_requested" if outcome == "changes_requested" else "no_verdict"
    assert _verdicts(conn, "verdict", "cycle_id", "proof")[:2] == [(end, 1, "unverified"), ("approve", None, "machine")]
    assert _cycles(conn) == [("worker", "human:one", outcome)]
    assert kb.complete_task(conn, tid, summary="approved")
    assert _cycles(conn) == [("worker", "human:one", outcome)]


@pytest.mark.parametrize("move", [_raw_ready, lambda c, t: _raw(c, t, "ready"),   # with a human assignee it goes on to todo
                                  lambda c, t: kb.block_task(c, t, kind="needs_input", reason="wait"),
                                  lambda c, t: _wait_for_parent(c, t),
                                  lambda c, t: (_raw(c, t, "blocked"), _raw(c, t, "review"))])
def test_a_verdict_on_a_card_another_process_took_out_of_review_has_no_cycle(home, conn, move):
    tid = _in_review(conn)
    _other(home, conn, lambda c: move(c, tid))
    kb.add_comment(conn, tid, "worker", APPROVE)
    assert _verdicts(conn, "verdict", "cycle_id") == [("no_verdict", 1), ("approve", None)]
    assert _cycles(conn) == [("worker", "human:one", "withdrawn")]


def test_a_raw_entry_from_a_block_another_process_made_is_another_review(home, conn):
    tid = _in_review(conn)
    _other(home, conn, lambda c: kb.block_task(c, tid, kind="needs_input", reason="wait"))
    _raw(conn, tid, "review")
    assert [c[::2] for c in _cycles(conn)] == [("worker", "withdrawn"), (None, None)]


@pytest.mark.usefixtures("older_writers")
def test_a_cycle_opened_late_still_ends_with_its_own_review(home, conn):
    rec.switch(home, reviews="off")
    tid = _in_review(conn)
    rec.switch(home, reviews="shadow")
    assert kb.assign_task(conn, tid, "human:two")   # opens the cycle, by an event that is no hand-off
    _other(home, conn, *[lambda c, to=to: _raw(c, tid, to) for to in ("done", "todo", "review")])
    kb.add_comment(conn, tid, "worker", APPROVE)
    assert _verdicts(conn, "verdict", "cycle_id") == [("no_verdict", 1), ("approve", None)]


def test_what_another_process_did_inside_a_review_leaves_it_the_same_one(home, conn):
    tid = _in_review(conn)
    _other(home, conn, lambda c: kb.assign_task(c, tid, "human:two"),
           lambda c: kb.block_task(c, tid, kind="needs_input", reason="wait"), lambda c: kb.unblock_task(c, tid),
           lambda c: kb.complete_task(c, tid, summary="ok"),
           lambda c: kb.reopen_task(c, tid, actor="apollo", reason="wrong", to_status="review"),
           lambda c: kb.assign_task(c, tid, "human:three"))
    kb.add_comment(conn, tid, "worker", APPROVE)
    assert _verdicts(conn, "cycle_id") == [(1,)] and _cycles(conn) == [("worker", "human:three", None)]


@pytest.mark.usefixtures("older_writers")
def test_a_row_written_after_another_process_moved_on_tells_what_the_board_tells(home, conn, monkeypatch):
    """A shadow row is written after the commit of the board write: here the send-back comes in between."""
    tid, real = _card(conn), kr._own_transaction

    def late(*args):
        monkeypatch.setattr(kr, "_own_transaction", real)
        _other(home, conn, lambda c: _send_back(c, tid))
        real(*args)
    monkeypatch.setattr(kr, "_own_transaction", late)
    _review(conn, tid)
    assert _cycles(conn) == [("worker", "human:one", "changes_requested")]


@pytest.mark.usefixtures("older_writers")
def test_a_connection_older_than_the_switch_misses_a_raw_entry_and_links_nothing_to_it(home):
    rec.switch(home, reviews="off")
    with kb.connect_closing() as conn:
        rec.switch(home, reviews="shadow")
        tid = _card(conn)
        _raw(conn, tid, "review")
        kb.add_comment(conn, tid, "worker", APPROVE)
        assert _cycles(conn) == [] and _verdicts(conn, "cycle_id") == [(None,)]


@pytest.mark.parametrize("in_txn", [True, False])
@pytest.mark.parametrize("status", ["done", "archived", "blocked", "ready"])
def test_a_raw_move_out_of_review_ends_the_cycle(conn, status, in_txn):
    tid = _in_review(conn)
    if in_txn:
        _raw(conn, tid, status)
    else:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
    assert _cycles(conn) == [("worker", "human:one", "withdrawn")]


def test_a_card_the_failure_breaker_blocked_comes_back_to_its_cycle(conn):
    from hermes_cli import kanban_db_dispatch as kbd

    tid = _in_review(conn)
    assert kb.claim_review_task(conn, tid)
    assert kbd._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1, release_claim=True, end_run=True)
    assert kb.get_task(conn, tid).status == "blocked"
    assert _cycles(conn) == [("worker", "human:one", "withdrawn")]
    kb.recompute_ready(conn, failure_limit=1)   # at the limit it stays blocked
    assert _cycles(conn) == [("worker", "human:one", "withdrawn")]
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "review"
    assert _cycles(conn) == [("worker", "human:one", None)]


def test_an_import_copies_the_cycles_and_opens_none(conn, tmp_path):
    from hermes_cli import kanban_transfer as transfer

    raw, asked = _card(conn), _in_review(conn)
    _raw(conn, raw, "review")
    kb.add_comment(conn, asked, "worker", APPROVE)
    assert kb.complete_task(conn, raw, summary="approved")
    archive = tmp_path / "b.tar.gz"
    transfer.export_board("default", str(archive))
    slug = transfer.import_board(str(archive), "copy")["board"]
    with kb.connect_closing(board=slug) as copy:
        assert _cycles(copy) == _cycles(conn) and len(_cycles(copy)) == 2
        assert _verdicts(copy, "verdict", "proof") == [("approve", "imported"), ("no_verdict", "imported")]


# --- the switch -----------------------------------------------------------------------------------

def _all_doors(conn):
    tid = _in_review(conn)
    kb.assign_task(conn, tid, "human:two")
    kb.block_task(conn, tid, kind="needs_input", reason="wait")
    kb.unblock_task(conn, tid)
    kb.add_comment(conn, tid, "worker", APPROVE)
    _send_back(conn, tid)
    _raw(conn, tid, "review")
    kb.complete_task(conn, tid, summary="approved")
    return kb.get_task(conn, tid), [(e.kind, e.payload) for e in kb.list_events(conn, tid)]


@pytest.mark.usefixtures("older_writers")
def test_off_writes_nothing(home, conn):
    rec.switch(home, reviews="off")
    assert _all_doors(conn)[0].status == "done"
    assert _cycles(conn) == [] and _verdicts(conn, "id") == []


@pytest.mark.usefixtures("older_writers")
def test_off_adds_nothing_to_a_connection_or_the_file(home):
    rec.switch(home, reviews="off", prs="off")
    with kb.connect_closing() as conn:
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_temp_master")] == ["kanban_status_audit_source"]
        assert _all_doors(conn)[0].status == "done"
        assert conn.execute("SELECT 1 FROM sqlite_sequence WHERE name IN ('review_cycles', 'pr_verdicts')").fetchone() is None
        tid, ran = _card(conn), []
        conn.set_trace_callback(ran.append)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "review_requested", {"source": "lifecycle_entry_repair"})
        conn.set_trace_callback(None)
    assert len({sql for sql in ran if "INSERT" in sql}) == 1   # SQLite traces it once more for each trigger in the file


def _break(conn, how):
    """Every write of a record row fails, as seen by the open connection ``conn``."""
    if how == "no table":
        other = sqlite3.connect(kb.kanban_db_path())
        # Shadow now also reads cycles when unblocking and sending back. Keep
        # those reads healthy while failing every record write (missing verdict
        # table, unwritable cycles). Missing reads are tested separately.
        other.executescript("DROP TABLE pr_verdicts; CREATE TRIGGER no_cycle BEFORE INSERT ON review_cycles "
                            "BEGIN SELECT RAISE(ABORT, 'no'); END")
        other.close()
    elif how == "refused":
        for table in ("review_cycles", "pr_verdicts"):
            for verb in ("INSERT", "UPDATE"):
                conn.execute(f"CREATE TRIGGER no_{verb}_{table} BEFORE {verb} ON {table} BEGIN SELECT RAISE(ABORT, 'no'); END")


@pytest.mark.usefixtures("older_writers")
@pytest.mark.parametrize("how", ["no table", "refused"])
def test_a_record_the_board_cannot_store_changes_no_board_write(home, conn, caplog, how):
    rec.switch(home, reviews="off")
    task, events = _all_doors(conn)
    rec.switch(home, reviews="shadow")
    _break(conn, how)
    task2, events2 = _all_doors(conn)
    assert (task2.status, task2.assignee) == (task.status, task.assignee) == ("done", task.assignee)
    assert [k for k, _p in events2] == [k for k, _p in events]
    tid = _card(conn)
    for write in (lambda: kb.add_comment(conn, tid, "worker", APPROVE), lambda: _raw(conn, tid, "review")):
        caplog.clear()
        write()
        assert caplog.text.count("failed in shadow") == 1
    assert kb.get_task(conn, tid).status == "review" and len(kb.list_comments(conn, tid)) == 1


def test_an_event_that_is_no_json_leaves_the_card_completable(conn, caplog):
    tid = _in_review(conn)
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'reopened', '{broken', 1)", (tid,))
    assert kb.complete_task(conn, tid, summary="approved")
    assert kb.get_task(conn, tid).status == "done" and "failed in" not in caplog.text
    assert _cycles(conn) == [("worker", "human:one", "approved")]


@pytest.mark.usefixtures("older_writers")
@pytest.mark.parametrize("table", ["review_cycles", "pr_verdicts"])
def test_a_damaged_page_of_a_record_table_fails_no_board_write(conn, monkeypatch, caplog, table):
    monkeypatch.setattr(kr, "_DAMAGED", set())
    tid, raw = _in_review(conn), _card(conn)
    (page,), (size,) = (conn.execute(q).fetchone() for q in (
        f"SELECT rootpage FROM sqlite_master WHERE name = '{table}'", "PRAGMA page_size"))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with open(kb.kanban_db_path(), "r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff" * size)
    conn.execute("PRAGMA shrink_memory")
    kb.add_comment(conn, tid, "worker", APPROVE)
    assert caplog.text.count("failed in shadow") == 1
    _raw(conn, raw, "review")
    assert kb.assign_task(conn, tid, "human:two") and kb.complete_task(conn, tid, summary="approved")
    assert len(kb.list_comments(conn, tid)) == 1
    assert (kb.get_task(conn, tid).status, kb.get_task(conn, raw).status) == ("done", "review")


@pytest.mark.usefixtures("older_writers")
@pytest.mark.parametrize("boom", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_no_exception_leaves_the_function_a_trigger_calls(home, monkeypatch, caplog, boom):
    def fail(*a):
        raise boom("boom")
    monkeypatch.setattr(krv, "record_entry", fail)
    monkeypatch.setattr(krv, "record_exit", fail)
    with kb.connect_closing() as conn:
        tid, raw = _in_review(conn), _card(conn)
        if boom is RuntimeError:   # a verb's second look runs after the commit, where a Ctrl-C is a Ctrl-C
            _forgetful_verb(conn, _in_review(conn))
        assert kb.block_task(conn, tid, kind="needs_input", reason="wait") and kb.unblock_task(conn, tid)
        _raw(conn, raw, "review")
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (raw,))
        assert (kb.get_task(conn, tid).status, kb.get_task(conn, raw).status) == ("review", "done")
    assert "failed in shadow" in caplog.text


@pytest.mark.usefixtures("older_writers")
def test_a_large_verdict_is_stored_and_its_row_is_what_goes(conn, caplog):
    """9,300 pages are spare: enough for the comment and its stamp, which writes it once more before the first copy is
    free, not for the comment, its row and the reserve."""
    tid = _in_review(conn)
    body = _coverage(verdict="APPROVE", head_sha=HEAD, pr=OWN, note="z" * (18 << 20))
    conn.execute("PRAGMA max_page_count = %d" % (conn.execute("PRAGMA page_count").fetchone()[0] + 9300))
    kb.add_comment(conn, tid, "worker", body)
    assert [len(c.body) for c in kb.list_comments(conn, tid)] == [len(body)]
    assert _verdicts(conn, "id") == [] and caplog.text.count("failed in shadow") == 1
    assert kb.complete_task(conn, tid, summary="approved")


@pytest.mark.usefixtures("older_writers")
def test_a_record_never_takes_the_last_pages_from_the_board(home, conn, caplog):
    """For every number of spare pages: what is stored with the switch off is stored in shadow."""
    tid = _in_review(conn)
    body = _coverage(verdict="APPROVE", head_sha=HEAD, pr=OWN, note="z" * 60000)
    stored = {}
    for mode in ("off", "shadow"):
        rec.switch(home, reviews=mode)
        for spare in range(0, 60, 4):
            conn.execute("DELETE FROM task_comments")   # each try starts from the same pages, with none free
            conn.execute("DELETE FROM task_events WHERE kind = 'commented'")
            conn.execute("VACUUM")
            conn.execute("PRAGMA max_page_count = %d" % (conn.execute("PRAGMA page_count").fetchone()[0] + spare))
            try:
                kb.add_comment(conn, tid, "worker", body)
                stored[mode, spare] = True
            except sqlite3.OperationalError:
                stored[mode, spare] = False
            conn.execute("PRAGMA max_page_count = 1073741823")
    assert [stored["off", n] for n in range(0, 60, 4)] == [stored["shadow", n] for n in range(0, 60, 4)]
    assert not stored["off", 0] and stored["off", 56]
    assert "almost full" in caplog.text and _verdicts(conn, "id") == []


def test_a_record_costs_the_write_lock_no_scan_of_the_board(conn, monkeypatch):
    """100,000 events of other cards add nothing to the SQL of a completion, and the search for the worker that wrote a
    verdict, over the runs of every board, is done before the lock."""
    tid = _in_review(conn)
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL "
                     "SELECT i + 1 FROM n WHERE i < 100000) SELECT 't_0000000b', CASE i % 2 WHEN 0 THEN 'completed' ELSE "
                     "'changes_requested' END, i FROM n")
    ticks, locked, real = [], [], ident._worker_rows
    conn.set_progress_handler(lambda: ticks.append(1), 1000)
    krv.record_end(conn, tid, krv.APPROVED, "completed", "changes_requested")
    conn.set_progress_handler(None, 0)
    assert len(ticks) < 5
    monkeypatch.setattr(ident, "_worker_rows", lambda chain: locked.append(conn.in_transaction) or real(chain))
    again = _in_review(conn)
    locked.clear()
    kb.add_comment(conn, again, "worker", APPROVE)
    _send_back(conn, again)
    assert locked and not any(locked)
    assert _verdicts(conn, "verdict") == [("approve",), ("no_verdict",), ("changes_requested",)]


@pytest.mark.usefixtures("older_writers")
def test_a_failing_writer_never_fails_the_board_in_shadow(conn, monkeypatch, caplog):
    def half_then_fail(name):
        real = getattr(krv, name)

        def fn(conn, *a, **kw):
            real(conn, *a, **kw)
            raise sqlite3.OperationalError("boom")
        monkeypatch.setattr(krv, name, fn)
    for name in ("_insert", "_close", "_reopen", "_hand_over", "_add"):
        half_then_fail(name)
    task, _events = _all_doors(conn)
    assert task.status == "done" and _verdicts(conn, "id") == []
    assert "reviews failed in shadow" in caplog.text


DOORS = {
    "comment": lambda c, t: kb.add_comment(c, t, "worker", APPROVE),
    "send_back": _send_back,
    "assign": lambda c, t: kb.assign_task(c, t, "human:two"),
    "approve": lambda c, t: kb.complete_task(c, t, summary="approved"),
    "block": lambda c, t: kb.block_task(c, t, kind="needs_input", reason="wait"),
    "archive": kb.archive_task,
    "assign_back": lambda c, t: kb.assign_task(c, t, "second", request_changes_reason="fix x", operator="apollo: fix x"),
    "sendback": lambda c, t: kb.request_sendback(c, t, payload={"source": "prism", "reason": "r", "summary": "s"}),
}


@pytest.mark.parametrize("door", DOORS)
def test_on_a_refused_record_fails_the_write_and_reaches_no_journal(home, conn, monkeypatch, operator, door):
    monkeypatch.setattr(kb, "_operator_send_back_refusal", lambda *a: None)
    tid = _in_review(conn)
    rec.switch(home, reviews="on")
    events, lines = len(kb.list_events(conn, tid)), len(list(journal.read_entries(None)))

    def boom(*a, **kw):
        raise sqlite3.OperationalError("boom")
    for name in ("_close", "_hand_over", "_add"):
        monkeypatch.setattr(krv, name, boom)
    with pytest.raises(sqlite3.OperationalError):
        DOORS[door](conn, tid)
    assert kb.get_task(conn, tid).status == "review" and _cycles(conn) == [("worker", "human:one", None)]
    assert len(kb.list_events(conn, tid)) == events and len(list(journal.read_entries(None))) == lines


# --- pr_verdicts: comments ------------------------------------------------------------------------

def test_an_approval_is_a_row_with_what_its_record_says(conn, operator):
    tid = _in_review(conn)
    line = _coverage(verdict="APPROVE", head_sha=HEAD.upper(), base_sha=BASE, pr=OWN, sendback_read={"horizon_event_id": 7},
                     over_sendback={"why": "read it", "event": 7})
    cid = kb.add_comment(conn, tid, "apollo", f"apollo manual: APPROVE @ {HEAD[:7]}\n{line}\nclose-on: merged")
    cycle = conn.execute("SELECT id FROM review_cycles").fetchone()[0]
    (row,) = krv.verdicts(REPO, 11)
    assert (row.task_id, row.cycle_id, row.repo, row.number, row.head_sha, row.base_sha) == (
        tid, cycle, REPO.lower(), 11, HEAD, BASE)
    assert (row.verdict, row.kind, row.by_actor, row.proof) == ("approve", "operator", "apollo", "operator")
    assert (row.read_event, row.override_why, row.comment_id, row.run_id) == (7, "read it", cid, None)
    assert row.record == line.partition(": ")[2] and row.board == "default"


@pytest.mark.parametrize("body", [
    "`" + APPROVE + "`", "> " + APPROVE, "- " + APPROVE, "he wrote " + APPROVE, "```\n" + APPROVE + "\n```", "~~~\n" + APPROVE, "x\n    " + APPROVE,
    "x\n \t" + APPROVE, "- ```\n" + APPROVE + "\n  ```", "1. ```json\n   " + APPROVE + "\n   ```", "> ```\n" + APPROVE,
    " ```\nx\n ```\n" + APPROVE, "```\nx\n  ```\n```\n" + APPROVE,
    "review_coverage: {broken", "review_coverage: [1]", "approved"])
def test_a_quoted_approval_writes_nothing(conn, operator, body, caplog):
    kb.add_comment(conn, _in_review(conn), "apollo", body)
    assert _verdicts(conn, "id") == [] and "failed in shadow" not in caplog.text


def test_every_record_line_of_a_comment_is_a_row(conn):
    tid = kb.create_task(conn, title="t", triage=True)
    body = "\n".join((APPROVE, _coverage(verdict="request-changes", pr=OTHER, head_sha=HEAD), _coverage(findings=2)))
    ok, why = kb.triage_resolve_task(conn, tid, to="todo", reason="ok\n" + body, actor="worker")
    assert ok, why
    with kb.write_txn(conn):
        kb._insert_comment(conn, tid, "worker", APPROVE, 1)
    assert _verdicts(conn, "verdict", "number") == [("approve", 11), ("changes_requested", 12), ("no_verdict", None),
                                                    ("approve", 11)]
    assert _verdicts(conn, "comment_id") == [(1,), (1,), (1,), (2,)]


@pytest.mark.parametrize("record", [{"head_sha": HEAD[:12], "pr": OWN}, {"head_sha": HEAD, "pr": "hermes-home#11"},
                                    {"head_sha": HEAD, "pr": f"{OWN} {OTHER}"}, {"head_sha": 7}, {}])
def test_an_approval_that_does_not_name_its_head_or_pr_exactly_has_no_head(conn, record):
    kb.add_comment(conn, _in_review(conn), "worker", _coverage(verdict="approve", **record))
    assert _verdicts(conn, "verdict", "head_sha") == [("approve", None)]


def test_the_proof_is_the_writer_s_and_a_label_only_lowers_it(conn, monkeypatch, operator):
    tid = _in_review(conn)
    run = kb.list_runs(conn, tid)[-1].id
    for author, kw in (("apollo", {}), ("apollo", {"run_id": run}), ("human:ace", {}), ("unverified:default", {}),
                       ("linear:3f2a", {}), ("default (subagent)", {})):
        kb.add_comment(conn, tid, author, APPROVE, **kw)
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: "daedalus")
    kb.add_comment(conn, tid, "apollo", APPROVE)
    assert _verdicts(conn, "by_actor", "proof", "kind") == [
        ("apollo", "operator", "operator"), ("apollo", "worker_run", "review"), ("human:ace", "unverified", "review"),
        ("unverified:default", "unverified", "review"), ("linear:3f2a", "machine", "review"),
        ("default (subagent)", "machine", "review"), ("apollo", "worker_run", "review")]


def test_a_granted_comment_names_its_signer_and_grant(conn):
    krv.record_comment(conn, "t_0000000a", krv.read_comment("default", APPROVE, run_id=None, grant_id="g-1"), 1)
    assert _verdicts(conn, "by_actor", "proof", "grant_id", "kind") == [("default", "grant", "g-1", "operator")]


def test_a_machine_s_record_is_never_an_operator_s(conn, operator):
    tid = _in_review(conn)
    for kind in ("derived", "scoped", "auto-revert", "boomerang"):
        kb.add_comment(conn, tid, "default", _coverage(verdict="APPROVE", head_sha=HEAD, pr=OWN, kind=kind,
                                                       operator_kind="machine"))
    assert _verdicts(conn, "kind", "proof") == [("derived", "machine"), ("verifier", "machine"), ("auto_revert", "machine"),
                                                ("review", "machine")]


HOLD = ("changes_requested", None, None)
NO = _coverage(verdict="CHANGES_REQUESTED", head_sha=HEAD, pr=OWN)
MACHINE_NO = _coverage(verdict="CHANGES_REQUESTED", head_sha=HEAD, pr=OWN, operator_kind="machine")


@pytest.mark.parametrize("author, body, rows", [
    ("apollo", "CHANGES REQUESTED: the lock is wrong", [("changes_requested", None, None, "{}")]),
    ("apollo", "I read it. REQUEST CHANGES, see below", [("changes_requested", None, None, "{}")]),
    ("apollo", "No CHANGES REQUESTED here, all good", [("changes_requested", None, None, "{}")]),   # as changes_hold.py
    ("worker", "CHANGES REQUESTED: the lock is wrong", []),
    ("human:ace", "CHANGES REQUESTED: the lock is wrong", []),
    ("apollo", "```\nCHANGES REQUESTED\n```", [(*HOLD, "{}")]),
    ("apollo", f"CHANGES REQUESTED here\n`{APPROVE}`", [(*HOLD, "{}")]),
    ("apollo", f"`{NO}`", [(*HOLD, "{}")]),
    ("apollo", f"BLOCKED: red\n{APPROVE}", [(*HOLD, "{}"), ("approve", 11, None, None)]),
    ("apollo", f"{APPROVE}\n{NO}", [("approve", 11, None, None), ("changes_requested", 11, HEAD, None)]),
    ("apollo", _coverage(findings=1, items=["CHANGES REQUESTED"]), [(*HOLD, "{}"), ("no_verdict", None, None, None)]),
    ("worker", f"> ```\n> x\n> ```\n{NO}", [("changes_requested", 11, HEAD, None)]),
    ("worker", f"BLOCKED: red\n{MACHINE_NO}\n{APPROVE}", [(*HOLD, "{}")]),
    ("apollo", "changes requested (human review lane): x", []),
    ("apollo", f"CHANGES REQUESTED of 10:20 are answered\n{APPROVE}", [(*HOLD, "{}"), ("approve", 11, None, None)]),
    ("apollo", f"CHANGES REQUESTED, it said:\n{MACHINE_NO}\n{APPROVE}", [("changes_requested", None, None, "{}")]),
])
def test_an_operator_s_prose_send_back_holds_and_names_no_head(conn, operator, author, body, rows):
    kb.add_comment(conn, _in_review(conn), author, body)
    got = _verdicts(conn, "verdict", "number", "head_sha", "record")
    assert [(*r[:3], r[3] if r[3] == "{}" else None) for r in got] == rows


# --- pr_verdicts: send-backs ----------------------------------------------------------------------

@pytest.mark.parametrize("prs, extra, routed, want", [
    ([OWN], {}, None, (11, HEAD)),
    ([OWN, OTHER], {}, None, (None, HEAD)),
    ([], {}, None, (None, HEAD)),
    ([OWN], {"pr": OTHER}, None, (12, HEAD)),
    ([OWN], {"head_sha": "n/a: the card has no PR"}, (BASE, OWN), (11, None)),
    ([OWN], {"pr": OTHER, "head_sha": HEAD[:9]}, (BASE, OWN), (12, None)),
    ([], {"head_sha": "n/a: not read"}, (BASE, OWN), (11, None)),
    ([], {}, (HEAD, OWN), (11, HEAD)),
    ([], {}, (None, OWN), (None, HEAD)),
    ([], {}, (BASE, OWN), (None, HEAD)),
])
def test_a_send_back_names_the_card_s_one_pr(home, conn, monkeypatch, prs, extra, routed, want):
    """``routed``: the head and PR ``request_changes`` reads from GitHub; with no ``prs`` the card has no typed PR row:
    an older build handed it over."""
    handed_over = contextlib.nullcontext() if prs else rec.older_writers()
    if not prs:
        rec.switch(home, reviews="shadow")
    monkeypatch.setattr(kb, "_send_back_routed_head", lambda conn, tid: routed[0] if routed else None)
    prs = prs or (routed or [])[1:]
    with handed_over:
        tid = _in_review(conn, metadata={"pr_urls": list(prs)} if prs else None)
    _send_back(conn, tid, {**extra, "verdict": "approve"})   # the act decides, not the word in the record
    assert [e[:3] for e in _ends(conn)] == [("changes_requested", *want)]
    (event,) = [e.id for e in kb.list_events(conn, tid) if e.kind == "changes_requested"]
    (comment,) = [c.id for c in kb.list_comments(conn, tid)]
    cycle = conn.execute("SELECT id FROM review_cycles").fetchone()[0]
    assert _verdicts(conn, "event_id", "comment_id", "cycle_id") == [(None, comment, cycle), (event, comment, cycle)]


def test_a_send_back_names_the_pr_and_head_of_the_record_its_run_posted_before(conn):
    tid = _in_review(conn)
    assert kb.claim_review_task(conn, tid)
    run = kb.list_runs(conn, tid)[-1].id
    kb.add_comment(conn, tid, "reviewer", _coverage(**LENSES, pr=OWN), run_id=run)
    ok, why = kb.request_changes(conn, tid, reason="fix x", expected_run_id=run)
    assert ok, why
    comment = kb.list_comments(conn, tid)[0].id
    assert _verdicts(conn, "verdict", "number", "head_sha", "comment_id") == [
        ("no_verdict", 11, HEAD, comment), ("changes_requested", 11, HEAD, comment)]


# --- pr_verdicts: every way out of review ----------------------------------------------------------

def _held(conn, tid):
    """A reviewer's run holds the card and has posted its record."""
    assert kb.claim_review_task(conn, tid)
    run = kb.list_runs(conn, tid)[-1].id
    kb.add_comment(conn, tid, "reviewer", _coverage(**LENSES, pr=OWN), run_id=run)
    return run


def _breaker(conn, tid):
    from hermes_cli import kanban_db_dispatch as kbd

    assert kbd._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1, release_claim=True, end_run=True)


def _wait_for_parent(conn, tid):
    kb.link_tasks(conn, kb.create_task(conn, title="p", assignee="worker"), tid)
    assert kb.block_task(conn, tid, kind="dependency", reason="wait")


def _drag(conn, tid, *statuses):
    from hermes_cli import kanban_status_move as move

    for status in statuses:
        assert move._set_status_direct(conn, tid, status)


def _forgetful_verb(conn, tid):
    """A verb nobody has written yet: it moves the card and names no end of the review."""
    with kr.journal_at_commit(conn), kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))


SENDBACK = {"source": "ci-red", "reason": "red", "summary": "s", "repo": REPO, "pr": 11, "head": BASE}
# From the list of ``UPDATE tasks SET status`` writes. Status writes of no verb (the dispatcher's, a drag, a raw one) all
# end at one trigger, and so does a verb that names no end.
WAYS_OUT = {
    "request_changes": (_send_back, "changes_requested"),
    "request_changes of the run": (lambda c, t: kb.request_changes(c, t, reason="x", expected_run_id=_held(c, t)), "changes_requested"),
    "assign --request-changes": (lambda c, t: kb.assign_task(c, t, "second", request_changes_reason="x", operator="apollo: x"),
                                 "changes_requested"),
    "request_sendback": (lambda c, t: kb.request_sendback(c, t, payload=dict(SENDBACK)), "changes_requested"),
    "complete": (lambda c, t: kb.complete_task(c, t, summary="ok"), "no_verdict"),
    "complete of the run": (lambda c, t: _held(c, t) and kb.complete_task(c, t, summary="ok"), "no_verdict"),
    "complete, superseded": (lambda c, t: kb.complete_task(c, t, superseded_by="t_0000000b"), "no_verdict"),
    "block": (lambda c, t: kb.block_task(c, t, kind="needs_input", reason="x"), "no_verdict"),
    "block on a parent": (_wait_for_parent, "no_verdict"),
    "archive": (kb.archive_task, "no_verdict"),
    "triage-resolve": (lambda c, t: (_drag_to_triage(c, t), kb.triage_resolve_task(c, t, to="done", reason="ok", actor="w")),
                       "no_verdict"),
    "breaker": (lambda c, t: (_held(c, t), _breaker(c, t)), "no_verdict"),
    "drag": (lambda c, t: _drag(c, t, "blocked"), "no_verdict"),
    **{f"raw {to}": (lambda c, t, to=to: _raw(c, t, to), "no_verdict") for to in krv.OUT},
    "a verb that forgot": (_forgetful_verb, "no_verdict"),
}


def _drag_to_triage(conn, tid):
    assert kb.block_task(conn, tid, kind="deferred", reason="wait", until=int(kb.time.time()) + 3600)
    _drag(conn, tid, "triage")


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("way", WAYS_OUT)
def test_every_way_out_of_review_closes_the_cycle_and_writes_one_verdict_with_the_pr(home, conn, monkeypatch, mode, way):
    monkeypatch.setattr(kb, "_operator_send_back_refusal", lambda *a: None)
    tid = _in_review(conn, metadata={"pr_urls": [OWN]})
    rec.switch(home, reviews=mode, prs="shadow")
    leave, verdict = WAYS_OUT[way]
    leave(conn, tid)
    (end,) = conn.execute("SELECT closed_at IS NOT NULL, outcome FROM review_cycles").fetchall()
    assert end[0] and (end[1] == "changes_requested") == (verdict == "changes_requested")
    head = BASE if way == "request_sendback" else HEAD if way == "request_changes" or "run" in way or way == "breaker" else None
    assert _verdicts(conn, "verdict", "cycle_id", "number", "head_sha")[-1] == (verdict, 1, 11, head)
    # and the record its run posted, before the send-back or with it
    assert len(_verdicts(conn, "id")) == 1 + ("run" in way or way in ("breaker", "request_changes"))


def test_a_producer_s_sendback_is_a_machine_s(conn, monkeypatch, operator):
    monkeypatch.setattr(kr, "caller_proof", lambda: ("apollo", "operator"))
    tid = _in_review(conn)
    ok, why = kb.request_sendback(conn, tid, payload=dict(SENDBACK))
    assert ok, why
    assert _verdicts(conn, "verdict", "kind", "proof") == [("changes_requested", "review", "machine")]


@pytest.mark.parametrize("kind, want", [("human", ("operator", "operator")), ("machine", ("review", "machine"))])
def test_an_operator_s_send_back_without_a_record(conn, monkeypatch, operator, kind, want):
    monkeypatch.setattr(kb, "_operator_send_back_refusal", lambda *a: None)
    tid = _in_review(conn)
    ok, why = kb.request_changes(conn, tid, reason="wrong repo", claimer="apollo", operator="apollo: wrong repo",
                                 operator_kind=kind)
    assert ok, why
    assert _verdicts(conn, "verdict", "kind", "proof", "record") == [("changes_requested", *want, "{}")]


# --- the faults to fix before the switch leaves off (t_9b787c18) -----------------------------------

def _ends(conn):
    """The verdicts that ended a review or sent a card back, without those of posted records."""
    return [tuple(r) for r in conn.execute("SELECT verdict, number, head_sha, base_sha, cycle_id FROM pr_verdicts "
                                           "WHERE event_id IS NOT NULL ORDER BY id")]


def test_a_review_unblocked_with_a_comment_is_the_same_review(conn):
    tid = _in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.unblock_task(conn, tid, comment=("apollo", "UNBLOCK: answered", None, None))
    assert kb.complete_task(conn, tid, summary="approved")
    assert _cycles(conn) == [("worker", "human:one", "approved")]
    assert [e[4] for e in _ends(conn)] == [1, 1]   # the block's, and the approval's


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_comment_inside_a_verb_leaves_the_end_of_the_review_to_the_verb(home, conn, mode):
    from hermes_cli import kanban_status_move as move

    rec.switch(home, reviews=mode)
    tid, triaged = _in_review(conn), _in_review(conn)
    assert kb.claim_review_task(conn, tid)
    assert kb.complete_task(conn, tid, summary="ok", metadata={"head_sha": HEAD},
                            expected_run_id=kb.get_task(conn, tid).current_run_id)
    assert _cycles(conn, tid) == [("worker", "human:one", "approved")]
    assert _verdicts(conn, "verdict", "cycle_id", "head_sha") == [("approve", 1, HEAD), ("no_verdict", 1, HEAD)]
    assert kb.block_task(conn, triaged, kind="deferred", reason="wait", until=int(kb.time.time()) + 3600)
    assert move._set_status_direct(conn, triaged, "triage")
    ok, why = kb.triage_resolve_task(conn, triaged, to="done", reason="ok\n" + APPROVE, actor="worker")
    assert ok, why
    assert _verdicts(conn, "verdict", "cycle_id")[2:] == [("approve", 2), ("no_verdict", 2)]


@pytest.mark.parametrize("record", [{}, {"verdict": "approve", "pr": OTHER}, {"verdict": "CHANGES_REQUESTED", "pr": OWN}])
def test_a_record_posted_with_the_send_back_leaves_the_rows_of_one_posted_before_it(conn, record):
    from hermes_cli import kanban_db_dispatch as kbd

    line = json.dumps({**LENSES, **record})
    rows = []
    for inline in (True, False):
        conn.execute("DELETE FROM card_prs")   # or the second card would only work on the PR of the first
        tid = _in_review(conn, metadata={"pr_urls": [OWN]})
        assert kb.claim_review_task(conn, tid, claimer="reviewer")
        assert kbd._set_worker_pid(conn, tid, os.getpid())
        run = kb.get_task(conn, tid).current_run_id
        if not inline:
            kb.add_comment(conn, tid, "reviewer", f"review_coverage: {line}", run_id=run)
        ok, why = kb.request_changes(conn, tid, reason="fix x", expected_run_id=run, claimer="reviewer",
                                     coverage=line if inline else None)
        assert ok, why
        rows.append([tuple(r) for r in conn.execute(
            "SELECT verdict, repo, number, head_sha, kind, by_actor, proof, record, comment_id IS NOT NULL, "
            "event_id IS NOT NULL, run_id IS NOT NULL, cycle_id IS NOT NULL FROM pr_verdicts WHERE task_id = ? ORDER BY id",
            (tid,))])
    assert rows[0] == rows[1] and [r[0] for r in rows[0]] == [
        {"approve": "approve", "CHANGES_REQUESTED": "changes_requested"}.get(record.get("verdict"), "no_verdict"),
        "changes_requested"]


@pytest.mark.parametrize("payload, want", [
    ({"pr": 12, "head": BASE}, (12, BASE)), ({"pr": 12}, (12, None)),   # the head of #11 is not #12's
    ({"pr": 11}, (11, HEAD)), ({"pr": 11, "head": BASE}, (11, BASE)),
])
def test_a_send_back_s_own_target_wins_over_an_earlier_record(conn, payload, want):
    tid = _in_review(conn)
    run = _held(conn, tid)
    conn.execute("UPDATE task_comments SET body = replace(body, '\"head_sha\"', '\"base_sha\": \"%s\", \"head_sha\"')"
                 % ("c" * 40))
    _review(conn, tid, expected_run_id=run)
    ok, why = kb.request_sendback(conn, tid, payload={**{k: SENDBACK[k] for k in ("source", "reason", "summary", "repo")},
                                                      **payload})
    assert ok, why
    (end,) = _ends(conn)
    assert end == ("changes_requested", *want, "c" * 40 if want == (11, HEAD) else None, 1)   # a base goes with its head


@pytest.mark.parametrize("pr", [None, False, 0, "", [], 11, "hermes-home#11", f"{OWN} {OTHER}"])
def test_an_approval_with_a_pr_nobody_can_read_has_no_head(conn, pr):
    kb.add_comment(conn, _in_review(conn), "worker", _coverage(verdict="approve", head_sha=HEAD, pr=pr))
    assert _verdicts(conn, "verdict", "number", "head_sha") == [("approve", None, None)]


def test_an_approval_with_no_pr_key_is_for_the_card(conn):
    kb.add_comment(conn, _in_review(conn), "worker", _coverage(verdict="approve", head_sha=HEAD))
    assert _verdicts(conn, "verdict", "number", "head_sha") == [("approve", None, HEAD)]


@pytest.mark.parametrize("reviewed", [False, True])
@pytest.mark.parametrize("state", ["ready", "todo", "running"])
def test_a_producer_s_send_back_of_a_card_in_no_review_is_a_verdict_with_no_cycle(conn, state, reviewed):
    tid = kb.create_task(conn, title="t", assignee="worker")
    if reviewed:   # its record was about another head
        assert kb.claim_task(conn, tid)
        _review(conn, tid)
        run = _held(conn, tid)
        ok, why = kb.request_changes(conn, tid, reason="x", expected_run_id=run)
        assert ok, why
        assert kb.claim_task(conn, tid)
        _raw(conn, tid, "ready")
        conn.execute("UPDATE tasks SET claim_lock = NULL, current_run_id = NULL WHERE id = ?", (tid,))
    if state == "running":
        assert kb.claim_task(conn, tid)
    elif state == "todo":
        kb.link_tasks(conn, kb.create_task(conn, title="p", assignee="worker"), tid)
    assert kb.get_task(conn, tid).status == state
    before = len(_ends(conn))
    want = {k: v for k, v in SENDBACK.items() if k != "head"}
    assert kb.request_sendback(conn, tid, payload=dict(SENDBACK)) == (True, "in_flight" if state == "running" else "requeued")
    assert kb.request_sendback(conn, tid, payload=want)[0]
    assert _ends(conn)[before:] == [("changes_requested", 11, BASE, None, None), ("changes_requested", 11, None, None, None)]
    assert [v.head_sha for v in krv.verdicts(REPO, 11)[:2]] == [None, BASE]


@pytest.mark.parametrize("landed", ["ready", "todo"])
def test_a_producer_s_send_back_right_after_a_reviewer_s_takes_nothing_from_it(conn, landed):
    """The card's last move is still the one out of review, and this send-back did not make it."""
    tid = _in_review(conn)
    if landed == "todo":
        kb.link_tasks(conn, kb.create_task(conn, title="p", assignee="worker"), tid)
        _raw(conn, tid, "review")
    _send_back(conn, tid, {"pr": OWN})
    assert kb.get_task(conn, tid).status == landed
    assert kb.request_sendback(conn, tid, payload={k: v for k, v in SENDBACK.items() if k != "head"}) == (True, "requeued")
    assert conn.execute("SELECT number, head_sha, comment_id, run_id, cycle_id, record FROM pr_verdicts "
                        "ORDER BY id DESC LIMIT 1").fetchone()[:] == (11, None, None, None, None, "{}")


def _again_blocked(conn, tid):
    _breaker(conn, tid)
    return tid


RECORDS = {   # each record function: the card before, and the verb that calls it
    "record_entry": (_card, lambda c, t: _raw(c, t, "review")),
    "record_exit": (_in_review, lambda c, t: _raw(c, t, "done")),
    "record_review": (_card, _review),
    "record_assigned": (_in_review, lambda c, t: kb.assign_task(c, t, "human:two")),
    "record_blocked_again": (lambda c: _again_blocked(c, _in_review(c)),
                             lambda c, t: kb.block_task(c, t, kind="needs_input", reason="x")),
    "record_end": (_in_review, lambda c, t: kb.complete_task(c, t, summary="ok")),
    "record_resume": (lambda c: _parked_card(c), lambda c, t: kb.unblock_task(c, t)),
    "record_reopened": (lambda c: _done(c), lambda c, t: kb.reopen_task(c, t, actor="apollo", reason="x", to_status="review")),
    "record_comment": (_in_review, lambda c, t: kb.add_comment(c, t, "worker", APPROVE) > 0),
}


def _parked_card(conn):
    tid = _in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    return tid


def _done(conn):
    tid = _in_review(conn)
    assert kb.complete_task(conn, tid, summary="ok")
    return tid


def test_every_record_function_has_a_fault_drill():
    assert set(RECORDS) == {name for name in vars(krv) if name.startswith("record_")}


@pytest.mark.parametrize("name", RECORDS)
def test_no_line_of_a_record_function_can_fail_a_board_verb_in_shadow(home, conn, caplog, name):
    """Every line, in turn, raises: in the function itself, and in what it hands to ``prepare`` and ``write``."""
    before, verb = RECORDS[name]

    def result(tid, answer):
        task = kb.get_task(conn, tid)
        return answer, task.status, task.assignee, [e.kind for e in kb.list_events(conn, tid)]

    rec.switch(home, reviews="off")
    tid = before(conn)
    want = result(tid, verb(conn, tid))
    rec.switch(home, reviews="shadow", mandatory_writes="shadow")
    codes, lines = set(), []

    def mine(frame, event, _arg):
        code = frame.f_code
        if code.co_filename == krv.__file__ and code.co_qualname.split(".")[0] == name:
            return line
        return None

    def line(frame, event, _arg):
        if event == "line":
            lines.append(frame.f_lineno)
            if len(lines) == at:
                codes.add(frame.f_code.co_qualname)
                raise RuntimeError("boom")
        return line

    at = 0
    while True:
        at += 1
        tid = before(conn)
        caplog.clear()
        lines.clear()
        old = sys.gettrace()
        sys.settrace(mine)
        try:
            answer = verb(conn, tid)
        finally:
            sys.settrace(old)
        assert result(tid, answer) == want, lines[-1:]
        if len(lines) < at:
            break
        assert caplog.text.count("failed in shadow") == 1, lines[-1:]
    assert at > 3 and name in codes and f"{name}.<locals>.rows" in codes


@pytest.mark.usefixtures("older_writers")
@pytest.mark.parametrize("name", ["reviews", "prs"])
def test_prepare_never_calls_its_function_with_the_switch_off(home, name):
    called = []
    rec.switch(home, reviews="off", prs="off")
    assert kr.prepare(name, lambda: called.append(1) or "read") is None and called == []
    rec.switch(home, **{name: "shadow"})
    assert kr.prepare(name, lambda: called.append(1) or "read") == "read" and called == [1]


@pytest.mark.usefixtures("older_writers")
def test_a_connection_older_than_the_switch_leaves_a_raw_move_to_the_next_verb(home):
    """``install_session`` decides as the connection opens. An end is found by any later verb; a raw entry is not a
    review of its own until a verb hands the card over, which is why the switch needs a restart of every writer."""
    rec.switch(home, reviews="off")
    with kb.connect_closing() as old:
        rec.switch(home, reviews="shadow")
        with kb.connect_closing() as new:
            ended, entered = _in_review(new), _card(new)
            _raw(old, ended, "ready")
            _raw(old, entered, "review")
            assert _cycles(new) == [("worker", "human:one", None)]   # the gap: nobody was told
            kb.add_comment(new, ended, "worker", APPROVE)
            kb.add_comment(new, entered, "worker", APPROVE)
            assert _cycles(new) == [("worker", "human:one", "withdrawn")]
            assert _verdicts(new, "verdict", "cycle_id") == [("no_verdict", 1), ("approve", None), ("approve", None)]
            assert kb.assign_task(old, entered, "human:two")
            assert _cycles(new, entered) == [(None, "human:two", None)]


@pytest.mark.parametrize("table, verb", [("pr_verdicts", "INSERT"), ("review_cycles", "UPDATE")])
@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("how", ["raw", "raw in a transaction", "after a verb"])
def test_a_cycle_closes_with_its_verdict_or_not_at_all(home, conn, caplog, mode, how, table, verb):
    tid = _in_review(conn)
    conn.execute(f"CREATE TRIGGER no BEFORE {verb} ON {table} BEGIN SELECT RAISE(ABORT, 'no'); END")
    rec.switch(home, reviews=mode, mandatory_writes=mode)

    def leave():
        if how == "raw":
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
        elif how == "raw in a transaction":
            _raw(conn, tid, "blocked")
        else:
            _forgetful_verb(conn, tid)
    stands = mode == "shadow" or how == "after a verb"   # a second look comes after the commit
    with contextlib.nullcontext() if stands else pytest.raises(sqlite3.Error):
        leave()
    assert (kb.get_task(conn, tid).status == "review") != stands
    assert _cycles(conn) == [("worker", "human:one", None)] and _verdicts(conn, "id") == []
    assert caplog.text.count("its rows are rolled back") == stands
    conn.execute("DROP TRIGGER no")
    if stands:   # it is still open, so the next look ends it
        kb.add_comment(conn, tid, "worker", APPROVE)
        assert _cycles(conn) == [("worker", "human:one", "withdrawn")]
        assert _verdicts(conn, "verdict", "cycle_id") == [("no_verdict", 1), ("approve", None)]


def test_a_cycle_does_not_close_without_the_verdict_table(home, conn):
    tid = _in_review(conn)
    rec.switch(home, mandatory_writes="shadow")
    conn.execute("DROP TABLE pr_verdicts")
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
    assert kb.get_task(conn, tid).status == "blocked" and _cycles(conn) == [("worker", "human:one", None)]


def test_on_gives_a_record_outside_any_transaction_one_of_its_own(home, conn):
    rec.switch(home, reviews="on")
    inside = []
    kr.write(conn, "reviews", lambda: inside.append(conn.in_transaction))
    with kb.write_txn(conn):
        kr.write(conn, "reviews", lambda: inside.append(conn.in_transaction))
    assert inside == [True, True] and not conn.in_transaction


def test_a_verdict_is_read_from_the_comment_as_it_is_stored(conn, operator):
    tid = _in_review(conn)
    kb.add_comment(conn, tid, "apollo", "    " + APPROVE)
    assert kb.list_comments(conn, tid)[0].body == APPROVE
    assert _verdicts(conn, "verdict", "number", "head_sha") == [("approve", 11, HEAD)]


# Which PR a send-back judged. GitHub is asked for a head its record does not give in full.

@pytest.fixture
def github(monkeypatch):
    from hermes_cli import kanban_handback_head as hh

    reads = []

    def gh(args):
        assert not reads.append(args[0])
        number = int(args[0].rsplit("/", 1)[1])
        return json.dumps({"head": {"sha": f"{number:040x}"}, "base": {"sha": BASE}}), ""
    monkeypatch.setattr(hh, "_default_reader", lambda: hh.read_pr)
    monkeypatch.setattr(hh, "_gh", gh)
    return reads


THIRD = f"{REPO}#13"
ELSEWHERE = "ANG-Ventures/hermes-agent"
LIVE = f"{11:040x}"   # the head of #11 on GitHub now


@pytest.mark.parametrize("handed, extra, reason, want", [
    ([[OWN]], {}, "fix x", 11),
    ([[OWN], [OTHER]], {}, "fix x", 12),             # the newest hand-back, not the first PR of the card
    ([[OWN, OTHER]], {"pr": OTHER}, "fix x", 12),
    ([[OWN, OTHER]], {}, "#12: fix x", 12),
    ([[OWN]], {"pr": THIRD}, "fix x", 13),
    ([[OWN, OTHER]], {}, f"https://github.com/{REPO}/pull/12: fix x", 12),
    ([[OWN, OTHER]], {}, f"PR#12, not {ELSEWHERE}#11 or other#11: fix x", 12),
    ([[OWN, f"{ELSEWHERE}#11"]], {}, "hermes-agent#11: fix x", f"{ELSEWHERE}#11"),
    ([[OWN]], {}, f"Regression in https://github.com/{ELSEWHERE}/pull/11", None),
    ([[OWN]], {}, f"Regression in {ELSEWHERE}#11", None),
    ([[OWN]], {}, "Regression in PR#12", None),
    ([[OWN]], {}, "Regression in pull/12", None),
    ([[OWN]], {}, "PR #11 broke what PR #12 fixed", 11),
    ([[OWN]], {}, "finding #2: land it after hermes-home#12", 11),   # a related PR, as reasons name one
])
@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_send_back_s_event_names_the_diff_it_judged(home, conn, github, mode, handed, extra, reason, want):
    rec.switch(home, reviews=mode)
    tid = _card(conn)
    for i, prs in enumerate(handed):
        if i:
            _send_back(conn, tid)
            assert kb.claim_task(conn, tid)
        _review(conn, tid, metadata={"pr_urls": prs})
    github.clear()
    ok, why = kb.request_changes(conn, tid, reason=reason, claimer="reviewer", coverage=json.dumps({**LENSES, **extra}))
    assert ok, why
    said = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    if want is None:
        assert "pr" not in said
        return
    repo, number = want.split("#") if isinstance(want, str) else (REPO, want)
    # GitHub has another head by now: the event keeps the one the record says was read
    assert (said["pr"], said["head_sha"], said.get("base_sha")) == (f"{repo}#{number}", HEAD, None)
    assert github == []
    if mode == "shadow":
        assert _ends(conn)[-1][:4] == ("changes_requested", int(number), HEAD, None)


@pytest.mark.parametrize("reason, over, want", [
    ("#12: fix CI", {}, (12, 12)),
    (f"https://github.com/{REPO}/pull/12 is red", {}, (12, 12)),
    ("fix CI", {}, (11, 11)),
    ("land it after hermes-home#99", {}, (11, 11)),
    ("Operator read, 10:00. One push, then hand back. " + "x " * 30 + "Land order: hermes-home#12 second", {}, (11, 11)),
    ("x" * 96 + " #123", {}, (11, 11)),                         # cut inside the number it is no #12
    ("#12: rebase on #11", {}, (11, 11)),                       # names no one PR: the routed one, as before
    ("#12: fix CI", {"pr": OWN}, (11, 11)),                     # explicit keys win
    ("#12: fix CI", {"head_sha": HEAD}, (12, HEAD)),
    ("fix CI", {"pr": OTHER}, (12, 12)),                        # with the head of the PR they name
    ("fix CI", {"pr": OTHER, "head_sha": HEAD}, (12, HEAD)),
])
@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_the_flat_form_records_the_pr_its_reason_names(home, conn, github, monkeypatch, mode, reason, over, want):
    """Prism 83eda94b6e35: the card's first PR was filled in before the reason was read."""
    from tests.hermes_cli.test_kanban_records_prs import _cli

    rec.switch(home, reviews=mode)
    tid = _in_review(conn, metadata={"pr_urls": [OWN, OTHER]})
    flags = ["--json", json.dumps(over)] if over else []
    assert _cli("request-changes", tid, "--body", reason, "--finding", "fix CI", "--lens", "all=done", *flags,
                "--operator", "apollo: reader") == 0
    said = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    number, head = want
    assert (said["pr"], said["head_sha"]) == (f"{REPO}#{number}", head if isinstance(head, str) else f"{head:040x}")


@pytest.mark.parametrize("reason, finding, want", [
    # live send-backs 4944673 and 5187814: the opening PR is approved or merged, the fault is in the routed one
    ("Apollo's call. (1) hermes-home#12 read whole. Sound. Stamping.\n" + "x " * 50 + "(2) hermes-home#11: drop your row.",
     "hermes-home#11 adds a key main already has", 11),
    ("half in. hermes-home#12 merged and live. " + "x " * 50 + "One round on #11", "#11 red in setup", 11),
    ("hermes-home#12 lands as it is, " + "x " * 50 + "but only after #11: fix its P1", "a false confirmation", 11),   # nobody says which
    ("hermes-home#12 and " + "x " * 50 + "#11", "#12 and #11 are both red", 11),
    ("hermes-home#12 is sound, stamping. One fault left.", "hermes-home#11 adds a key main already has", 11),
    # 4587965: the PR left alone is named too; the finding says which one is sent back
    ("hermes-home#12 only: its lint is red. " + "x " * 50 + "Do NOT push to hermes-home#11.", "hermes-home#12 lint red", 12),
])
def test_a_reason_that_names_several_prs_moves_the_record_only_to_the_one_its_finding_names(
        home, conn, github, reason, finding, want):
    from tests.hermes_cli.test_kanban_records_prs import _cli

    tid = _in_review(conn, metadata={"pr_urls": [OWN, OTHER]})
    assert _cli("request-changes", tid, "--body", reason, "--finding", finding, "--lens", "all=done",
                "--operator", "apollo: reader") == 0
    said = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    assert (said["pr"], said["head_sha"]) == (f"{REPO}#{want}", f"{want:040x}")


@pytest.mark.parametrize("record, head, base", [
    # GitHub's base is not the base the reviewer saw: with none in the record there is none
    ({"head_sha": "n/a: not read"}, None, None),                         # nor is GitHub's head the one he read
    ({"head_sha": "n/a: not read", "base_sha": "c" * 40}, None, None),   # a base alone is of no known diff
    ({"head_sha": LIVE}, LIVE, None),
    ({"head_sha": LIVE[:39]}, LIVE, None),
    ({"head_sha": LIVE[:39], "base_sha": "c" * 40}, LIVE, "c" * 40),
    ({"head_sha": "DEADBEE"}, None, None),                               # pushed since: nobody read the head of now
    ({"head_sha": "deadbee", "base_sha": "c" * 40}, None, None),
    ({"head_sha": LIVE, "base_sha": "c" * 40}, LIVE, "c" * 40),          # the base branch has moved on since
    ({"head_sha": HEAD, "base_sha": "c" * 40}, HEAD, "c" * 40),
    ({"head_sha": HEAD}, HEAD, None),                                    # and the PR too
])
@pytest.mark.parametrize("inline", [True, False])
def test_a_send_back_records_the_diff_its_reviewer_read(conn, github, record, head, base, inline):
    tid = _in_review(conn)
    assert kb.claim_review_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    said = {**LENSES, "pr": OWN, **record}
    if not inline:
        kb.add_comment(conn, tid, "reviewer", _coverage(**said), run_id=run)
    ok, why = kb.request_changes(conn, tid, reason="fix x", expected_run_id=run, coverage=json.dumps(said) if inline else None)
    assert ok, why
    event = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    assert (event["pr"], event.get("head_sha"), event.get("base_sha")) == (OWN, head, base)
    assert _ends(conn) == [("changes_requested", 11, head, base, 1)]


@pytest.mark.parametrize("reason, want", [("fix CI", 12), ("fix CI of #11", 11)])
def test_a_send_back_that_names_no_pr_is_not_about_a_merged_one(home, conn, github, reason, want):
    """The newest hand-back names #11, which has merged since; #12 is still open."""
    rec.switch(home, reviews="shadow", prs="on")
    tid = _in_review(conn, metadata={"pr_urls": [OTHER]})
    _send_back(conn, tid, {"pr": OTHER})
    assert kb.claim_task(conn, tid)
    _review(conn, tid, metadata={"pr_urls": [OWN]})
    conn.execute("UPDATE card_prs SET ended_at = 1, end_reason = 'merged' WHERE number = 11")
    assert conn.execute("SELECT count(*) FROM card_prs WHERE ended_at IS NULL AND role = 'implements'").fetchone()[0] == 1
    ok, why = kb.request_changes(conn, tid, reason=reason, claimer="reviewer", coverage=json.dumps(LENSES))
    assert ok, why
    assert [e.payload["pr"] for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1].lower() == f"{REPO}#{want}".lower()


@pytest.mark.parametrize("read, want", [(HEAD, None), ("deadbee", None), (LIVE[:39], LIVE), ("n/a: not read", None)])
def test_a_head_of_a_pr_nobody_named_does_not_replace_the_one_that_was_read(conn, github, monkeypatch, read, want):
    monkeypatch.setattr(kb, "_send_back_routed_head", lambda conn, tid: LIVE)
    tid = _in_review(conn, metadata={"pr_urls": [OWN, OTHER]})
    _send_back(conn, tid, {"head_sha": read})
    assert [e.payload.get("head_sha") for e in kb.list_events(conn, tid) if e.kind == "changes_requested"] == [want]


@pytest.mark.parametrize("claimer, how, proof", [
    ("default", "nobody", "unverified"), ("apollo", "nobody", "unverified"), ("reviewer", "nobody", "worker_run"),
    ("apollo", "session", "operator"), ("reviewer", "session", "machine"), ("default", "bare claim", "unverified"),
    ("reviewer", "worker", "worker_run"), ("apollo", "typed in chat", "unverified"),
])
def test_an_inline_record_is_proven_as_its_comment_is(conn, monkeypatch, operator, claimer, how, proof):
    """The link to the run it closes proves nothing: a parked send-back opens that run itself (test_actor_stamp.py)."""
    from hermes_cli import kanban_actors as actors
    from hermes_cli import kanban_db_dispatch as kbd

    tid, extra = _in_review(conn), {}
    if how in ("bare claim", "worker"):
        extra["expected_run_id"] = kb.claim_review_task(conn, tid).current_run_id
        assert how == "bare claim" or kbd._set_worker_pid(conn, tid, os.getpid())
    elif how != "nobody":
        extra["session_ref"] = "0123456789ab"
        monkeypatch.setattr(actors, "_typed_in_chat", lambda: how == "typed in chat")
    said = {**LENSES, "items": ["CHANGES REQUESTED: one finding"]}   # an operator's words hold; nobody else's do
    ok, why = kb.request_changes(conn, tid, reason="fix", claimer=claimer, coverage=json.dumps(said), **extra)
    assert ok, why
    run = conn.execute("SELECT max(id) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0]
    rows = conn.execute("SELECT proof, by_actor, run_id FROM pr_verdicts WHERE event_id IS NULL").fetchall()
    assert [tuple(r) for r in rows] == [(proof, claimer, run)] * (2 if proof == "operator" else 1)


def test_a_send_back_names_the_pr_of_the_record_its_run_posted(conn, github):
    tid = _in_review(conn, metadata={"pr_urls": [OTHER, THIRD]})
    run = _held(conn, tid)
    ok, why = kb.request_changes(conn, tid, reason="fix x", expected_run_id=run)
    assert ok, why
    assert [e.payload["pr"] for e in kb.list_events(conn, tid) if e.kind == "changes_requested"] == [OWN]


@pytest.mark.parametrize("fault", ["several PRs", "gh down", "not a PR", "raises"])
def test_a_send_back_names_only_what_is_known_of_its_diff(conn, github, monkeypatch, fault):
    from hermes_cli import kanban_handback_head as hh

    monkeypatch.setattr(kb, "_send_back_routed_head", lambda conn, tid: HEAD)
    if fault != "several PRs":
        def gh(args):
            if fault == "raises":
                raise OSError("no gh")
            return ("", "gh rc=1") if fault == "gh down" else ("[1]", "")
        monkeypatch.setattr(hh, "_gh", gh)
    tid = _in_review(conn, metadata={"pr_urls": [OWN, OTHER] if fault == "several PRs" else [OWN]})
    _send_back(conn, tid, {"head_sha": HEAD if fault == "several PRs" else LIVE[:9]})
    said = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    assert (said.get("pr"), said.get("head_sha"), said.get("base_sha")) == (
        (None, HEAD, None) if fault == "several PRs" else (OWN, None, None))


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("base", ["c" * 40, None])
def test_a_send_back_whose_record_names_the_head_does_not_ask_github(home, conn, github, mode, base):
    rec.switch(home, reviews=mode)
    tid = _in_review(conn, metadata={"pr_urls": [OWN, OTHER]})
    github.clear()
    _send_back(conn, tid, {"pr": OTHER, **({"base_sha": base} if base else {})})
    said = [e.payload for e in kb.list_events(conn, tid) if e.kind == "changes_requested"][-1]
    assert (said.get("pr"), said.get("head_sha"), said.get("base_sha")) == (OTHER, HEAD, base)
    assert github == []


@pytest.mark.parametrize("kind, want", [("human", ("operator", "operator")), ("machine", ("review", "machine"))])
@pytest.mark.parametrize("record", [{"verdict": "CHANGES_REQUESTED"}, {"items": ["CHANGES REQUESTED: one finding"]}])
def test_a_machine_s_send_back_with_a_record_is_no_operator_s_hold(conn, monkeypatch, operator, kind, want, record):
    monkeypatch.setattr(kb, "_operator_send_back_refusal", lambda *a: None)
    tid = _in_review(conn)
    ok, why = kb.request_changes(conn, tid, reason="CI red", claimer="apollo", operator="apollo: CI red",
                                 operator_kind=kind, session_ref="0123456789ab", coverage=json.dumps({**LENSES, **record}))
    assert ok, why
    rows = _verdicts(conn, "kind", "proof")
    assert len(rows) > 1 and set(rows) == {want}


def _stalled(conn, tid, monkeypatch):
    for name, answer in (("_worker_cpu_active", False), ("_terminate_reclaimed_worker", {"terminated": True}),
                         ("_worker_survived_termination", False), ("_dead_claim_release_voided", False)):
        monkeypatch.setattr(kb, name, lambda *a, answer=answer, **kw: answer)
    from hermes_cli import kanban_db_dispatch as kbd

    now = int(kb.time.time())
    for _ in range(3):   # the third stall blocks the card
        assert kb.claim_review_task(conn, tid)
        run = kb.get_task(conn, tid).current_run_id
        conn.execute("UPDATE task_runs SET started_at = ?, worker_pid = 99999750 WHERE id = ?", (now - 2000, run))
        conn.execute("UPDATE tasks SET worker_pid = 99999750, started_at = ? WHERE id = ?", (now - 2000, tid))
        assert kbd.heartbeat_worker(conn, tid, expected_run_id=run, progress_at=now - 2000)
        assert kb.detect_progress_stalls(conn, stall_seconds=900, reclaim_seconds=1500) == [tid]


def _dispatcher_comment(conn, tid):
    with kb.write_txn(conn):
        kb._insert_dispatcher_comment(conn, tid, "no worker for this card")


def _inserted(conn, tid):
    with kb.write_txn(conn):
        kb._insert_comment(conn, tid, "worker", APPROVE, 1)


def _approve_run(conn, tid):
    assert kb.claim_review_task(conn, tid)
    assert kb.complete_task(conn, tid, summary="ok", metadata={"head_sha": HEAD})


_DONE, _NO, _BACK = ("approve", True), ("no_verdict", True), ("changes_requested", True)
# Every function of kanban_db.py that inserts a comment or names the end of a review, how often it does each, and the
# rows it leaves: ``(verdict, has a cycle)``.
SITES = {
    "_add_comment_txn": ({"insert": 2}, [(lambda c, t, m: kb.add_comment(c, t, "worker", APPROVE), [_DONE])]),
    "_insert_comment": ({"insert": 1}, [(lambda c, t, m: _inserted(c, t), [_DONE])]),
    "_insert_dispatcher_comment": ({"insert": 1}, [(lambda c, t, m: _dispatcher_comment(c, t), [])]),   # never a verdict
    "complete_task": ({"end": 1}, [(lambda c, t, m: _approve_run(c, t), [_DONE, _NO])]),
    "block_task": ({"end": 1}, [(lambda c, t, m: kb.block_task(c, t, kind="needs_input", reason="x"), [_NO])]),
    "request_changes": ({"end": 1, "insert": 1}, [(lambda c, t, m: _send_back(c, t, {"verdict": "approve"}), [_DONE, _BACK])]),
    "request_sendback": ({"end": 3}, [
        (lambda c, t, m: kb.request_sendback(c, t, payload=dict(SENDBACK)), [_BACK]),
        (lambda c, t, m: [kb.request_sendback(c, t, payload=dict(SENDBACK)) for _ in range(2)],
         [_BACK, ("changes_requested", False)]),
        (lambda c, t, m: [kb.request_sendback(c, t, payload=dict(SENDBACK)), kb.claim_task(c, t),
                          kb.request_sendback(c, t, payload=dict(SENDBACK))], [_BACK, ("changes_requested", False)])]),
    "triage_resolve_task": ({"end": 1, "insert": 1}, [
        (lambda c, t, m: [_drag_to_triage(c, t), kb.triage_resolve_task(c, t, to="done", reason="ok\n" + APPROVE,
                                                                       actor="worker")], [_DONE, _NO])]),
    "archive_task": ({"end": 1}, [(lambda c, t, m: kb.archive_task(c, t), [_NO])]),
    "detect_progress_stalls": ({"end": 1}, [(_stalled, [_NO])]),
}


def test_every_comment_insert_and_every_end_of_a_review_leaves_its_rows(conn, monkeypatch):
    found = {}
    for fn in ast.parse(Path(kb.__file__).read_text(encoding="utf-8")).body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        counts = collections.Counter(
            "end" if isinstance(n, ast.Call) else "insert" for n in ast.walk(fn)
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "record_end"
            or isinstance(n, ast.Constant) and "INSERT INTO task_comments" in str(n.value))
        if counts:
            found[fn.name] = dict(counts)
    assert found == {name: counts for name, (counts, _drives) in SITES.items()}
    for name, (_counts, drives) in SITES.items():
        for drive, want in drives:
            tid = _in_review(conn)
            with monkeypatch.context() as m:
                drive(conn, tid, m)
            rows = conn.execute("SELECT verdict, cycle_id IS NOT NULL FROM pr_verdicts WHERE task_id = ? ORDER BY id", (tid,))
            assert (name, [(v, bool(c)) for v, c in rows]) == (name, want)


# --- reads ----------------------------------------------------------------------------------------

def test_reads_cover_every_board_newest_first(conn):
    a = _in_review(conn)
    kb.add_comment(conn, a, "worker", APPROVE)
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        b = kb.create_task(other, title="b", assignee="worker", board="other")
        kb.add_comment(other, b, "worker", _coverage(verdict="reject", pr=OWN.upper(), head_sha=HEAD))
        other.execute("UPDATE pr_verdicts SET created_at = created_at + 5")
    kb.add_comment(conn, a, "worker", _coverage(findings=1))
    kb.add_comment(conn, a, "worker", _coverage(verdict="approve", pr=OTHER, head_sha=HEAD))
    assert [(v.verdict, v.board) for v in krv.verdicts(REPO, 11)] == [("changes_requested", "other"), ("approve", "default")]
    assert [v.verdict for v in krv.verdicts(REPO, 11, task_ids=[a])] == ["changes_requested", "no_verdict", "approve"]
    assert krv.open_cycle(a).reviewer == "human:one" and krv.open_cycle(b) is None and krv.last_cycle(b) is None
    _send_back(conn, a)
    assert krv.open_cycle(a) is None and krv.last_cycle(a).outcome == "changes_requested"


def test_a_board_that_cannot_answer_raises(home, conn):
    _card(conn)
    conn.close()
    rec.make_legacy(kb.kanban_db_path())
    for read in (lambda: krv.open_cycle("t_0000000a"), lambda: krv.last_cycle("t_0000000a"), lambda: krv.verdicts(REPO, 11)):
        with pytest.raises(kr.RecordsAbsent):
            read()


# --- Linear ---------------------------------------------------------------------------------------

def _linear(home, name, fake):
    kb.init_db(home / name)
    conn = kb.connect(home / name)
    transport = wire._transport(conn, fake)
    e = cap.enrollment(conn)
    return conn, transport, lin.InEnrollment(e.namespace, e.enrollment_id, intake.Enrollment(wire.NS, wire.ORG, wire.TEAM))


def test_a_send_back_to_a_human_implementer_is_a_send_back(conn):
    tid = _in_review(conn)
    conn.execute("UPDATE task_events SET payload = json_set(payload, '$.implementer', 'human:builder') "
                 "WHERE kind = 'review_requested'")
    _send_back(conn, tid)
    assert kb.get_task(conn, tid).status == "todo"
    assert _cycles(conn) == [("worker", "human:one", "changes_requested")]


def test_a_board_rebuilt_from_linear_has_a_person_s_verdict_and_not_the_rows_with_no_source_there(home, monkeypatch, operator):
    """In Linear: a person's comments. Not in Linear: this app's own comments, hand-offs and send-backs."""
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, transport, enr = _linear(home, "a.db", fake)
    tid = _card(a, "alpha card")
    assert lo.flush(a, tid, transport).status == lo.CONFIRMED
    fake.person_comment(wire._rid(a, "card", tid), "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", APPROVE)
    lin.poll(a, enr, transport)
    kb.add_comment(a, tid, "apollo", _coverage(verdict="approve", pr=OTHER, head_sha=HEAD))
    _review(a, tid)
    _send_back(a, tid)
    lo.flush(a, tid, transport)
    fake.person_edit(wire._rid(a, "card", tid))
    b, transport, enr = _linear(home, "b.db", fake)
    lin.rebuild(b, enr, transport)
    cols = ("verdict", "repo", "number", "head_sha", "kind", "proof", "record", "run_id", "cycle_id")
    local, rebuilt = _verdicts(a, *cols), _verdicts(b, *cols)
    assert rebuilt == local[:1] == [("approve", REPO.lower(), 11, HEAD, "review", "machine", APPROVE.partition(": ")[2],
                                     None, None)]
    assert [v[0] for v in local[1:]] == ["approve", "no_verdict", "changes_requested"]
    assert _cycles(a) == [("worker", "human:one", "changes_requested")] and _cycles(b) == []
    for c in (a, b):
        with contextlib.suppress(sqlite3.Error):
            c.close()
