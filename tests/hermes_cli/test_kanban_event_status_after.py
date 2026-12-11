"""t_52958ca7 (Spock follow-up 2): every status-changing kanban event records ``status_after``, the status the card
ended in, written in the same transaction as the status change.

One test per event kind in :data:`kanban_event_status.STATUS_CHANGING_KINDS` (``test_every_kind_has_a_test`` keeps
that list and this file in step), plus the pre-change-row reader and the off switch. Each test drives the board's
own writer for the kind and checks the event's ``status_after`` against ``tasks.status`` read afterwards, and against
the literal status the step must end in.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_event_status as kes

PR = "https://github.com/example/repo/pull/44"
COVERED: set[str] = set()


def covers(*kinds):
    COVERED.update(kinds)
    return lambda fn: fn


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    kb.init_db()
    return SimpleNamespace(path=h)


@pytest.fixture
def conn(home):
    with kbc.connect() as c:
        yield c


def _last(conn, tid, kind):
    rows = [e for e in kb.list_events(conn, tid) if e.kind == kind]
    assert rows, f"no {kind} event on {tid}: {[e.kind for e in kb.list_events(conn, tid)]}"
    return rows[-1]


def _assert_after(conn, tid, kind, expected):
    """The newest ``kind`` event records ``expected``, and that is where the card is now."""
    ev = _last(conn, tid, kind)
    status = kb.get_task(conn, tid).status
    assert kes.status_after(ev.payload) == expected, (kind, ev.payload)
    assert status == expected, (kind, status)


def _assert_then_promoted(conn, tid, kind, expected):
    """``kind`` ended its step in ``expected`` (todo); a parentless todo card is then auto-promoted, and that
    ``promoted`` step records where the card is now."""
    assert kes.status_after(_last(conn, tid, kind).payload) == expected
    _assert_after(conn, tid, "promoted", "ready")


def _running(conn, title="t", assignee="dev"):
    tid = kb.create_task(conn, title=title, assignee=assignee)
    task = kb.claim_task(conn, tid)
    assert task is not None
    return tid, task.current_run_id


def _in_review(conn, title="t"):
    tid, run_id = _running(conn, title)
    kb.add_comment(conn, tid, author="dev", body=f"Opened {PR} for review.")
    assert kb.request_review(conn, tid, summary="PR ready", reviewer="human", expected_run_id=run_id)
    return tid


# ---------------------------------------------------------------------------------------------------------------
# create / claim / promote
# ---------------------------------------------------------------------------------------------------------------


@covers("created")
def test_created(conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    _assert_after(conn, tid, "created", "ready")
    parent = kb.create_task(conn, title="p", assignee="dev")
    child = kb.create_task(conn, title="c", assignee="dev", parents=[parent])
    _assert_after(conn, child, "created", "todo")


@covers("claimed")
def test_claimed(conn):
    tid, _ = _running(conn)
    _assert_after(conn, tid, "claimed", "running")


@covers("claim_rejected")
def test_claim_rejected(conn):
    parent = kb.create_task(conn, title="p", assignee="dev")
    tid = kb.create_task(conn, title="c", assignee="dev")
    with kb.write_txn(conn):  # a ready child whose blocking parent is open (a stale ready, as the gate sees it)
        conn.execute("INSERT INTO task_links(parent_id, child_id, kind) VALUES (?, ?, 'blocks')", (parent, tid))
    assert kb.claim_task(conn, tid) is None
    _assert_after(conn, tid, "claim_rejected", "todo")


@covers("promoted")
def test_promoted(conn):
    parent = kb.create_task(conn, title="p", assignee="dev")
    child = kb.create_task(conn, title="c", assignee="dev", parents=[parent])
    assert kb.complete_task(conn, parent, result="done")
    kb.recompute_ready(conn)
    _assert_after(conn, child, "promoted", "ready")


@covers("promoted_manual")
def test_promoted_manual(conn):
    tid = kb.create_task(conn, title="t", assignee="dev", triage=False)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (tid,))
    assert kb.promote_task(conn, tid, actor="ace", reason="go")[0]
    _assert_after(conn, tid, "promoted_manual", "ready")


@covers("assigned")
def test_assigned_records_the_human_ready_demotion(conn):
    """Assigning a ready card to a human lane sends it to ``todo`` (the human-ready trigger): the event says so."""
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.assign_task(conn, tid, "human:ace")
    _assert_after(conn, tid, "assigned", "todo")


# ---------------------------------------------------------------------------------------------------------------
# handback / review
# ---------------------------------------------------------------------------------------------------------------


@covers("completed")
def test_completed(conn):
    tid, run_id = _running(conn)
    assert kb.complete_task(conn, tid, result="done", summary="done", metadata={"readback": "ok"},
                            expected_run_id=run_id)
    _assert_after(conn, tid, "completed", "done")


@covers("review_requested")
def test_review_requested(conn):
    tid = _in_review(conn)
    _assert_after(conn, tid, "review_requested", "review")


def test_review_requested_by_reopen_to_review(conn):
    """Prism 65d30e76b311: ``reopen --to review`` writes its handoff BEFORE the UPDATE (same txn); the handoff must
    still name ``review``, not the ``done`` it was read from."""
    tid, run_id = _running(conn)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "review_requested", {"implementer": "dev", "reviewer": "human:apollo",
                                                        "pr_url": PR, "head_sha": "a" * 40})
        kb._end_run(conn, tid, outcome="completed", status="done", metadata={"pr_url": PR})
        conn.execute("UPDATE tasks SET status='done', claim_lock=NULL WHERE id=?", (tid,))
    assert kb.reopen_task(conn, tid, actor="operator", reason="candidate still open", to_status="review") == (True, None)
    _assert_after(conn, tid, "review_requested", "review")
    _assert_after(conn, tid, "reopened", "review")


@covers("changes_requested")
def test_changes_requested(conn, monkeypatch):
    """The operator send-back on a parked review (test_kanban_review_sendback's recipe)."""
    from hermes_cli import kanban_identity as _ki
    from hermes_cli.kanban_review_schema import REQUIRED_REVIEW_LENSES

    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    monkeypatch.setattr(_ki, "_runs_under_operator_gateway", lambda name: True)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    tid = _in_review(conn)
    coverage = json.dumps({
        "lenses": {name: "done" for name in REQUIRED_REVIEW_LENSES}, "findings": 1, "items": ["F1 boundary test missing"],
        "review_minutes": 5, "batch_id": "n/a: test", "head_sha": "0123456789abcdef0123456789abcdef01234567",
    })
    ok, detail = kb.request_changes(conn, tid, reason="fix the thing", claimer="apollo", coverage=coverage)
    assert ok, detail
    _assert_after(conn, tid, "changes_requested", "ready")


@covers("sendback")
def test_sendback(conn):
    tid = _in_review(conn)
    payload = {
        "v": 1, "key": "example/repo#44@" + "a" * 40 + ":ci-red:lints-fast", "repo": "example/repo", "pr": 44,
        "head": "a" * 40, "source": "ci-red", "reason": "ci-red:lints-fast", "retry": "after_change",
        "summary": "lints-fast red", "evidence": {"failing_ids": ["tests/test_x.py::test_y"]}, "round": 1,
    }
    assert kb.request_sendback(conn, tid, payload=payload) == (True, "requeued")
    _assert_after(conn, tid, "sendback", "ready")


@covers("completion_no_new_head")
def test_completion_no_new_head(conn):
    from hermes_cli import kanban_handback_new_head as nh

    tid, run_id = _running(conn)
    assert nh.bounce(conn, tid, {"seen": "a" * 40}, expected_run_id=run_id)
    _assert_after(conn, tid, nh.EVENT, "ready")


# ---------------------------------------------------------------------------------------------------------------
# block family
# ---------------------------------------------------------------------------------------------------------------


@covers("blocked")
def test_blocked(conn):
    tid, run_id = _running(conn)
    assert kb.block_task(conn, tid, reason="needs a human", kind="needs_input", expected_run_id=run_id)
    _assert_after(conn, tid, "blocked", "blocked")


@covers("unblocked")
def test_unblocked(conn):
    tid, run_id = _running(conn)
    assert kb.block_task(conn, tid, reason="needs a human", kind="needs_input", expected_run_id=run_id)
    assert kb.unblock_task(conn, tid)
    _assert_after(conn, tid, "unblocked", "ready")


@covers("scheduled")
def test_scheduled(conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.schedule_task(conn, tid, reason="next week", wake_at=2_000_000_000)
    _assert_after(conn, tid, "scheduled", "scheduled")


@covers("dependency_wait")
def test_dependency_wait(conn):
    """A parent linked to a ready card sends it back to todo."""
    parent = kb.create_task(conn, title="p", assignee="dev")
    tid = kb.create_task(conn, title="c", assignee="dev")
    assert kb.link_tasks(conn, parent, tid) is True
    _assert_after(conn, tid, "dependency_wait", "todo")


@covers("block_loop_detected", "triage_stranded_subtree")
def test_block_loop_detected_and_triage_stranded_subtree(conn):
    """The unblock-loop breaker sends the card to triage; both events of that step say so."""
    parent = kb.create_task(conn, title="loops", assignee="worker")
    kb.create_task(conn, title="child", parents=[parent], assignee="worker")
    assert kb.claim_task(conn, parent, claimer="worker") is not None
    assert kb.block_task(conn, parent, reason="needs a human", kind="needs_input")
    assert kb.unblock_task(conn, parent)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (parent,))
    assert kb.block_task(conn, parent, reason="still needs a human", kind="needs_input")
    _assert_after(conn, parent, "block_loop_detected", "triage")
    _assert_after(conn, parent, "triage_stranded_subtree", "triage")


# ---------------------------------------------------------------------------------------------------------------
# operator verbs
# ---------------------------------------------------------------------------------------------------------------


@covers("requeued")
def test_requeued(conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    ok, err = kb.requeue_task(conn, tid, actor="ace", reason="run it now")
    assert ok, err
    _assert_after(conn, tid, "requeued", "ready")


@covers("reopened", "demoted")
def test_reopened_and_demoted(conn):
    """Reopening a done parent returns it to ready (``reopened``) and sends the child it promoted to todo
    (``demoted``)."""
    parent = kb.create_task(conn, title="parent", assignee="w")
    assert kb.complete_task(conn, parent, result="done")
    child = kb.create_task(conn, title="child", assignee="w2")
    kb.link_tasks(conn, parent, child)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "ready"
    assert kb.reopen_task(conn, parent, actor="operator", reason="false completion") == (True, None)
    _assert_after(conn, parent, "reopened", "ready")
    _assert_after(conn, child, "demoted", "todo")


@covers("archived")
def test_archived(conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.archive_task(conn, tid)
    _assert_after(conn, tid, "archived", "archived")


@covers("triage_resolved")
def test_triage_resolved(conn):
    tid = kb.create_task(conn, title="t", assignee="dev", triage=True)
    ok, err = kb.triage_resolve_task(conn, tid, to="todo", reason="decided: retry is fine", actor="ace")
    assert ok, err
    _assert_then_promoted(conn, tid, "triage_resolved", "todo")


@covers("specified")
def test_specified(conn):
    tid = kb.create_task(conn, title="t", assignee="dev", triage=True)
    assert kb.specify_triage_task(conn, tid, body="now specified", author="ace")
    _assert_then_promoted(conn, tid, "specified", "todo")


@covers("decomposed")
def test_decomposed(conn):
    from hermes_cli import kanban_db_graph as kbg

    tid = kb.create_task(conn, title="t", assignee="dev", triage=True)
    children = [{"title": "research", "body": "prior art", "assignee": "researcher", "parents": []}]
    assert kbg.decompose_triage_task(conn, tid, root_assignee="orchestrator", children=children, author="d")
    _assert_after(conn, tid, "decomposed", "todo")


@covers("descendant_invalidated")
def test_descendant_invalidated(conn):
    parent = kb.create_task(conn, title="ancestor", assignee="planner")
    assert kb.complete_task(conn, parent, result="done")
    child = kb.create_task(conn, title="child", assignee="builder", parents=[parent])
    assert kb.complete_task(conn, child, result="done")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='todo', completed_at=NULL WHERE id=?", (parent,))
    kb.invalidate_descendants_for_parent_reopen(conn, parent, author="operator")
    _assert_after(conn, child, "descendant_invalidated", "todo")
    _assert_after(conn, child, "status", "todo")


@covers("status")
def test_status_from_the_dashboard(home, monkeypatch):
    """The dashboard's direct status write (plugins/kanban/dashboard) records the status it set."""
    fastapi = pytest.importorskip("fastapi")
    import importlib.util
    import sys

    from fastapi.testclient import TestClient
    from tests.plugins._kanban_board_client import naming_board

    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_t52958ca7", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = fastapi.FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")
    client = naming_board(TestClient(app))
    with kbc.connect() as c:
        tid = kb.create_task(c, title="t", assignee="dev")
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"status": "todo"})
    assert r.status_code == 200, r.text
    with kbc.connect() as c:
        _assert_after(c, tid, "status", "todo")


