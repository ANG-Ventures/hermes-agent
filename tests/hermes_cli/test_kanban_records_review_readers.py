"""Review routing survives removal of event history."""
import contextlib
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_lifecycle_repair import repair
from hermes_cli.kanban_records_reviews import fill_open_run_roles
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
    for mode in ("shadow", "off"):
        rec.switch(home, reviews=mode)
        assert kb._review_handoff_implementer(conn, tid) == "worker"
    assert "field=implementer old='worker' new=unreadable" in caplog.text
    rec.switch(home, reviews="on")
    with pytest.raises(sqlite3.Error):
        kb._review_handoff_implementer(conn, tid)


@pytest.mark.parametrize("verb", ["unblock", "request_changes", "request_sendback"])
def test_unreadable_cycles_change_no_verb_in_shadow_and_refuse_it_in_on(conn, tmp_path, caplog, verb):
    def run():
        if verb == "unblock":
            return kb.unblock_task(conn, tid)
        if verb == "request_sendback":
            return kb.request_sendback(conn, tid, payload={"reason": "redo", "source": "ci-red", "summary": "fix"})[0]
        return kb.request_changes(conn, tid, reason="redo", claimer="reviewer", coverage=json.dumps(board.LENSES))[0]
    home, tid = tmp_path / ".hermes", board._in_review(conn)
    assert verb != "unblock" or kb.block_task(conn, tid, kind="needs_input", reason="x")
    conn.execute("DROP TABLE review_cycles")
    before = tuple(kb.get_task(conn, tid).__dict__.items())
    rec.switch(home, reviews="on")
    with pytest.raises(sqlite3.Error):
        run()
    assert tuple(kb.get_task(conn, tid).__dict__.items()) == before
    rec.switch(home, reviews="shadow", mandatory_writes="shadow")
    assert run() and "new=unreadable" in caplog.text
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == (("review", "human:one") if verb == "unblock" else ("ready", "worker"))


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
    assert fill_open_run_roles(conn) == [run]
    assert conn.execute("SELECT role FROM task_runs WHERE id=?", (run,)).fetchone()[0] is None
    capsys.readouterr()
    changed = fill_open_run_roles(conn, apply=True)
    assert changed == [run] and str(run) in capsys.readouterr().out
    assert fill_open_run_roles(conn, apply=True) == []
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
    assert fill_open_run_roles(conn, apply=True) == [kb.get_task(conn, good).current_run_id]
    assert f"run={kb.get_task(conn, bad).current_run_id}" in caplog.text
    assert conn.execute("SELECT role FROM task_runs WHERE task_id=?", (bad,)).fetchone()[0] is None


@pytest.mark.parametrize("legacy", [False, True])
def test_demoted_assignment_needs_positive_provenance(conn, legacy):
    tid = board._in_review(conn, reviewer="reviewer-a")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert not kb.claim_review_task(conn, tid)
    if legacy:
        conn.execute("DELETE FROM review_assignments WHERE task_id=?", (tid,))
    conn.execute("DELETE FROM task_events WHERE task_id=?", (tid,))
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == ("reviewer-a" if legacy else "worker")


def test_off_does_not_access_assignment_table(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, reviews="off")
    kb.init_db()
    with rec.older_writers(), kb.connect_closing() as c:   # the writers need the table; the readers may not ask for it
        c.execute("DROP TABLE review_assignments")
        tid = board._in_review(c, reviewer="reviewer-a")
        assert kb.assign_task(c, tid, "reviewer-b")
        assert kb._assignment_in_review(c, tid)


def test_pruned_override(conn):
    tid = board._in_review(conn, reviewer="reviewer-a")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert not kb.claim_review_task(conn, tid)
    for name in ("reviewer-b", "reviewer-a"):
        assert kb.assign_task(conn, tid, name)
    conn.execute("DELETE FROM task_events WHERE task_id=?", (tid,))
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "reviewer-a"


def test_unstamped_blocked_assignment(conn):
    tid = board._in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert kb.assign_task(conn, tid, "reviewer-b")
    conn.execute("UPDATE task_events SET payload=json_remove(payload,'$.status_after') WHERE kind='assigned'")
    assert kb.unblock_task(conn, tid)
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "reviewer-b"


