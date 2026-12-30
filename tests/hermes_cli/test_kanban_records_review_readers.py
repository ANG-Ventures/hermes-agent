"""Review routing survives removal of event history."""
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_records_reviews as board


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, reviews="on")
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


def test_handoffs_and_unblock_without_events(conn):
    tid = board._in_review(conn)
    assert kb.assign_task(conn, tid, "human:two")
    assert kb.claim_review_task(conn, tid)
    board._review(conn, tid, reviewer="human:three")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    conn.execute("DELETE FROM task_events WHERE task_id=?", (tid,))
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    assert kb._latest_review_provenance(conn, tid) == "human:three"
    conn.execute("DELETE FROM task_events WHERE task_id=?", (tid,))
    board._send_back(conn, tid)
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", "worker")


def test_claim_role_and_switch(conn, tmp_path, caplog):
    tid = board._in_review(conn)
    assert kb.claim_review_task(conn, tid)
    conn.execute("DELETE FROM task_events WHERE kind='claimed'")
    assert kb._retry_status_for_run(conn, tid) == "review"
    home = tmp_path / ".hermes"
    rec.switch(home, reviews="shadow")
    assert kb._retry_status_for_run(conn, tid) == "ready"
    assert f"record_mismatch name=reviews key={tid}" in caplog.text
    conn.execute("DROP TABLE review_cycles")
    with pytest.raises(sqlite3.Error):
        kb._review_handoff_implementer(conn, tid)
    rec.switch(home, reviews="off")
    assert kb._review_handoff_implementer(conn, tid) == "worker"


def test_unknown_implementer_refuses_both_sendbacks(conn):
    tid = board._in_review(conn)
    conn.execute("UPDATE review_cycles SET implementer=NULL")
    payload = {"reason": "redo", "source": next(iter(kb.SENDBACK_SOURCES)), "summary": "fix"}
    for ok, error in (kb.request_sendback(conn, tid, payload=payload),
                      kb.request_changes(conn, tid, reason="redo", claimer="reviewer",
                                         coverage=json.dumps(board.LENSES))):
        assert not ok and "name" in error
    assert kb.get_task(conn, tid).status == "review"


def test_fill_undo_only_ids_actually_written(conn, capsys):
    tid = board._in_review(conn)
    assert kb.claim_review_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    other = board._card(conn, "other")
    untouched = kb.get_task(conn, other).current_run_id
    conn.execute("UPDATE task_runs SET role=NULL WHERE task_id=?", (tid,))
    assert kb._retry_status_for_run(conn, tid) == "review"
    assert kb.fill_open_run_roles(conn) == [run]
    assert conn.execute("SELECT role FROM task_runs WHERE id=?", (run,)).fetchone()[0] is None
    capsys.readouterr()
    changed = kb.fill_open_run_roles(conn, apply=True)
    assert changed == [run] and str(run) in capsys.readouterr().out
    assert kb.fill_open_run_roles(conn, apply=True) == []
    assert conn.execute("SELECT role FROM task_runs WHERE id=?", (run,)).fetchone()[0] == "review"
    conn.executemany("UPDATE task_runs SET role=NULL WHERE id=?", [(i,) for i in changed])
    assert conn.execute("SELECT role FROM task_runs WHERE id=?", (untouched,)).fetchone()[0] == "implement"

RED = {"source": "ci-red", "reason": "red", "summary": "fix"}


def test_demoted_review_keeps_operator_assignment(conn):
    tid = board._in_review(conn, reviewer="reviewer-a")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert not kb.claim_review_task(conn, tid)
    assert kb.get_task(conn, tid).status == "todo"
    assert kb.assign_task(conn, tid, "reviewer-b")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "reviewer-b"


def test_sendback_ends_parked_review_before_promotion(conn):
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "todo"
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert board._cycles(conn, tid) == [("worker", "reviewer-a", "changes_requested")]
    assert kb.complete_task(conn, parent, summary="done")
    kb.recompute_ready(conn)
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", "worker")


def test_audit_gc_preserves_parked_review(conn):
    tid = board._in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    conn.execute("UPDATE task_status_audit SET changed_at=0")
    assert kb.gc_status_audit(conn) > 0
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    assert kb._review_handoff_implementer(conn, tid) == "worker"

def test_bad_claim_is_reported_not_filled(conn, caplog):
    bad = board._card(conn, "bad")
    good = board._card(conn, "good")
    conn.execute("UPDATE task_runs SET role=NULL")
    conn.execute("UPDATE task_events SET payload='[]' WHERE task_id=? AND kind='claimed'", (bad,))
    assert kb.fill_open_run_roles(conn, apply=True) == [kb.get_task(conn, good).current_run_id]
    assert f"run={kb.get_task(conn, bad).current_run_id}" in caplog.text
    assert conn.execute("SELECT role FROM task_runs WHERE task_id=?", (bad,)).fetchone()[0] is None