@covers("after_merge_prerequisite_closed")
def test_after_merge_prerequisite_closed(conn, monkeypatch):
    from hermes_cli import kanban_after_merge as am

    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    am._CACHE.clear()
    am._LAST_CHECKED.clear()
    parent = kb.create_task(conn, title="ship the fix", assignee="dev")
    kb.claim_task(conn, parent)
    run_id = kb.get_task(conn, parent).current_run_id
    conn.execute("UPDATE task_runs SET metadata = ? WHERE id = ?",
                 ('{"pr_url": "https://github.com/ANG-Ventures/hermes-agent/pull/4242"}', run_id))
    conn.execute("UPDATE tasks SET status = 'review', claim_lock = NULL WHERE id = ?", (parent,))
    conn.commit()
    child = kb.create_task(conn, title="drill", assignee="dev")
    kb.link_tasks(conn, parent, child, kind="after-merge")
    assert am.release_merged_edges(conn, query_fn=lambda repo, n: {"state": "CLOSED"}) == []
    _assert_after(conn, child, "after_merge_prerequisite_closed", "triage")


# ---------------------------------------------------------------------------------------------------------------
# claim release (dispatcher)
# ---------------------------------------------------------------------------------------------------------------


@pytest.fixture
def dead_board(conn, monkeypatch):
    """Dispatcher sweeps on a board where every recorded worker pid is dead and no launch grace applies."""
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_EXEC_FLIGHT_DIRS", str(Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
                                                     / "no-exec-flight"))
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(kb, "_page_cohort_death", lambda conn, ids, **_kw: None)
    kb._recent_worker_exits.clear()
    yield conn
    kb._recent_worker_exits.clear()