def test_typed_breaker_resume(conn):
    tid = board._in_review(conn)
    assert kb.claim_review_task(conn, tid)
    assert kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1,
                                   release_claim=True, end_run=True, block_kind="needs_input")
    assert kb.unblock_task(conn, tid)
    assert board._cycles(conn, tid) == [("worker", "human:one", None)]
    board._send_back(conn, tid)
    assert kb.get_task(conn, tid).assignee == "worker"


def test_pruned_claim_verdict(conn):
    tid = board._in_review(conn)
    board._held(conn, tid)
    board._review(conn, tid, reviewer="human:two")
    assert kb.claim_review_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    conn.execute("DELETE FROM task_events WHERE kind='claimed' AND run_id=?", (run,))
    ok, why = kb.request_changes(conn, tid, reason="redo", expected_run_id=run,
                                 coverage=json.dumps({**board.LENSES, "head_sha": board.BASE, "pr": board.OWN}))
    assert ok, why
    assert board._verdicts(conn, "verdict", "run_id", "head_sha")[-1] == ("changes_requested", run, board.BASE)


@pytest.mark.parametrize("pruned", ["kind='claimed' AND run_id=(SELECT current_run_id FROM tasks WHERE id=task_id)", "1"],
                         ids=["claim", "history"])
@pytest.mark.parametrize("reviewer", ["human:one", "reviewer-a"])
def test_retry_of_a_pruned_claim_keeps_the_implementer_after_a_rollback(conn, tmp_path, pruned, reviewer):
    tid = board._in_review(conn, reviewer=reviewer)
    assert kb.claim_review_task(conn, tid)
    conn.execute(f"DELETE FROM task_events WHERE task_id=? AND ({pruned})", (tid,))
    assert not kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=2,
                                       release_claim=True, end_run=True)
    assert kb.get_task(conn, tid).status == "review"
    assert [json.loads(e[0])["implementer"] for e in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))] == ["worker"]
    rec.switch(tmp_path / ".hermes", reviews="shadow")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


@pytest.mark.parametrize("claim_kept", [False, True])
@pytest.mark.parametrize("then", ["on", "shadow", "off"])
def test_a_retry_of_round_two_names_its_builder_when_only_round_one_s_hand_off_is_left(conn, tmp_path, then, claim_kept):
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.claim_review_task(conn, tid)   # an exit of round one that ends nothing
    board._send_back(conn, tid, expected_run_id=kb.get_task(conn, tid).current_run_id)
    assert kb.assign_task(conn, tid, "bob") and kb.claim_task(conn, tid)
    board._review(conn, tid, reviewer="reviewer-a")
    assert kb.claim_review_task(conn, tid)
    conn.execute("DELETE FROM task_events WHERE id=(SELECT max(id) FROM task_events WHERE task_id=? AND kind='review_requested')", (tid,))
    if not claim_kept:
        conn.execute("DELETE FROM task_events WHERE kind='claimed' AND run_id=(SELECT current_run_id FROM tasks WHERE id=?)", (tid,))

    def crash():
        assert not kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=9, release_claim=True, end_run=True)
        assert kb.get_task(conn, tid).status == "review"
        return [json.loads(e[0])["implementer"] for e in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested' ORDER BY id", (tid,))]
    assert crash() == ["worker", "bob"]
    assert kb.claim_review_task(conn, tid)
    assert crash() == ["worker", "bob"]   # the hand-off of this round is there now
    assert board._cycles(conn, tid) == [("worker", "reviewer-a", "changes_requested"), ("bob", "reviewer-a", None)]
    rec.switch(tmp_path / ".hermes", reviews=then)
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "bob"


def test_retry_makes_up_no_implementer_the_hand_off_does_not_name(conn, tmp_path):
    tid = kb.create_task(conn, title="t", assignee="reviewer-a")
    board._review(conn, tid, reviewer="reviewer-a")
    assert kb.claim_review_task(conn, tid)
    conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='claimed'", (tid,))
    assert not kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=2,
                                       release_claim=True, end_run=True)
    assert [json.loads(e[0])["implementer"] for e in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))] == [None]
    rec.switch(tmp_path / ".hermes", reviews="shadow")
    ok, why = kb.request_sendback(conn, tid, payload=RED)
    assert not ok and "no valid implementer" in why
    assert kb.get_task(conn, tid).status == "review"