def _worker(conn, title, pid, *, max_retries=None, heartbeat_age=None, max_runtime=None):
    tid = kb.create_task(conn, title=title, assignee="worker", max_retries=max_retries,
                         max_runtime_seconds=max_runtime)
    task = kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, pid)
    if heartbeat_age is not None:
        conn.execute("UPDATE tasks SET last_heartbeat_at=? WHERE id=?", (int(time.time()) - heartbeat_age, tid))
    conn.commit()
    return task


def _exit_receipt(task, code):
    path = kb.kanban_db_path().parent / "runs" / f"{task.id}.{task.current_run_id}.exit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"exit_code": code, "failure_reason": None, "ts": time.time()}))


def _backdate(conn, tid, seconds):
    old = int(time.time()) - seconds
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at=? WHERE id=?", (old, tid))
        conn.execute("UPDATE task_runs SET started_at=? WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                     (old, tid))


@covers("crashed", "infra_unavailable", "rate_limited", "protocol_violation")
@pytest.mark.parametrize("code,kind", [
    (1, "crashed"),
    (126, "infra_unavailable"),
    (kb.KANBAN_RATE_LIMIT_EXIT_CODE, "rate_limited"),
    (0, "protocol_violation"),
])
def test_dead_worker_sweep(dead_board, code, kind):
    """detect_crashed_workers books each exit class under its own event kind; each says the card is ready."""
    task = _worker(dead_board, kind, 99999700, max_retries=99)
    _exit_receipt(task, code)
    kbd.detect_crashed_workers(dead_board)
    _assert_after(dead_board, task.id, kind, "ready")


@covers("system_interrupted")
def test_system_interrupted(dead_board):
    """The worker's own turn-lease watchdog stopped it (exit 130 after the interrupted line)."""
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

    task = _worker(dead_board, "lease", 72400, max_retries=99)
    log = kb.worker_log_path(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("the model said something\n\n[kanban-worker-exit] interrupted: "
                   "interrupted_by_system(session_turn_lease_lost)\n\n"
                   f"{KANBAN_WORKER_EXIT_TRAILER}{kbd.SYSTEM_INTERRUPT_EXIT_CODE}\n")
    kbd.detect_crashed_workers(dead_board)
    _assert_after(dead_board, task.id, "system_interrupted", "ready")


@covers("provider_rejected")
def test_provider_rejected(dead_board):
    task = _worker(dead_board, "pin", 82000, max_retries=99)
    log = kb.worker_log_path(task.id)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("[hermes-kanban-run-boundary deadbeef]\nProvider said: HTTP 404: model: claude-sonnet-4-8\n\n"
                   "session_id: x\n\n[kanban-worker-exit] rc=1\n")
    kbd._record_worker_exit(82000, 1 << 8)
    kbd.detect_crashed_workers(dead_board)
    _assert_after(dead_board, task.id, "provider_rejected", "ready")


@covers("cohort_death")
def test_cohort_death(dead_board):
    tasks = [_worker(dead_board, f"cohort {i}", 99999900 + i, heartbeat_age=5) for i in range(3)]
    assert kbd.detect_crashed_workers(dead_board) == []
    for t in tasks:
        _assert_after(dead_board, t.id, "cohort_death", "ready")


@covers("gave_up")
def test_gave_up(dead_board):
    """The breaker's last strike parks the card: ``gave_up`` says blocked."""
    task = _worker(dead_board, "fragile", 99999710, max_retries=1)
    _exit_receipt(task, 1)
    kbd.detect_crashed_workers(dead_board)
    _assert_after(dead_board, task.id, "gave_up", "blocked")


@covers("spawn_failed")
def test_spawn_failed(conn):
    task = _worker(conn, "spawn", 99999720, max_retries=99)
    kbd._record_task_failure(conn, task.id, "spawn: exec failed", outcome="spawn_failed",
                             release_claim=True, end_run=True)
    _assert_after(conn, task.id, "spawn_failed", "ready")


@covers("timed_out")
def test_timed_out(dead_board):
    task = _worker(dead_board, "runtime", 99999730, max_runtime=1, max_retries=99)
    _backdate(dead_board, task.id, 30)
    assert task.id in kbd.enforce_max_runtime(dead_board, signal_fn=lambda pid, sig: None)
    _assert_after(dead_board, task.id, "timed_out", "ready")


@covers("capped")
def test_capped(conn):
    task = _worker(conn, "capped", 99999735, max_retries=99)
    kbd._record_task_failure(conn, task.id, "Iteration budget exhausted (3/3)", outcome="capped",
                             count_failure=False, release_claim=True, end_run=True)
    _assert_after(conn, task.id, "capped", "ready")


@covers("stale")
def test_stale(dead_board):
    task = _worker(dead_board, "stale", 99999740, heartbeat_age=7200, max_retries=99)
    _backdate(dead_board, task.id, 7200)
    assert kbd.detect_stale_running(dead_board, stale_timeout_seconds=60, signal_fn=lambda pid, sig: None) == [task.id]
    _assert_after(dead_board, task.id, "stale", "ready")


@covers("reconciled")
def test_reconciled(conn):
    tid, _ = _running(conn, assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET claim_lock=NULL WHERE id=?", (tid,))
    assert tid in kbd.reconcile_orphaned_running(conn)
    _assert_after(conn, tid, "reconciled", "ready")


@covers("reclaimed")
def test_reclaimed(dead_board, monkeypatch):
    """The TTL sweep releases an expired claim whose claimer is gone (process probes stubbed: nothing survives)."""
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **k: {"terminated": True})
    monkeypatch.setattr(kb, "_worker_survived_termination", lambda t: False)
    monkeypatch.setattr(kb, "_dead_claim_release_voided", lambda *a, **k: False)
    host = kb._claimer_id().split(":", 1)[0]
    tid = kb.create_task(dead_board, title="ttl", assignee="worker")
    assert kb.claim_task(dead_board, tid, claimer=f"{host}:99999760") is not None
    dead_board.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (tid,))
    dead_board.commit()
    assert kb.release_stale_claims(dead_board) == 1
    _assert_after(dead_board, tid, "reclaimed", "ready")


@covers("stalled_reclaimed")
def test_stalled_reclaimed(conn, monkeypatch):
    """detect_progress_stalls with the process probes stubbed: the worker is idle and gone."""
    monkeypatch.setattr(kb, "_worker_cpu_active", lambda pid: False)
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **k: {"terminated": True})
    monkeypatch.setattr(kb, "_worker_survived_termination", lambda t: False)
    monkeypatch.setattr(kb, "_dead_claim_release_voided", lambda *a, **k: False)
    now = int(time.time())
    task = _worker(conn, "stalled", 99999750, max_retries=99)
    conn.execute("UPDATE task_runs SET started_at=? WHERE id=?", (now - 2000, task.current_run_id))
    conn.commit()
    assert kbd.heartbeat_worker(conn, task.id, expected_run_id=task.current_run_id, progress_at=now - 2000)
    assert kb.detect_progress_stalls(conn, stall_seconds=900, reclaim_seconds=1500) == [task.id]
    _assert_after(conn, task.id, "stalled_reclaimed", "ready")


@covers("workspace_refused", "stranded_by_mount_loss")
@pytest.mark.parametrize("kind,reason,workspace", [
    ("workspace_refused", "workspace_refused: path is not a directory", None),
    ("stranded_by_mount_loss", "stranded_by_mount_loss: /Volumes/gone is not mounted", "/Volumes/gone/t"),
])
def test_workspace_refusal_releases_the_claim(conn, kind, reason, workspace):
    tid = kb.create_task(conn, title="t", assignee="dev", workspace_kind="dir" if workspace else None,
                         workspace_path=workspace)
    run_id = kb.claim_task(conn, tid).current_run_id
    result = SimpleNamespace(workspace_refused=[], stranded_by_mount_loss=[])
    assert kb._release_claim_for_workspace_refusal(conn, tid, result, reason, expected_run_id=run_id)
    _assert_after(conn, tid, kind, "ready")


@covers("door_held", "door_fault")
def test_door_held_and_door_fault(conn, monkeypatch):
    """kanban_priority_door.defer: a held start returns the card to its retry status; a config fault records the
    same release and is then blocked (its own ``blocked`` step)."""
    from hermes_cli import kanban_priority_door as door

    held, _ = _running(conn, "held")
    door.defer(conn, kb.get_task(conn, held), RuntimeError("transport: busy"))
    _assert_after(conn, held, "door_held", "ready")

    fault, _ = _running(conn, "fault")
    door.defer(conn, kb.get_task(conn, fault), door.DoorFault("missing_token", "no pair token"))
    assert kes.status_after(_last(conn, fault, "door_fault").payload) == "ready"
    _assert_after(conn, fault, "blocked", "blocked")