def _crash_review(conn, tid):
    assert kb.claim_review_task(conn, tid)
    assert not kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=9, release_claim=True, end_run=True)
    assert kb.get_task(conn, tid).status == "review"


@pytest.mark.parametrize("mode", ["on", "off"])
@pytest.mark.parametrize("back", ["blocked", "blocked by its run"])
def test_a_retry_after_a_wake_keeps_the_hand_off_that_names_nobody(conn, tmp_path, mode, back):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = kb.create_task(conn, title="t", assignee="reviewer-a")
    board._review(conn, tid, reviewer="reviewer-a")
    if back == "blocked by its run":
        assert kb.claim_review_task(conn, tid)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.unblock_task(conn, tid)
    assert conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='review_requested' AND "
                        "json_extract(payload, '$.source')='lifecycle_entry_repair'", (tid,)).rowcount == 1
    _crash_review(conn, tid)
    assert [json.loads(e[0])["implementer"] for e in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))] == [None]


@pytest.mark.parametrize("mode,pruned", [
    ("shadow", "wake"), ("on", "wake"),   # the hand-off event of the wake is gone
    ("on", "all"),                        # the first one too: only the records tell
])
def test_a_review_retry_keeps_the_builder_named_while_the_review_waited(conn, tmp_path, caplog, mode, pruned):
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.assign_task(conn, tid, "builder-b")
    rec.switch(tmp_path / ".hermes", reviews="off")
    assert kb.assign_task(conn, tid, "builder-c") and kb.unblock_task(conn, tid)
    first = conn.execute("SELECT min(id) FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,)).fetchone()[0]
    assert conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='review_requested' AND id>=?",
                        (tid, first + (pruned == "wake"))).rowcount == 1 + (pruned == "all")
    _crash_review(conn, tid)
    rec.switch(tmp_path / ".hermes", reviews=mode)
    caplog.clear()
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "builder-c"
    assert "field=assignment" not in caplog.text


def _reopened_raw_review(conn):
    """A card whose last cycle has no implementer, reopened out of review."""
    tid = board._card(conn)
    board._raw(conn, tid, "review")
    assert kb.complete_task(conn, tid, summary="done")
    assert kb.reopen_task(conn, tid, actor="apollo", reason="reopen", to_status="ready")[0]
    assert kb._last_cycle(conn, tid)["implementer"] is None
    return tid


def test_assigned_card_needs_no_implementer_for_a_sendback(conn):
    tid = _reopened_raw_review(conn)
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", "worker")


@pytest.mark.parametrize("stamped", [True, False])
def test_demoted_review_without_implementer_needs_a_name(conn, stamped):
    tid = kb.create_task(conn, title="t", assignee="worker")
    board._raw(conn, tid, "review")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert kb.assign_task(conn, tid, "human:one")
    assert not kb.claim_review_task(conn, tid)
    assert kb.get_task(conn, tid).status == "todo"
    if not stamped:
        conn.execute("DELETE FROM review_assignments")
    ok, why = kb.request_sendback(conn, tid, payload=RED)
    assert not ok and f"hermes kanban assign {tid} <worker>" in why
    assert kb.get_task(conn, tid).assignee == "human:one"
    assert kb.assign_task(conn, tid, "worker")   # what the refusal says to do
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