@covers("placement_reroute")
def test_placement_reroute(conn, monkeypatch):
    """A first ``*_ABSENT`` miss on a pool host whose workspace is empty re-routes the card back to ready."""
    from hermes_cli import kanban_placement_failfast as pff
    from hermes_cli import kanban_worker_hosts as kwh

    monkeypatch.setattr(pff, "parse_absent", lambda m: ("BROWSER_RAIL_ABSENT", "browser-session", "ace-ai"))
    monkeypatch.setattr(kwh, "is_pool_host", lambda h: True)
    monkeypatch.setattr(kwh, "remote_workspace_has_content", lambda raw, runner=None: False)
    tid, run_id = _running(conn, "cart")
    assert pff.reroute_or_park(conn, tid, run_id, "BROWSER_RAIL_ABSENT: no browser", placed_host="ace-ai") == "rerouted"
    _assert_after(conn, tid, pff.REROUTE_EVENT, "ready")


@covers("quota_crash_repaired")
def test_quota_crash_repaired(conn):
    """The quota repair unblocks a card the breaker parked on quota crashes."""
    from hermes_cli.kanban_quota_repair import reclassify_quota_crashes

    tid = kb.create_task(conn, title="legacy quota breaker", assignee="a", max_retries=4)
    for stderr in ["HTTP 429 rate limit", "no eligible sub", "quota exceeded", "Traceback: real bug"]:
        assert kb.claim_task(conn, tid)
        with kb.write_txn(conn):
            rid = kb._end_run(conn, tid, outcome="crashed", status="crashed", error="pid not alive")
            kb._append_event(conn, tid, "crashed", {"stderr_tail": stderr}, run_id=rid)
            conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, worker_pid=NULL WHERE id=?", (tid,))
        kb._record_task_failure(conn, tid, "pid not alive", outcome="crashed")
    assert kb.get_task(conn, tid).status == "blocked"
    assert reclassify_quota_crashes(conn, dry_run=False)["unblocked"] == [tid]
    _assert_after(conn, tid, "quota_crash_repaired", "ready")


@covers("HOST_LOST")
def test_host_lost(conn, monkeypatch):
    """Outside read 670 #4: origin host unreachable three ticks -> fenced running -> retry status."""
    from hermes_cli import kanban_continuation as kc

    tid, run_id = _running(conn)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET host='ace-media' WHERE id=?", (run_id,))
        conn.execute("UPDATE tasks SET worker_pid=12345, claim_lock=? WHERE id=?", (kb._host_prefix() + "fixture", tid))
    monkeypatch.setattr(kb, "_worker_owner_window", lambda *a: None)
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: {"terminated": True})
    for now in (100, 160, 220):
        lost = kc.interrupt_lost_hosts(conn, {}, now=now)
    assert lost == [tid]
    _assert_after(conn, tid, "HOST_LOST", "ready")


@covers("imported")
def test_imported(tmp_path, monkeypatch):
    """A board import parks a worktree card in triage; its ``imported`` row says so."""
    from hermes_cli import kanban_transfer as kt

    def use(name):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
        for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT",
                    "HERMES_KANBAN_BOARD"):
            monkeypatch.delenv(var, raising=False)
        kb._INITIALIZED_PATHS.clear()

    use("source")
    kb.create_board("alpha", name="Alpha")
    with kbc.connect_closing(board="alpha") as c:
        scratch = kb.create_task(c, title="scratch", assignee="coder")
        tree = kb.create_task(c, title="tree", assignee="coder", workspace_kind="worktree",
                              workspace_path="/exporter/repo")
    archive = kt.export_board("alpha", str(tmp_path / "alpha"))["archive"]
    use("target")
    slug = kt.import_board(archive)["board"]
    with kbc.connect_closing(board=slug) as c:
        _assert_after(c, tree, "imported", "triage")
        _assert_after(c, scratch, "imported", "ready")