def test_worker_reviewer_with_no_stamp_never_gets_its_own_sendback(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    conn.execute("UPDATE tasks SET status='review', assignee='reviewer-a' WHERE id=?", (tid,))
    kb.link_tasks(conn, kb.create_task(conn, title="parent", assignee="worker"), tid)
    assert not kb.claim_review_task(conn, tid)
    assert kb.get_task(conn, tid).status == "todo"
    assert not conn.execute("SELECT 1 FROM review_assignments").fetchone()
    ok, why = kb.request_sendback(conn, tid, payload=RED)
    assert not ok and f"hermes kanban assign {tid} <worker>" in why
    assert kb.assign_task(conn, tid, "reviewer-a")   # the operator may name the same worker
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "reviewer-a"


def test_sendback_without_implementer_needs_a_worker_on_the_card(conn):
    tid = board._card(conn)
    board._raw(conn, tid, "review")
    assert kb.assign_task(conn, tid, "human:one")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    kb.link_tasks(conn, kb.create_task(conn, title="parent", assignee="worker"), tid)
    assert kb.assign_task(conn, tid, "human:two")
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "todo"
    ok, why = kb.request_sendback(conn, tid, payload=RED)
    assert not ok and f"hermes kanban assign {tid} <worker>" in why
    assert kb.assign_task(conn, tid, "builder")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "builder"


def test_operator_names_the_implementer_of_a_card_in_review(conn):
    tid = board._card(conn)
    board._raw(conn, tid, "review")
    assert kb.assign_task(conn, tid, "human:one")
    ok, why = kb.request_sendback(conn, tid, payload=RED)
    assert not ok and f"hermes kanban assign {tid} <worker> --request-changes" in why
    with pytest.raises(kb.ReviewHoldRequired):   # a human built nothing
        kb.assign_task(conn, tid, "human:two", request_changes_reason="redo", operator="apollo")
    assert kb.get_task(conn, tid).status == "review"
    assert kb.assign_task(conn, tid, "builder", request_changes_reason="redo", operator="apollo")
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", "builder")
    assert board._cycles(conn, tid) == [(None, "human:one", "changes_requested")]


def _comes_back_to_its_cycle(conn, tid):
    assert board._cycles(conn, tid) == [("worker", "human:one", "withdrawn")]
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    assert board._cycles(conn, tid) == [("worker", "human:one", None)]
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_breaker_block_classified_in_place_keeps_the_cycle(conn, tmp_path, caplog, mode):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn)
    assert kb.claim_review_task(conn, tid)
    assert kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1,
                                   release_claim=True, end_run=True)
    assert kb.block_task(conn, tid, kind="needs_input", reason="x")
    _comes_back_to_its_cycle(conn, tid)
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_stalled_review_escalation_keeps_the_cycle(conn, tmp_path, monkeypatch, caplog, mode):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn)
    assert kb.claim_review_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    now = int(kb.time.time())
    conn.executemany("INSERT INTO task_runs(task_id,status,outcome,started_at,ended_at) VALUES(?,'stalled','stalled',1,2)",
                     [(tid,), (tid,)])
    conn.execute("UPDATE task_runs SET started_at=? WHERE id=?", (now - 9000, run))
    conn.execute("UPDATE tasks SET worker_pid=999999, last_heartbeat_at=? WHERE id=?", (now, tid))
    kb._append_event(conn, tid, "heartbeat", {"progress_at": now - 9000}, run_id=run)
    monkeypatch.setattr(kb, "_worker_cpu_active", lambda pid: False)
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **k: {})
    monkeypatch.setattr(kb, "_worker_survived_termination", lambda t: False)
    monkeypatch.setattr(kb, "_dead_claim_release_voided", lambda *a: False)
    assert kb.detect_progress_stalls(conn) == [tid]
    assert kb.get_task(conn, tid).status == "blocked"
    _comes_back_to_its_cycle(conn, tid)
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("pruned", [False, True])
def test_sendback_of_a_parked_review_records_who_held_it(conn, tmp_path, mode, pruned):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn)
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kb.link_tasks(conn, parent, tid)
    assert kb.assign_task(conn, tid, "human:two")
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "todo"
    if pruned:
        conn.execute("DELETE FROM task_events WHERE task_id=?", (tid,))
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert board._cycles(conn, tid) == [("worker", "human:one", "changes_requested")]
    assert kb.get_task(conn, tid).assignee == "human:two"


def _trip(conn, tid):
    assert kb.claim_review_task(conn, tid)
    assert kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1, release_claim=True, end_run=True)