# ---------------------------------------------------------------------------------------------------------------
# contract
# ---------------------------------------------------------------------------------------------------------------


def test_every_kind_has_a_test():
    """Adding a kind to STATUS_CHANGING_KINDS needs a test above that drives its writer (and the reverse)."""
    assert COVERED == set(kes.STATUS_CHANGING_KINDS)


def test_pre_change_row_reads_as_none(conn):
    """A row written before this change (no ``status_after``) still reads: every existing key is untouched and
    the accessor says ``None``. Raw JSON text, an empty payload and a non-dict payload read the same way."""
    tid = kb.create_task(conn, title="t", assignee="dev")
    legacy = {"lock": "host:1", "expires": 1, "run_id": 7}
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, 7, 'claimed', ?, ?)",
                     (tid, json.dumps(legacy), int(time.time())))
    ev = _last(conn, tid, "claimed")
    assert ev.payload == legacy
    assert kes.status_after(ev.payload) is None
    assert kes.status_after(json.dumps(legacy)) is None
    assert kes.status_after(None) is None
    assert kes.status_after("not json") is None
    assert kes.status_after(["claimed"]) is None


def test_off_switch(home, conn):
    """``kanban.event_status_after: false`` writes the payload exactly as before; the kind still changes status.
    The knob is declared (default on), so ``hermes config set kanban.event_status_after false`` is recognised."""
    from hermes_cli.config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["kanban"][kes.CONFIG_KEY] is True
    (home.path / "config.yaml").write_text("kanban:\n  event_status_after: false\n")
    tid, _ = _running(conn)
    assert kb.get_task(conn, tid).status == "running"
    assert kes.STATUS_AFTER_KEY not in _last(conn, tid, "claimed").payload
    (home.path / "config.yaml").write_text("kanban:\n  event_status_after: true\n")
    tid2, _ = _running(conn, "on again")
    assert kes.status_after(_last(conn, tid2, "claimed").payload) == "running"


def test_other_kinds_are_untouched_and_the_callers_payload_is_not_mutated(conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    payload = {"note": "x"}
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "heartbeat", payload)
        kb._append_event(conn, tid, "claimed", payload)
    assert payload == {"note": "x"}
    assert _last(conn, tid, "heartbeat").payload == {"note": "x"}
    assert _last(conn, tid, "claimed").payload == {"note": "x", "status_after": "ready"}


def test_caller_status_after_is_overwritten_by_the_boards(conn):
    """Outside read 670 #1: the stamp is the board's. A payload that already names ``status_after`` gets the card's
    real status; only board code passes a landing status, and only through ``_append_event(_status_after=...)``."""
    tid = kb.create_task(conn, title="t", assignee="dev")
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "promoted", {"status_after": "review"})
    assert kes.status_after(_last(conn, tid, "promoted").payload) == "ready"
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "promoted", {"status_after": "done"}, _status_after="review")
    assert kes.status_after(_last(conn, tid, "promoted").payload) == "review"


def test_sendback_producer_status_after_does_not_win(conn):
    """Outside read 670 #1, the reader's probe: a valid CI-red sendback whose producer record carries
    ``status_after='done'`` commits the card in ``ready`` and the event must say ``ready``."""
    tid = _in_review(conn)
    payload = {
        "v": 1, "key": "example/repo#44@" + "a" * 40 + ":ci-red:lints-fast", "repo": "example/repo", "pr": 44,
        "head": "a" * 40, "source": "ci-red", "reason": "ci-red:lints-fast", "retry": "after_change",
        "summary": "lints-fast red", "evidence": {"failing_ids": ["tests/test_x.py::test_y"]}, "round": 1,
        "status_after": "done",
    }
    assert kb.request_sendback(conn, tid, payload=payload) == (True, "requeued")
    _assert_after(conn, tid, "sendback", "ready")