def test_retry_of_a_run_without_a_role_never_names_the_reviewer(conn, tmp_path):
    rec.switch(tmp_path / ".hermes", reviews="off")
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.claim_review_task(conn, tid)
    conn.execute("UPDATE task_runs SET role=NULL")
    conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))
    assert not kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=2,
                                       release_claim=True, end_run=True)
    assert kb._review_handoff_implementer(conn, tid) == "worker"


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_lifecycle_repair_of_a_breaker_block_keeps_the_cycle(conn, tmp_path, caplog, mode):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn)
    _trip(conn, tid)
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:   # as its command line opens the board
        assert repair(raw, apply=True)["after"] == 0
    _comes_back_to_its_cycle(conn, tid)
    assert "record_mismatch" not in caplog.text and "dropped" not in caplog.text


@pytest.mark.parametrize("by", ["block", "repair"])
def test_typing_an_old_breaker_block_keeps_its_phase(conn, tmp_path, by):
    home = tmp_path / ".hermes"
    rec.switch(home, reviews="off")
    tid = board._in_review(conn)
    _trip(conn, tid)
    rec.switch(home, reviews="on")
    if by == "block":
        assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    else:
        repair(conn, apply=True)
    assert kb._event_resume(conn, tid) == "review"


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("comment", [False, True])
def test_waking_a_scheduled_review_keeps_the_operator_s_choice(conn, tmp_path, caplog, mode, comment):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="deferred", reason="wait", until=int(kb.time.time()) + 3600)
    assert kb.assign_task(conn, tid, "builder-b")
    assert kb.unblock_task(conn, tid, **({"comment": ("apollo", "go on", None, None)} if comment else {}))
    assert kb.get_task(conn, tid).status == "review"
    kb.link_tasks(conn, kb.create_task(conn, title="parent", assignee="worker"), tid)
    assert not kb.claim_review_task(conn, tid)
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "builder-b"
    if mode != "off":
        assert board._cycles(conn, tid) == [("worker", "builder-b", "changes_requested")]
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("kind", ["deferred", "needs_input"])
@pytest.mark.parametrize("when,named,gets_it", [
    ("parked", "builder-b", "builder-b"),
    ("parked", None, "worker"),          # nobody was named: the reviewer never gets its own send-back
    ("parked", "human:two", "worker"),   # a human named there reviews, and builds nothing
    ("parked", "review-hold", "worker"),   # nor does the machine lane, which no dispatcher spawns
    ("woken", "reviewer-b", "worker"),   # named in review: another reviewer
])
def test_a_sendback_right_after_the_wake_goes_to_the_builder_named_while_parked(
        conn, tmp_path, monkeypatch, caplog, mode, kind, when, named, gets_it):
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: "review-hold")
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    until = {"until": int(kb.time.time()) + 3600} if kind == "deferred" else {}
    assert kb.block_task(conn, tid, kind=kind, reason="wait", **until)
    if named and when == "parked":
        assert kb.assign_task(conn, tid, named)
    assert kb.unblock_task(conn, tid)
    if named and when == "woken":
        assert kb.assign_task(conn, tid, named)
    assert kb.get_task(conn, tid).status == "review"
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", gets_it)
    assert json.loads(kb._latest_event(conn, tid, "sendback")["payload"])["implementer"] == gets_it
    if mode != "off":
        assert board._cycles(conn, tid) == [("worker", named or "reviewer-a", "changes_requested")]
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_builder_named_while_parked_needs_no_known_implementer(conn, tmp_path, mode):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    conn.execute("UPDATE review_cycles SET implementer=NULL")
    conn.execute("UPDATE task_events SET payload=json_remove(payload,'$.implementer') WHERE kind='review_requested'")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.assign_task(conn, tid, "builder-b")
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "review"
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "builder-b"


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("parked,woken,gets_it", [
    ("builder-b", "reviewer-b", "worker"),    # the stamp of the park is stale: the last choice was a reviewer
    ("builder-b", None, "builder-b"),         # it still holds
])
def test_a_reviewer_named_while_nothing_was_recorded_gets_no_sendback(
        conn, tmp_path, caplog, mode, parked, woken, gets_it):
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.assign_task(conn, tid, parked)
    rec.switch(tmp_path / ".hermes", reviews="off")
    assert kb.unblock_task(conn, tid) and kb.get_task(conn, tid).status == "review"
    if woken:
        assert kb.assign_task(conn, tid, woken)
    rec.switch(tmp_path / ".hermes", reviews=mode)
    caplog.clear()
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == gets_it
    assert "field=assignment" not in caplog.text