def test_a_failing_stamp_read_does_not_roll_back_the_claim(conn, monkeypatch):
    """Outside read 670 #2: deny the stamp's ``tasks.status`` read (SQLite authorizer, armed by the switch check right
    before it, after the real claim UPDATE). The claim still commits, with an unstamped ``claimed`` event."""
    import sqlite3

    tid = kb.create_task(conn, title="t", assignee="dev")
    armed = {"n": 0}

    def deny_once(action, arg1, arg2, _db, _trigger):
        if armed["n"] and action == sqlite3.SQLITE_READ and arg1 == "tasks" and arg2 == "status":
            armed["n"] -= 1
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_enabled = kes.enabled

    def arming_enabled():
        armed["n"] = 1
        return real_enabled()

    conn.set_authorizer(deny_once)
    monkeypatch.setattr(kes, "enabled", arming_enabled)
    try:
        task = kb.claim_task(conn, tid)
    finally:
        conn.set_authorizer(None)
    assert task is not None
    assert armed["n"] == 0  # the denial fired
    assert kb.get_task(conn, tid).status == "running"
    ev = _last(conn, tid, "claimed")
    assert kes.STATUS_AFTER_KEY not in ev.payload
    # and the unit: any exception inside stamp() returns the payload as given
    monkeypatch.setattr(kes, "enabled", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    given = {"note": "x"}
    assert kes.stamp(conn, tid, "claimed", given) is given


def test_caller_status_after_with_a_failing_read_leaves_no_stamp(conn, monkeypatch):
    """Outside read 670 round 2: switch on, a caller's ``status_after`` in the payload, the status read fails. The
    reader's probe: a CI-red sendback carrying ``status_after='done'`` with the read denied committed ``ready`` and
    recorded ``done``. The row must carry the board's stamp or none, never the caller's."""
    import sqlite3

    tid = _in_review(conn)
    armed = {"n": 0}

    def deny_once(action, arg1, arg2, _db, _trigger):
        if armed["n"] and action == sqlite3.SQLITE_READ and arg1 == "tasks" and arg2 == "status":
            armed["n"] -= 1
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_enabled = kes.enabled

    def arming_enabled():
        armed["n"] = 1
        return real_enabled()

    payload = {
        "v": 1, "key": "example/repo#44@" + "a" * 40 + ":ci-red:lints-fast", "repo": "example/repo", "pr": 44,
        "head": "a" * 40, "source": "ci-red", "reason": "ci-red:lints-fast", "retry": "after_change",
        "summary": "lints-fast red", "evidence": {"failing_ids": ["tests/test_x.py::test_y"]}, "round": 1,
        "status_after": "done",
    }
    conn.set_authorizer(deny_once)
    monkeypatch.setattr(kes, "enabled", arming_enabled)
    try:
        assert kb.request_sendback(conn, tid, payload=payload) == (True, "requeued")
    finally:
        conn.set_authorizer(None)
    assert armed["n"] == 0  # the denial fired
    assert kb.get_task(conn, tid).status == "ready"
    assert kes.STATUS_AFTER_KEY not in _last(conn, tid, "sendback").payload
    # the unit, both failure exits: a gone card row and a raising read drop the caller's key
    monkeypatch.setattr(kes, "enabled", real_enabled)
    assert kes.stamp(conn, "t_gone", "claimed", {"note": "x", "status_after": "done"}) == {"note": "x"}

    class Boom:
        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("boom")

    assert kes.stamp(Boom(), tid, "claimed", {"note": "x", "status_after": "done"}) == {"note": "x"}


def test_workspace_refusal_note_still_dedupes(conn, monkeypatch):
    """The dispatcher's per-tick refusal note compares the stored payload with a fresh one: ``status_after`` on the
    stored row must not defeat that dedupe (one row per episode, not one per tick)."""
    from hermes_cli.kanban_workspace_policy import WorkspaceUnavailable

    def refuse(task, **_kw):
        raise WorkspaceUnavailable("workspace_refused: /nonexistent/t52 is not a directory")

    monkeypatch.setattr(kb, "_validate_workspace_admission", refuse)
    tid = kb.create_task(conn, title="t", assignee="dev")
    for _ in range(3):
        result = SimpleNamespace(workspace_refused=[], stranded_by_mount_loss=[])
        assert kb._workspace_admission_refused(conn, tid, result, board=None, dry_run=False) is True
    rows = [e for e in kb.list_events(conn, tid) if e.kind == "workspace_refused"]
    assert len(rows) == 1
    assert kes.status_after(rows[0].payload) == "ready"