@pytest.mark.parametrize("then,gets_it", [
    (None, "builder-c"),            # named while the review waited
    ("reviewer-b", "worker"),       # and then a reviewer, in review
])
def test_a_builder_named_while_nothing_was_recorded_is_kept_when_the_hand_off_is_gone(conn, tmp_path, then, gets_it):
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.assign_task(conn, tid, "builder-b")
    conn.execute("DELETE FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))
    rec.switch(tmp_path / ".hermes", reviews="off")
    assert kb.assign_task(conn, tid, "builder-c") and kb.unblock_task(conn, tid)
    if then:
        assert kb.assign_task(conn, tid, then)
    rec.switch(tmp_path / ".hermes", reviews="on")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == gets_it


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_review_with_no_assignment_stamp_goes_back_to_its_implementer(conn, tmp_path, caplog, mode):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    conn.execute("DELETE FROM review_assignments")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"
    assert "record_mismatch" not in caplog.text


@pytest.mark.parametrize("comment", ["go on", board._coverage(verdict="reject")])
@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_an_unblock_with_a_comment_goes_on_with_the_same_cycle(conn, tmp_path, mode, comment):
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.unblock_task(conn, tid, comment=("apollo", comment, None, None))
    assert board._cycles(conn, tid) == [("worker", "reviewer-a", None)]
    assert all(cycle for cycle, in board._verdicts(conn, "cycle_id"))
    assert (("changes_requested",) in board._verdicts(conn, "verdict")) == ("reject" in comment)
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert board._cycles(conn, tid) == [("worker", "reviewer-a", "changes_requested")]


def test_a_raw_entry_after_an_outside_assignment_is_a_new_review(conn, tmp_path):
    rec.switch(tmp_path / ".hermes", reviews="off")
    tid = board._in_review(conn, reviewer="reviewer-a")
    assert kb.block_task(conn, tid, kind="needs_input", reason="wait")
    assert kb.assign_task(conn, tid, "reviewer-b")
    board._raw(conn, tid, "review")
    assert kb._review_cycle_scan(conn, tid) == ([], True)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("handed_over", [False, True])
def test_a_sendback_of_a_review_waiting_in_todo_is_no_mismatch(conn, tmp_path, caplog, mode, handed_over):
    """t_5a2157db: the events list every reviewer, the record the current one; both send the card to its builder."""
    rec.switch(tmp_path / ".hermes", reviews=mode)
    tid = board._in_review(conn, reviewer="reviewer-a")
    if handed_over:
        assert kb.assign_task(conn, tid, "reviewer-b")
    kb.link_tasks(conn, kb.create_task(conn, title="parent", assignee="worker"), tid)
    assert not kb.claim_review_task(conn, tid) and kb.get_task(conn, tid).status == "todo"
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"
    assert "record_mismatch" not in caplog.text


def test_shadow_reports_another_reviewer(conn, tmp_path, caplog):
    rec.switch(tmp_path / ".hermes", reviews="shadow")
    tid = board._in_review(conn, reviewer="reviewer-a")
    kb.link_tasks(conn, kb.create_task(conn, title="parent", assignee="worker"), tid)
    assert not kb.claim_review_task(conn, tid)
    conn.execute("UPDATE review_cycles SET reviewer='reviewer-b'")
    assert kb.request_sendback(conn, tid, payload=RED) == (True, "requeued")
    assert kb.get_task(conn, tid).assignee == "worker"
    assert f"record_mismatch name=reviews key={tid} field=is_reviewer old=True new=False" in caplog.text
