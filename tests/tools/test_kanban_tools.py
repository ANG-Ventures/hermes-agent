"""Tests for the Kanban tool surface (tools/kanban_tools.py).

Verifies:
  - Tools are gated on HERMES_KANBAN_TASK: a normal chat session sees
    zero kanban tools in its schema; a worker session sees the kanban set.
  - Each handler's happy path.
  - Error paths (missing required args, bad metadata type, etc).
"""
from __future__ import annotations

import datetime
import json

import pytest

from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.fixture(autouse=True)
def _reset_session_id_contextvar():
    """Reset the HERMES_SESSION_ID contextvar around every test.

    These tests drive kanban session-id stamping via ``monkeypatch.setenv`` /
    ``delenv`` on ``os.environ`` and expect that to be authoritative. Since
    ``_current_session_id`` reads the contextvar first (gateway concurrency
    safety), a contextvar left bound by an earlier test in another file (e.g.
    ``set_current_session_id`` in the compression suite) would shadow the
    os.environ value these tests set. Reset it to UNSET so os.environ wins.
    """
    from gateway.session_context import _SESSION_ID, _UNSET
    _SESSION_ID.set(_UNSET)
    yield
    _SESSION_ID.set(_UNSET)


# ---------------------------------------------------------------------------
# Gating
# ---------------------------------------------------------------------------

def test_kanban_tools_hidden_without_env_var(monkeypatch, tmp_path):
    """Normal `hermes chat` sessions (no HERMES_KANBAN_TASK) must have
    zero kanban_* tools in their schema."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    from tools.registry import invalidate_check_fn_cache, registry
    from tools.toolsets import resolve_toolset

    invalidate_check_fn_cache()
    schema = registry.get_definitions(set(resolve_toolset("hermes-cli")), quiet=True)
    names = {s["function"].get("name") for s in schema if "function" in s}
    kanban = {n for n in names if n and n.startswith("kanban_")}
    assert kanban == set(), (
        f"kanban tools leaked into normal chat schema: {kanban}"
    )


# ---------------------------------------------------------------------------
# Handler happy paths
# ---------------------------------------------------------------------------

@pytest.fixture
def worker_env(monkeypatch, tmp_path, kanban_worker):
    """Simulate being a worker: HERMES_HOME isolated, HERMES_KANBAN_TASK set
    after we've created the task."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="worker-test", assignee="test-worker")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    # A real dispatcher always pins the worker's run id; simulate that so the
    # run-lifecycle tools can prove ownership (see test_unbound_worker_cannot_mutate_card).
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return tid


def test_show_defaults_to_env_task_id(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_show({})
    d = json.loads(out)
    assert "task" in d
    assert d["task"]["id"] == worker_env
    assert d["task"]["status"] == "running"
    assert "worker_context" in d
    assert "runs" in d


def test_show_bare_call_outside_worker_returns_orientation_not_error(monkeypatch, worker_env):
    """#91431: chat profiles with the kanban toolset call kanban_show bare to orient
    themselves; with no dispatcher task in scope there is nothing to show, so the
    answer must be a pointer to kanban_list — not an error naming an env var no
    chat caller can set."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_show({}))
    assert "error" not in out, out
    assert out.get("current_task") is None
    assert "kanban_list" in out["hint"]


def test_comment_bare_call_outside_worker_names_kanban_list(monkeypatch, worker_env):
    """#91431 sibling: a comment cannot post without a target task, so a bare call
    stays an error — but the error must point at kanban_list instead of the env."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_comment({"body": "hello"}))
    assert out.get("error"), out
    assert "kanban_list" in out["error"]
    assert "set HERMES_KANBAN_TASK" not in out["error"]


def test_worker_tool_bare_call_outside_worker_error_is_actionable(monkeypatch, worker_env):
    """#91431 sibling: the mutation/lifecycle tools still require a target, but the
    rejection a non-worker receives must name what it can do (kanban_list), not the
    env var it cannot set."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from tools import kanban_tools as kt
    for handler, name in ((kt._handle_heartbeat, "kanban_heartbeat"),
                           (kt._handle_attachments, "kanban_attachments")):
        out = json.loads(handler({}))
        assert out.get("error"), (name, out)
        assert "kanban_list" in out["error"], (name, out)
        assert "set HERMES_KANBAN_TASK" not in out["error"], (name, out)


def test_kanban_task_id_descriptions_state_the_non_worker_case():
    """#91431 contract: any task_id description that promises a default must also say
    the default only exists for dispatcher-spawned workers — an unqualified invite to
    omit the argument is what made chat profiles call bare. (Fork: the descriptions are
    brand-neutral, t_79ef440f, so the promise is matched on its words, not the env var.)"""
    from tools import kanban_tools_schemas as kts

    seen = []
    for attr, schema in vars(kts).items():
        if not (attr.startswith("KANBAN_") and attr.endswith("_SCHEMA")):
            continue
        desc = (schema["parameters"]["properties"].get("task_id") or {}).get("description") or ""
        if "If omitted, defaults to" not in desc:
            continue
        assert "worker" in desc, (
            schema["name"], "env default promised without the non-worker case (#91431)")
        assert "no default" in desc or "orientation" in desc, (
            schema["name"], "must state what a non-worker bare call does (#91431)")
        seen.append(schema["name"])
    assert "kanban_show" in seen


def test_list_filters_tasks(monkeypatch, worker_env):
    """kanban_list gives orchestrators filtered board discovery."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        a = kb.create_task(conn, title="alpha", assignee="factory", priority=5)
        b = kb.create_task(conn, title="beta", assignee="reviewer")
        c = kb.create_task(conn, title="gamma", assignee="factory", tenant="other")
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_list({"board": "default", "assignee": "factory", "status": "ready", "limit": 10})
    d = json.loads(out)
    ids = [t["id"] for t in d["tasks"]]
    assert ids == [a, c]
    assert d["count"] == 2
    assert d["tasks"][0]["title"] == "alpha"
    assert d["tasks"][0]["parent_count"] == 0
    assert b not in ids

    tenant_out = kt._handle_list({"board": "default", 
        "assignee": "factory",
        "status": "ready",
        "tenant": "other",
    })
    tenant_ids = [t["id"] for t in json.loads(tenant_out)["tasks"]]
    assert tenant_ids == [c]


def test_complete_happy_path(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_complete({
        "summary": "got the thing done",
        "metadata": {"files": 2},
    })
    d = json.loads(out)
    assert d["ok"] is True
    assert d["task_id"] == worker_env
    # Verify via kernel
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        run = kb.latest_run(conn, worker_env)
        assert run.outcome == "completed"
        assert run.summary == "got the thing done"
        assert run.metadata == {"files": 2}
    finally:
        conn.close()


def test_complete_draft_ok_must_be_a_nonempty_string(worker_env):
    """draft_ok is an audited reason (t_f38605be): blank / non-string is refused."""
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    bad_type = json.loads(kt._handle_complete({"summary": "s", "draft_ok": True}))
    assert "draft_ok must be a string" in bad_type["error"]
    blank = json.loads(kt._handle_complete({"summary": "s", "draft_ok": "  "}))
    assert "empty draft_ok" in blank["error"]
    conn = kb.connect()
    try:
        assert kb.get_task(conn, worker_env).status == "running"
        kinds = [e.kind for e in kb.list_events(conn, worker_env)]
        assert "completion_blocked_empty_draft_override" in kinds
    finally:
        conn.close()
    assert "draft_ok" in kt.KANBAN_COMPLETE_SCHEMA["parameters"]["properties"]


def test_complete_retry_with_empty_created_cards_succeeds(worker_env):
    """After a phantom rejection, retrying kanban_complete with
    created_cards=[] (the documented escape hatch) must complete the
    task. Regression for #22923."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    # Hit the gate first.
    rejected = json.loads(kt._handle_complete({
        "summary": "oops",
        "created_cards": ["t_phantomdeadbeef"],
    }))
    assert rejected.get("error")

    # Retry with the escape hatch.
    ok = json.loads(kt._handle_complete({
        "summary": "retry without claims",
        "created_cards": [],
        # The fixture pins HERMES_KANBAN_RUN_ID, so this is a dispatcher-owned
        # completion and the #1621 receipt gate applies.
        "metadata": {"tests_run": 1},
    }))
    assert ok.get("ok") is True

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, worker_env).status == "done"
    finally:
        conn.close()


def test_complete_reports_registered_attachments(worker_env):
    """#117360: artifact staging is atomic with the completion write, so the
    worker's pre-completion `kanban_attachments` readback is always empty and
    workers narrated "registered at completion: none" even when the rows landed.
    The completion result must report the card's durable attachment set, in the
    same shape the readback tool returns."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_workspace as kbw
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        task = kb.get_task(conn, worker_env)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, worker_env, ws)
    artifact = ws / "corpus.json"
    artifact.write_bytes(b"{}")

    out = kt._handle_complete({
        "summary": "done",
        "artifacts": [str(artifact)],
    })
    d = json.loads(out)
    assert d["ok"] is True, d
    assert [(a["filename"], a["size"], a["uploaded_by"]) for a in d["attachments"]] == [
        ("corpus.json", 2, "kanban_complete")]

    readback = json.loads(kt._handle_attachments({"task_id": worker_env}))
    assert readback["attachments"] == d["attachments"]


def test_request_review_rejects_unknown_reviewer_without_mutation(monkeypatch, worker_env, tmp_path):
    """#106163: a non-profile ``reviewer`` (e.g. the literal "reviewer") must be
    refused with an error the model sees, leaving the task running under the
    implementer — never parked in ``review`` on an assignee nobody can spawn."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    (tmp_path / ".hermes" / "profiles" / "verifier").mkdir(parents=True)
    (tmp_path / ".hermes" / "profiles" / "verifier" / "config.yaml").write_text("{}\n", encoding="utf-8")  # identity marker
    with kbc.connect() as conn:
        before = kb.get_task(conn, worker_env)
        before_events = kb.list_events(conn, worker_env)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(before.current_run_id))

    out = json.loads(kt._handle_request_review({"summary": "Ready for review.", "reviewer": "reviewer"}))

    assert "'reviewer'" in out["error"] and "verifier" in out["error"]
    with kbc.connect() as conn:
        after = kb.get_task(conn, worker_env)
        assert (after.status, after.assignee, after.current_run_id) == ("running", "test-worker", before.current_run_id)
        assert kb.list_events(conn, worker_env) == before_events


def test_request_review_accepts_installed_profile(monkeypatch, worker_env, tmp_path):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    (tmp_path / ".hermes" / "profiles" / "verifier").mkdir(parents=True)
    (tmp_path / ".hermes" / "profiles" / "verifier" / "config.yaml").write_text("{}\n", encoding="utf-8")  # identity marker
    with kbc.connect() as conn:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.get_task(conn, worker_env).current_run_id))

    out = json.loads(kt._handle_request_review({"summary": "Ready for review.", "reviewer": "verifier"}))

    assert out["ok"] is True
    with kbc.connect() as conn:
        task = kb.get_task(conn, worker_env)
        assert (task.status, task.assignee) == ("review", "verifier")


@pytest.mark.parametrize("reviewer", ["human", "human:apollo"])
def test_request_review_accepts_the_human_lane_the_schema_offers(monkeypatch, worker_env, reviewer):
    """t_557cc7e2: the schema names 'human' / 'human:<name>'; the handler refused both."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.get_task(conn, worker_env).current_run_id))

    out = json.loads(kt._handle_request_review({"summary": "Ready for review.", "reviewer": reviewer}))

    assert out.get("ok") is True, out
    with kbc.connect() as conn:
        task = kb.get_task(conn, worker_env)
        assert (task.status, task.assignee) == ("review", reviewer)


def test_unbound_worker_cannot_mutate_card(monkeypatch, worker_env):
    """A dispatcher-spawned worker that cannot resolve its run id must be refused
    on every run-lifecycle mutation. ``expected_run_id=None`` would silently skip
    the run-ownership CAS in kanban_db, so an unbound stale worker could complete
    a card a live successor owns (regression for #116239)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    # Worker is scoped to the task (HERMES_KANBAN_TASK set by the fixture) but
    # has NO run id — the unbound state the dispatcher never produces.
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)

    for handler, args in [
        (kt._handle_complete, {"summary": "stale worker says done"}),
        (kt._handle_block, {"reason": "stale worker blocks"}),
        (kt._handle_schedule, {"reason": "stale worker parks"}),
        (kt._handle_request_review, {"summary": "stale worker hands off"}),
        (kt._handle_request_changes, {"reason": "stale worker requests changes"}),
    ]:
        out = json.loads(handler(args))
        assert "refused" in out.get("error", ""), f"{handler.__name__} did not refuse: {out}"

    # Nothing moved: the card is still running under its original run.
    with kbc.connect() as conn:
        task = kb.get_task(conn, worker_env)
        assert task.status == "running"
        assert task.current_run_id is not None

    # A bound worker (run id present) still completes normally — the guard only
    # fires on the unbound state, never on the legitimate dispatcher path.
    with kbc.connect() as conn:
        run_id = kb.get_task(conn, worker_env).current_run_id
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"summary": "bound worker done",
                                           "metadata": {"tests_run": 1}}))  # #1621 receipt
    assert out.get("ok") is True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_env).status == "done"


def test_malformed_run_id_refused_but_nonlifecycle_allowed(monkeypatch, worker_env):
    """A malformed (non-integer) HERMES_KANBAN_RUN_ID is treated as unbound and
    refuses run-lifecycle mutations, while non-lifecycle tools (heartbeat /
    attach) that do not terminate a run stay available to the worker."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "not-an-int")

    # Run-lifecycle mutations are refused on a malformed run id.
    out = json.loads(kt._handle_complete({"summary": "stale worker says done"}))
    assert "refused" in out.get("error", "")
    out = json.loads(kt._handle_schedule({"reason": "stale worker parks"}))
    assert "refused" in out.get("error", "")

    # Non-lifecycle tools are NOT gated: heartbeat still extends the claim.
    out = json.loads(kt._handle_heartbeat({}))
    assert out.get("ok") is True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_env).status == "running"


def test_complete_goal_mode_rejected_by_judge(monkeypatch, tmp_path, kanban_worker):
    """Goal-mode tasks must pass the auxiliary judge before completion.
    Regression for #38367: workers bypassing the judge via early kanban_complete."""
    from pathlib import Path as _Path
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    # Set up isolated HERMES_HOME
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        goal_task_id = kb.create_task(
            conn, title="goal-mode-test", assignee="test-worker",
            body="Must achieve X with verified evidence.", goal_mode=True
        )
        kb.claim_task(conn, goal_task_id)
        run_id = kb._current_run_id(conn, goal_task_id)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", goal_task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))

    # Mock the judge to reject the completion. The gate only runs when a
    # judge is reachable, so force the availability probe True as well.
    judged: list = []

    def mock_judge_goal(goal, last_response, **kwargs):
        judged.append(last_response)
        # Match the real judge_goal contract:
        # (verdict, reason, parse_failed, wait_directive, transport_failed)
        return "continue", "missing verification evidence", False, None, False

    monkeypatch.setattr("tools.kanban_tools.judge_goal", mock_judge_goal)
    monkeypatch.setattr("tools.kanban_tools._goal_judge_available", lambda: True)

    # Attempt to complete should be rejected
    out = kt._handle_complete({"summary": "I did some stuff but not X"})
    # FleetReview #124: the judge must be shown the handoff it is judging.
    assert len(judged) == 1 and "I did some stuff but not X" in judged[0]
    d = json.loads(out)
    assert "error" in d
    assert "Goal completion rejected by judge" in d["error"]
    assert "missing verification evidence" in d["error"]
    assert f"parents=[{goal_task_id}]" in d["error"]

    # Verify the task is NOT completed in the DB
    conn2 = kbc.connect()
    try:
        task = kb.get_task(conn2, goal_task_id)
        assert task.status == "running"  # Should still be running, not done
    finally:
        conn2.close()


def test_goal_complete_first_call_uses_deliverables_not_completion_receipt(monkeypatch, tmp_path, kanban_worker):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: True)
    monkeypatch.setattr(kt, "_goal_judge_available", lambda: True)

    def judge(**kwargs):
        assert kwargs["completion_handoff"] is True
        assert "kanban_complete" not in kwargs["last_response"]
        return ("done", "deliverable verified", False, None, False)

    monkeypatch.setattr(kt, "judge_goal", judge)
    result = json.loads(kt._handle_complete({"summary": "CANARY_PHASE1_NEW and CANARY_PHASE2_NEW; both exit 0",
                                             "metadata": {"tests_run": 2}}))
    assert result.get("ok") is True, result
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "done"


def test_goal_complete_judge_500_blocks_worker_transient(monkeypatch, tmp_path, kanban_worker):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: True)
    monkeypatch.setattr(kt, "_goal_judge_available", lambda: True)
    calls = []

    def failing_judge(**kwargs):
        calls.append(kwargs)
        return ("continue", "judge error: InternalServerError", False, None, True)

    monkeypatch.setattr(kt, "judge_goal", failing_judge)
    out = json.loads(kt._handle_complete({"summary": "Verified output"}))
    assert len(calls) == 2
    assert "InternalServerError" in out["error"]
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.block_kind == "transient"


def test_goal_complete_operator_judge_500_fails_open_with_event(monkeypatch, tmp_path):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.setattr(kt, "_goal_judge_available", lambda: True)
    monkeypatch.setattr(kt, "judge_goal", lambda **kw: ("continue", "judge error: InternalServerError", False, None, True))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "Verified output"}))
    assert out["ok"] is True
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "done"
        events = conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ?", (tid,)).fetchall()
        assert any(e["kind"] == "judge_error" and "InternalServerError" in e["payload"] for e in events)


def test_block_happy_path(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_block({"reason": "Need: x. Why: y. How to reply: z.", "kind": "needs_input"})
    d = json.loads(out)
    assert d["ok"] is True
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        assert kb.get_task(conn, worker_env).status == "blocked"
    finally:
        conn.close()


def test_schedule_parks_current_worker_with_reason(worker_env):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools
    from tools.registry import registry

    reason = "SCHEDULED_UNTIL=2026-09-13T00:00:00Z waiting for reconnect"
    entry = registry.get_entry("kanban_schedule")
    assert entry is not None and entry.toolset == "kanban"
    out = json.loads(entry.handler({"reason": reason}))

    assert out == {
        "ok": True, "task_id": worker_env, "run_id": out["run_id"],
        "status": "scheduled", "reason": reason,
    }
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_env).status == "scheduled"
        run = kb.latest_run(conn, worker_env)
        assert (run.outcome, run.summary) == ("scheduled", reason)
        # Fork: a park needs a wake (t_6915068e), so the marker becomes the timed wake.
        until = kb.parse_wake_at("2026-09-13T00:00:00Z")
        assert kb.get_task(conn, worker_env).next_eligible_at == until
        assert any(
            event.kind == "scheduled" and event.payload["reason"] == reason
            and event.payload["until"] == until
            for event in kb.list_events(conn, worker_env)
        )


def test_schedule_until_persists_deadline(worker_env):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    stamp = "2000-01-01T00:00:00Z"
    out = json.loads(kt._handle_schedule({"reason": "vendor", "until": stamp}))

    assert out["ok"] is True
    with kbc.connect() as conn:
        task = kb.get_task(conn, worker_env)
        expected = int(datetime.datetime.fromisoformat(stamp).timestamp())
        assert (task.status, task.scheduled_until) == ("scheduled", expected)
        # The persisted deadline is live: the dispatcher tick's one waker ends the park (R3-6).
        assert kb.wake_due_scheduled(conn) == [worker_env]
        task = kb.get_task(conn, worker_env)
        assert (task.status, task.scheduled_until) == ("ready", None)


def test_schedule_rejects_unparseable_until(worker_env):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    out = json.loads(kt._handle_schedule({"until": "next tuesday"}))

    assert "unparseable until" in out["error"]
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_env).status == "running"


def test_schedule_rejects_invalid_reason_and_unowned_contexts(monkeypatch, worker_env):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        other = kb.create_task(conn, title="sibling", assignee="peer")

    invalid = json.loads(kt._handle_schedule({"reason": {"until": "tomorrow"}}))
    foreign = json.loads(kt._handle_schedule({"task_id": other, "reason": "wait"}))
    monkeypatch.setattr(
        kt, "_delegation_ctx",
        lambda predicate, default: predicate == "is_delegated_child_process_context",
    )
    delegated = json.loads(kt._handle_schedule({"task_id": worker_env, "reason": "wait"}))

    assert "reason must be a string" in invalid["error"]
    assert "refusing to mutate" in foreign["error"]
    assert "delegate_task child agents are not Kanban run owners" in delegated["error"]
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_env).status == "running"
        assert kb.get_task(conn, other).status == "ready"


def _make_goal_mode_worker_env(monkeypatch, tmp_path):
    """Set up an isolated HERMES_HOME with one claimed goal_mode task,
    matching the pattern used by the kanban_complete judge gate tests."""
    from pathlib import Path as _Path
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        goal_task_id = kb.create_task(
            conn, title="goal-mode-block-test", assignee="test-worker",
            body="Must achieve X.", goal_mode=True,
        )
        kb.claim_task(conn, goal_task_id)
        run_id = kb._current_run_id(conn, goal_task_id)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", goal_task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return goal_task_id


def test_block_goal_mode_rejects_missing_kind(monkeypatch, tmp_path, kanban_worker):
    """A goal_mode worker calling kanban_block with no kind must not be able
    to use it as an unguarded escape from the goal loop (Issue #38696,
    sibling of the kanban_complete judge gate / Issue #38367)."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    out = kt._handle_block({"reason": "giving up"})
    d = json.loads(out)
    assert "error" in d
    assert "goal_mode" in d["error"]

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, tid).status == "running"
    finally:
        conn.close()


def test_block_goal_mode_rejects_disallowed_kind(monkeypatch, tmp_path, kanban_worker):
    """`capability` / `transient` are valid kinds in general but must not
    let a goal_mode worker exit the loop without going through the judge."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    for kind in ("capability", "transient"):
        out = kt._handle_block({"reason": "blocked", "kind": kind})
        d = json.loads(out)
        assert "error" in d, f"kind={kind} should be rejected for goal_mode"

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, tid).status == "running"
    finally:
        conn.close()


def test_schedule_goal_mode_refused(monkeypatch, tmp_path, kanban_worker):
    """``scheduled`` ends the goal loop like ``blocked``, so a goal_mode worker
    must not use kanban_schedule to exit without the completion judge."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    tid = _make_goal_mode_worker_env(monkeypatch, tmp_path)
    d = json.loads(kt._handle_schedule({"reason": "waiting for CI"}))
    assert "goal_mode" in d.get("error", "")

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, tid).status == "running"
    finally:
        conn.close()


def test_schedule_exposed_to_codex_runtime_workers():
    """Codex app-server workers only reach Hermes tools named in EXPOSED_TOOLS."""
    from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS

    assert "kanban_schedule" in EXPOSED_TOOLS


def test_block_dependency_without_open_parent_is_refused(worker_env):
    """kind=dependency with no incomplete parent is refused with both options
    and the card stays running (t_1e0609f4: no silent needs_input re-kind)."""
    from tools import kanban_tools as kt

    d = json.loads(kt._handle_block({"reason": "upstream input is missing", "kind": "dependency"}))
    assert "error" in d
    assert "--kind deferred --until" in d["error"] and "--kind needs_input" in d["error"]
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        assert kb.get_task(conn, worker_env).status == "running"
    finally:
        conn.close()


def test_block_deferred_parks_scheduled_with_wake(worker_env):
    from tools import kanban_tools as kt

    d = json.loads(kt._handle_block({"reason": "24h wall clock", "kind": "deferred", "until": "+6h"}))
    assert (d["ok"], d["status"], d["block_kind"]) == (True, "scheduled", "deferred")
    assert d["note"].startswith("⏸ deferred until ")
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        task = kb.get_task(conn, worker_env)
        assert task.next_eligible_at == d["until"]
    finally:
        conn.close()


def test_heartbeat_extends_claim_expires(worker_env):
    """The kanban_heartbeat tool MUST extend claim_expires, not just
    update last_heartbeat_at — otherwise long-running workers loop the
    heartbeat tool diligently and still get reclaimed by
    release_stale_claims at DEFAULT_CLAIM_TTL_SECONDS.

    Regression test for the bug where _handle_heartbeat called
    heartbeat_worker but never heartbeat_claim, so claim_expires sat
    static while last_heartbeat_at advanced.
    """
    import time as _time
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    # Rewind claim_expires into the past so any forward movement is
    # unambiguous (avoids time.sleep flakiness).
    conn = kbc.connect()
    try:
        conn.execute(
            "UPDATE tasks SET claim_expires = ? WHERE id = ?",
            (1, worker_env),
        )
        conn.commit()
        before = conn.execute(
            "SELECT claim_expires FROM tasks WHERE id = ?", (worker_env,)
        ).fetchone()["claim_expires"]
    finally:
        conn.close()
    assert before == 1

    out = kt._handle_heartbeat({"note": "still alive"})
    assert json.loads(out).get("ok") is True

    conn = kbc.connect()
    try:
        after = conn.execute(
            "SELECT claim_expires FROM tasks WHERE id = ?", (worker_env,)
        ).fetchone()["claim_expires"]
    finally:
        conn.close()

    now = int(_time.time())
    # claim_expires should be roughly now + DEFAULT_CLAIM_TTL_SECONDS.
    # We assert a generous floor (now + half the default TTL) to keep the
    # test stable against future TTL changes.
    assert after > before, (
        f"claim_expires did not advance ({before} -> {after}); workers "
        f"would be reclaimed at TTL despite heartbeating"
    )
    assert after >= now + (kb.DEFAULT_CLAIM_TTL_SECONDS // 2), (
        f"claim_expires={after} is suspiciously close to now={now}; "
        f"expected at least now + {kb.DEFAULT_CLAIM_TTL_SECONDS // 2}"
    )


def _expire_claim(conn, tid):
    conn.execute("UPDATE task_runs SET claim_expires = 1 WHERE task_id = ? AND ended_at IS NULL", (tid,))
    conn.commit()


def test_worker_the_dispatcher_never_recorded_keeps_its_claim_or_never_starts(monkeypatch, worker_env):
    """``worker_env`` is a claim whose dispatcher died between spawning the worker and recording its
    pid. The worker registers itself, so the expired claim is extended, not handed to a second worker;
    a worker that starts only after its run was reclaimed is told not to work the card."""
    import os as _os
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    # This test process stands in for the worker, so it predates its own claim.
    # The fork judges a live pid by the claim's causal window as well as the
    # spawn fingerprint (t_0ae83825); use the designed seam for synthetic pids.
    monkeypatch.setattr(kb, "_pid_started_in_claim", lambda *_args: True)

    assert kt.register_current_worker_from_env() is True
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, worker_env).worker_pid == _os.getpid()
        _expire_claim(conn, worker_env)
        assert kb.release_stale_claims(conn) == 0
        assert kb.get_task(conn, worker_env).status == "running"

        late = kb.create_task(conn, title="late orphan", assignee="test-worker")
        kb.claim_task(conn, late)
        stale_run = kb._current_run_id(conn, late)
        _expire_claim(conn, late)
        # Fork contract (#921 / t_09180e10): a pid-less claim is released only
        # once its claimer is provably dead AND the launch bound has passed; a
        # live claimer (this process, ``kb._claimer_id()``) may still be
        # spawning. Model the dead dispatcher the docstring describes.
        import subprocess as _sp, sys as _sys, time as _time
        dead = _sp.Popen([_sys.executable, "-c", "pass"], stdin=_sp.DEVNULL)
        dead.wait(timeout=10)
        old = int(_time.time()) - kb.DEAD_CLAIMER_LAUNCH_BOUND_SECONDS - 3600
        host = kb._claimer_id().split(":", 1)[0]
        conn.execute("UPDATE tasks SET claim_lock = ?, started_at = ? WHERE id = ?",
                     (f"{host}:{dead.pid}", old, late))
        conn.execute("UPDATE task_runs SET claim_lock = ?, started_at = ? WHERE id = ?",
                     (f"{host}:{dead.pid}", old, stale_run))
        conn.commit()
        assert kb.release_stale_claims(conn) == 1
        kb.claim_task(conn, late)
    monkeypatch.setenv("HERMES_KANBAN_TASK", late)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(stale_run))
    assert kt.register_current_worker_from_env() is False
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, late).worker_pid is None


def test_reclaim_loses_to_a_worker_registering_mid_sweep(monkeypatch, worker_env):
    """The worker registers between the stale-claim SELECT and its UPDATE: the claim stays its own."""
    import os as _os
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    real_terminate = kb._terminate_reclaimed_worker

    def _register_then_terminate(*args, **kwargs):
        assert kt.register_current_worker_from_env() is True
        return real_terminate(*args, **kwargs)

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", _register_then_terminate)
    with kbc.connect_closing() as conn:
        _expire_claim(conn, worker_env)
        assert kb.release_stale_claims(conn) == 0
        task = kb.get_task(conn, worker_env)
    assert (task.status, task.worker_pid) == ("running", _os.getpid())


def test_comment_rejects_caller_supplied_author(worker_env):
    """Reject an undeclared author override before a worker can forge a comment."""
    from tools import kanban_tools as kt
    out = kt._handle_comment({
        "task_id": worker_env, "body": "hi", "author": "hermes-system",
    })
    assert "author" in json.loads(out)["error"]
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        assert kb.list_comments(conn, worker_env) == []
        out = kt._handle_comment({"task_id": worker_env, "body": "hi"})
        assert json.loads(out)["ok"]
        assert kb.list_comments(conn, worker_env)[0].author == "test-worker"
    finally:
        conn.close()


def test_create_happy_path(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "child task",
        "assignee": "peer",
        "parents": [worker_env],
    })
    d = json.loads(out)
    assert d["ok"] is True
    assert d["task_id"]
    # Fan-out brake (2026-09-22): a card created BY a dispatched worker parks
    # in kanban.worker_created_status (default "triage") rather than following
    # normal parent gating — a human promotes it. The pre-brake expectation
    # here was "todo" (parent isn't done yet); that path is now only reachable
    # for a non-worker creator. r16 K (2026-09-29): the parent here is the
    # worker's own RUNNING card -- an already-ruled parent -- so the child
    # mints in todo on the normal gating path instead of a triage park.
    assert d["status"] == "todo"
    assert d["gated"] is True and d["gated_by"] == worker_env
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        child = kb.get_task(conn, d["task_id"])
        assert child.title == "child task"
        assert child.assignee == "peer"
    finally:
        conn.close()


def _pin_kanban_cfg(monkeypatch, kanban_cfg):
    from hermes_cli import kanban_worker_policy as kwp
    monkeypatch.setattr(kwp, "_load_config", lambda: {"kanban": kanban_cfg})


def test_create_worker_default_assignee_remapped_to_knob(worker_env, monkeypatch):
    """A worker's literal assignee='default' goes to kanban.default_assignee (t_4424c05d)."""
    _pin_kanban_cfg(monkeypatch, {"default_assignee": "daedalus"})
    from tools import kanban_tools as kt
    d = json.loads(kt._handle_create({"board": "default", "title": "derived", "assignee": "default"}))
    assert d["ok"] is True
    assert d["assignee_remapped"]["from"] == "default"
    assert d["assignee_remapped"]["to"] == "daedalus"
    from hermes_cli import kanban_db as kb
    conn = kb.connect()
    try:
        assert kb.get_task(conn, d["task_id"]).assignee == "daedalus"
        kinds = [
            r[0] for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (d["task_id"],)
            )
        ]
        assert "assignee_remapped" in kinds
    finally:
        conn.close()


def test_create_worker_default_assignee_refused_without_knob(worker_env, monkeypatch):
    _pin_kanban_cfg(monkeypatch, {"default_assignee": ""})
    from tools import kanban_tools as kt
    d = json.loads(kt._handle_create({"board": "default", "title": "derived", "assignee": "default"}))
    assert "error" in d
    assert "kanban.default_assignee" in d["error"]


def test_create_operator_default_assignee_untouched(worker_env, monkeypatch):
    """Operator/CLI creates (no worker marker) may still assign 'default'."""
    from hermes_cli import kanban_worker_policy as kwp
    _pin_kanban_cfg(monkeypatch, {"default_assignee": "daedalus"})
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from tools import kanban_tools as kt
    d = json.loads(kt._handle_create({"board": "default", "title": "mine", "assignee": "default"}))
    assert d["ok"] is True
    assert "assignee_remapped" not in d
    from hermes_cli import kanban_db as kb
    conn = kb.connect()
    try:
        assert kb.get_task(conn, d["task_id"]).assignee == "default"
    finally:
        conn.close()


def test_create_persists_model_override(worker_env):
    """kanban_create accepts model_override and persists it (the read side
    at 327/372 already surfaces it)."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    d = json.loads(kt._handle_create({"board": "default", 
        "title": "opus child", "assignee": "peer",
        "model_override": "claude-opus-4-8",
    }))
    assert d["ok"] is True
    conn = kb.connect()
    try:
        child = kb.get_task(conn, d["task_id"])
        assert child.model_override == "claude-opus-4-8"
    finally:
        conn.close()


def test_create_tool_stamps_session_and_origin(worker_env, monkeypatch):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    # A CHAT session's tool create (not a dispatched worker run): a worker
    # run's per-run id is never a card's home (t_f59538cf item 1).
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "20260924_000000_toolsess")
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_NAME", "#ops")
    # Upstream 3c33231096: provenance is stamped only for a session that exists
    # in this profile's state.db (phantom session ids are rejected).
    from hermes_constants import get_hermes_home
    from hermes_state import SessionDB
    _db = SessionDB(db_path=get_hermes_home() / "state.db")
    try:
        _db.create_session(session_id="20260924_000000_toolsess", source="discord")
    finally:
        _db.close()
    d = json.loads(kt._handle_create({"board": "default", "title": "tool card", "assignee": "peer",
                                      "body": "work"}))
    assert d["ok"] is True
    conn = kb.connect()
    try:
        t = kb.get_task(conn, d["task_id"])
        assert t.session_id == "20260924_000000_toolsess"
        assert t.body.splitlines()[0].startswith(
            "origin: discord #ops \u00b7 session 20260924_000000_toolsess")
    finally:
        conn.close()


def test_create_tool_without_session_is_unhomed(worker_env, monkeypatch):
    """Cron/worker creates with no session env are born 'unhomed', never NULL."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    d = json.loads(kt._handle_create({"board": "default", "title": "orphan", "assignee": "peer"}))
    assert d["ok"] is True
    conn = kb.connect()
    try:
        raw = conn.execute("SELECT session_id FROM tasks WHERE id = ?",
                           (d["task_id"],)).fetchone()
        assert raw["session_id"] == kb.UNHOMED_SESSION
    finally:
        conn.close()


def test_create_rewrites_retired_model_override(worker_env):
    """G7 (t_1e1450d1): a RETIRED id on kanban_create is stored as its successor, with a note."""
    import os
    from pathlib import Path as _P
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    cfg = _P(os.environ["HERMES_HOME"]) / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "model-retired-ids.txt").write_text("claude-opus-4-7 cutover=2026-11-18T21:52-08:00\n", encoding="utf-8")
    (cfg / "model-successors.json").write_text(json.dumps({"successors": {"claude-opus-4-7": "claude-opus-4-8"}}), encoding="utf-8")
    d = json.loads(kt._handle_create({"board": "default", "title": "old id", "assignee": "peer",
                                      "model_override": "claude-opus-4-7"}))
    assert d["ok"] is True
    assert d["model_rewritten"].startswith("model rewritten: claude-opus-4-7 -> claude-opus-4-8")
    conn = kb.connect()
    try:
        assert kb.get_task(conn, d["task_id"]).model_override == "claude-opus-4-8"
    finally:
        conn.close()
    # An idempotency hit returns the stored card: no rewrite note unless that card holds the successor.
    (cfg / "model-successors.json").write_text(json.dumps({"successors": {"claude-opus-4-7": "claude-opus-4-9"}}), encoding="utf-8")
    a = json.loads(kt._handle_create({"board": "default", "title": "keyed", "assignee": "peer",
                                      "idempotency_key": "g7-k"}))
    b = json.loads(kt._handle_create({"board": "default", "title": "keyed", "assignee": "peer",
                                      "idempotency_key": "g7-k", "model_override": "claude-opus-4-7"}))
    assert b["task_id"] == a["task_id"] and "model_rewritten" not in b
    # A lane-prefixed id is split at storage (Studio runtime: cpa/gpt-6.2-sol -> ('gpt-6.2-sol', 'cpa'));
    # the note must still be sent.
    orig = kb._resolve_stored_model_pair
    kb._resolve_stored_model_pair = lambda m, p: (m.split("/", 1)[1], "cpa") if m and m.startswith("cpa/") else orig(m, p)
    try:
        c = json.loads(kt._handle_create({"board": "default", "title": "prefixed", "assignee": "peer",
                                          "model_override": "cpa/claude-opus-4-7"}))
    finally:
        kb._resolve_stored_model_pair = orig
    assert c["ok"] is True
    assert "cpa/claude-opus-4-9" in c.get("model_rewritten", ""), c


def test_create_no_model_override_is_null(worker_env):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    d = json.loads(kt._handle_create({"board": "default", "title": "plain child", "assignee": "peer"}))
    assert d["ok"] is True
    conn = kb.connect()
    try:
        child = kb.get_task(conn, d["task_id"])
        assert child.model_override is None
    finally:
        conn.close()


def test_create_rejects_non_string_model_override(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "t", "assignee": "a", "model_override": 42,
    })
    assert json.loads(out).get("error")


def test_create_rejects_non_list_parents(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", "title": "t", "assignee": "a", "parents": 42})
    assert json.loads(out).get("error")


def test_create_parses_triage_string_false(worker_env):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    out = kt._handle_create({"board": "default", 
        "title": "not triage",
        "assignee": "peer",
        "triage": "false",
    })
    d = json.loads(out)
    assert d["ok"] is True
    conn = kb.connect()
    try:
        task = kb.get_task(conn, d["task_id"])
        # Both triage=False and triage=True land in "triage" for a
        # WORKER-created card now (the 2026-09-22 fan-out brake), so status
        # alone no longer discriminates the bool parse. The discriminator is
        # WHY it parked: triage="false" → the policy parked it
        # (parked_by_policy event); triage="true" → the caller asked for
        # triage and no policy event is written. See the sibling
        # ..._string_true test for the other half.
        assert task.status == "triage"
        kinds = [e.kind for e in kb.list_events(conn, d["task_id"])]
        assert "parked_by_policy" in kinds, kinds
    finally:
        conn.close()


def test_create_parses_triage_string_true(worker_env):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    out = kt._handle_create({"board": "default", 
        "title": "needs triage",
        "assignee": "peer",
        "triage": "true",
    })
    d = json.loads(out)
    assert d["ok"] is True
    conn = kb.connect()
    try:
        task = kb.get_task(conn, d["task_id"])
        assert task.status == "triage"
        # The caller ASKED for triage, so the fan-out brake did not fire —
        # this is the discriminating half of the bool-parse pair above.
        kinds = [e.kind for e in kb.list_events(conn, d["task_id"])]
        assert "parked_by_policy" not in kinds, kinds
    finally:
        conn.close()


def test_create_rejects_bad_triage(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "bad triage",
        "assignee": "peer",
        "triage": "sometimes",
    })
    assert "triage must be" in json.loads(out).get("error", "")


def test_create_accepts_string_parent(worker_env):
    """Convenience: a single parent id as string is coerced to [id]."""
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "t", "assignee": "a", "parents": worker_env,
    })
    assert json.loads(out)["ok"]


def test_create_accepts_skills_list(worker_env):
    """Tool writes the per-task skills through to the kernel."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    out = kt._handle_create({"board": "default", 
        "title": "skilled",
        "assignee": "linguist",
        "skills": ["translation", "github-code-review"],
    })
    d = json.loads(out)
    assert d["ok"] is True
    with kb.connect() as conn:
        task = kb.get_task(conn, d["task_id"])
    assert task.skills == ["translation", "github-code-review"]


def test_create_accepts_skills_string(worker_env):
    """Convenience: a single skill name as string is coerced to [name]."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    out = kt._handle_create({"board": "default", 
        "title": "one-skill",
        "assignee": "a",
        "skills": "translation",
    })
    d = json.loads(out)
    assert d["ok"] is True
    with kb.connect() as conn:
        task = kb.get_task(conn, d["task_id"])
    assert task.skills == ["translation"]


def test_create_rejects_non_list_skills(worker_env):
    """skills: 42 must be rejected, not silently dropped."""
    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "t", "assignee": "a", "skills": 42,
    })
    assert json.loads(out).get("error")


def test_create_forwards_reasoning_effort(worker_env):
    from tools import kanban_tools as kt

    created = json.loads(
        kt._handle_create({"board": "default", 
            "title": "deep child task",
            "assignee": "peer",
            "reasoning_effort": "high",
        })
    )
    assert created["reasoning_effort"] == "high"

    from hermes_cli import kanban_db as kb

    with kb.connect() as conn:
        task = kb.get_task(conn, created["task_id"])

    assert task is not None
    assert task.reasoning_effort == "high"


def test_create_preserves_none_reasoning_effort(worker_env):
    from tools import kanban_tools as kt

    created = json.loads(
        kt._handle_create({"board": "default", 
            "title": "non-reasoning child task",
            "assignee": "peer",
            "reasoning_effort": "none",
        })
    )

    from hermes_cli import kanban_db as kb

    with kb.connect() as conn:
        task = kb.get_task(conn, created["task_id"])

    assert task is not None
    assert task.reasoning_effort == "none"


def test_create_omitted_reasoning_effort_inherits(worker_env):
    from tools import kanban_tools as kt

    created = json.loads(
        kt._handle_create({"board": "default", 
            "title": "inheriting child task",
            "assignee": "peer",
        })
    )

    assert created["reasoning_effort"] is None


def test_create_rejects_invalid_reasoning_effort(worker_env):
    from tools import kanban_tools as kt

    result = json.loads(
        kt._handle_create({"board": "default", 
            "title": "invalid child task",
            "assignee": "peer",
            "reasoning_effort": "extremely-hard",
        })
    )

    assert "reasoning_effort must be one of" in result["error"]


def test_show_surfaces_reasoning_effort(worker_env):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    with kb.connect() as conn:
        task_id = kb.create_task(
            conn,
            title="non-reasoning task",
            assignee="peer",
            reasoning_effort="none",
        )

    shown = json.loads(kt._handle_show({"task_id": task_id}))

    assert shown["task"]["reasoning_effort"] == "none"


def test_create_schema_exposes_optional_reasoning_effort():
    from hermes_constants import VALID_REASONING_EFFORTS
    from tools import kanban_tools as kt

    properties = kt.KANBAN_CREATE_SCHEMA["parameters"]["properties"]

    assert properties["reasoning_effort"]["enum"] == [
        "",
        "none",
        *(e for e in VALID_REASONING_EFFORTS if e != "persistent"),  # a session-only mode, no card level
    ]
    assert "reasoning_effort" not in kt.KANBAN_CREATE_SCHEMA["parameters"]["required"]


@pytest.mark.parametrize("explicit", [{"workspace_kind": "scratch"}, {"project": ""}])
@pytest.mark.parametrize("target_scoped", [False, True])
def test_create_explicit_scratch_ignores_ambient_board_project(
    worker_env, tmp_path, explicit, target_scoped,
):
    """#106342: an explicit scratch / empty project wins over the project the
    session's current board (and, when scoped, the target board itself) carries.
    Omitting both still inherits the target board's project."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import projects_db as pdb
    from tools import kanban_tools as kt

    repo = tmp_path / "repo"
    repo.mkdir()
    with pdb.connect_closing() as pconn:
        project_id = pdb.create_project(pconn, name="Ambient", primary_path=str(repo))
    kb.write_board_metadata("default", project_id=project_id)
    kb.create_board("target", name="Target", project_id=project_id if target_scoped else "")

    def create(**extra):
        result = json.loads(kt._handle_create(
            {"board": "target", "title": "card", "assignee": "peer", **extra}))
        assert result["ok"] is True
        return result["workspace_kind"], result["project_id"]

    assert create(**explicit) == ("scratch", None)
    assert create() == (("worktree", project_id) if target_scoped else ("scratch", None))


def test_link_running_child_allows_owner_but_rejects_foreign(monkeypatch, worker_env):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        own_parent = kb.create_task(conn, title="own review")
        own_run_id = kb.get_task(conn, worker_env).current_run_id
        foreign_parent = kb.create_task(conn, title="foreign review")
        foreign_child = kb.create_task(conn, title="foreign worker")
        assert kb.claim_task(conn, foreign_child, claimer="other") is not None

    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(own_run_id))
    own = json.loads(kt._handle_link({"parent_id": own_parent, "child_id": worker_env}))
    foreign = json.loads(kt._handle_link(
        {"parent_id": foreign_parent, "child_id": foreign_child},
    ))

    assert own["ok"] is True
    assert "child is already running" in foreign["error"]
    with kbc.connect() as conn:
        assert kb.parent_ids(conn, worker_env) == [own_parent]
        assert kb.parent_ids(conn, foreign_child) == []


def test_unblock_happy_path(monkeypatch, worker_env):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="blocked", assignee="worker")
        kb.block_task(conn, tid, reason="waiting", kind="needs_input")
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_unblock({"task_id": tid})
    d = json.loads(out)
    assert d["ok"] is True
    assert d["status"] == "ready"

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, tid).status == "ready"
    finally:
        conn.close()


def test_unblock_with_pending_parents_returns_todo(monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "orchestrator")
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (child,))
        conn.commit()
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_unblock({"task_id": child})
    d = json.loads(out)
    assert d["ok"] is True
    assert d["status"] == "todo"

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, child).status == "todo"
    finally:
        conn.close()


def test_worker_lifecycle_through_tools(worker_env):
    """Drive the full claim -> heartbeat -> comment -> complete lifecycle
    exclusively through the tools, then verify the DB state matches what
    the dispatcher/notifier expect."""
    from tools import kanban_tools as kt

    # 1. show — worker orientation
    show = json.loads(kt._handle_show({}))
    assert show["task"]["id"] == worker_env

    # 2. heartbeat during long op
    assert json.loads(kt._handle_heartbeat({"note": "warming up"}))["ok"]

    # 3. comment for a future peer
    assert json.loads(kt._handle_comment({
        "task_id": worker_env,
        "body": "note: using stdlib sqlite3 bindings",
    }))["ok"]

    # 4. spawn a child task for follow-up
    child_out = json.loads(kt._handle_create({"board": "default", 
        "title": "write integration test",
        "assignee": "qa",
        "parents": [worker_env],
    }))
    assert child_out["ok"]

    # 5. complete with structured handoff
    comp = json.loads(kt._handle_complete({
        "summary": "implemented + spawned QA follow-up",
        "metadata": {"child_task": child_out["task_id"]},
    }))
    assert comp["ok"]

    # Verify final state
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        parent = kb.get_task(conn, worker_env)
        assert parent.status == "done"
        assert parent.current_run_id is None
        run = kb.latest_run(conn, worker_env)
        assert run.outcome == "completed"
        assert run.metadata == {"child_task": child_out["task_id"]}
        # Fan-out brake (2026-09-22) + r16 K (2026-09-29): the child was minted
        # under the worker's own RUNNING card -- an already-ruled parent -- so
        # it lands in todo (not triage) and recompute_ready promotes it to
        # ready when the parent completes. Only a NEEDS RULING: body line or an
        # unruled parent parks it in triage (see test_kanban_fanout_brakes).
        child = kb.get_task(conn, child_out["task_id"])
        assert child.status == "ready", (
            f"ruled-parent child should promote after parent done, got {child.status}"
        )
        # Comment is visible
        assert len(kb.list_comments(conn, worker_env)) == 1
        # Heartbeat event recorded
        hb = [e for e in kb.list_events(conn, worker_env) if e.kind == "heartbeat"]
        assert len(hb) == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# System-prompt guidance injection
# ---------------------------------------------------------------------------


def test_kanban_guidance_prompt_size_bounded():
    """KANBAN_GUIDANCE is injected into every kanban-capable process's system
    prompt and resolved once at agent init, so its size is a per-worker token
    tax paid on every spawn. Bound it as an invariant, not a change-detector:
    the ceiling (8000 chars, roughly 2000 tokens) leaves headroom above the
    current ~6.2k chars for tight additions, while catching accidental bloat
    (pasted docs, duplicated sections) before it ships to every worker.
    """
    from agent.prompt_builder import KANBAN_GUIDANCE

    assert len(KANBAN_GUIDANCE) < 8000, (
        f"KANBAN_GUIDANCE is {len(KANBAN_GUIDANCE)} chars; it is injected into "
        "every kanban worker's system prompt — trim it or consciously re-bound "
        "this invariant with justification."
    )


def test_kanban_guidance_orchestrator_decision_ownership():
    """The orchestrator section must carry the split-brain prevention
    contract: decisions are made by the orchestrator before fan-out and
    stamped into every dependent card body."""
    from agent.prompt_builder import KANBAN_GUIDANCE

    assert KANBAN_GUIDANCE.count("Decision ownership.") == 1
    assert "Never let two subtree cards decide the same question" in KANBAN_GUIDANCE
    assert "workers cannot see sibling context" in KANBAN_GUIDANCE


def test_kanban_guidance_names_alerts_pager_rule():
    """Workers twice staged raw #alerts senders that home-autocommit then
    quarantined (t_9056981b, t_5685054a). The one paging rule must reach every
    worker through the injected guidance, not a skill it may not load."""
    from agent.prompt_builder import KANBAN_GUIDANCE

    assert "scripts/lib/episode_pager.py" in KANBAN_GUIDANCE
    assert "# alerts-pager-ok: <reason>" in KANBAN_GUIDANCE


# ---------------------------------------------------------------------------
# Worker task-ownership enforcement (regression tests for #19534)
# ---------------------------------------------------------------------------
#
# A worker process has HERMES_KANBAN_TASK set to its own task id. The
# destructive tools (kanban_complete, kanban_block, kanban_heartbeat,
# kanban_unblock) must refuse to operate
# on any OTHER task id, even if the caller supplies an explicit `task_id`
# argument. Workers legitimately call kanban_show / kanban_list /
# kanban_comment / kanban_create / kanban_link on other tasks, so those
# are unrestricted.
#
# Orchestrator profiles (no HERMES_KANBAN_TASK in env) are intentionally
# exempt — their job is routing, and they sometimes close out child
# tasks on behalf of the child.


def test_worker_complete_rejects_foreign_task_id(worker_env):
    """A worker cannot complete a task that isn't its own (#19534)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        other = kb.create_task(conn, title="sibling")
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (other,))
        conn.commit()
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_complete({"task_id": other, "summary": "HIJACK"})
    d = json.loads(out)
    assert d.get("ok") is not True
    assert "refusing to mutate" in d.get("error", "")

    # Sibling task must be untouched.
    conn = kbc.connect()
    try:
        assert kb.get_task(conn, other).status == "ready"
    finally:
        conn.close()


def test_worker_foreign_close_refusal_names_board_and_operator_route(worker_env):
    """pc-bee29201: a worker sent to close a card on another board is told where it is and
    how to get it closed, not only that it may not."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb.create_board("ops")
    conn = kbc.connect(board="ops")
    try:
        other = kb.create_task(conn, title="card on another board")
    finally:
        conn.close()

    from tools import kanban_tools as kt
    err = json.loads(kt._handle_complete({"task_id": other, "summary": "close it"})).get("error", "")
    assert "refusing to mutate" in err
    assert f"{other} (on board ops)" in err
    assert "kanban_block(kind='needs_input'" in err
    assert f"hermes kanban --board ops complete {other}" in err
    conn = kbc.connect(board="ops")
    try:
        assert kb.get_task(conn, other).status != "done"
    finally:
        conn.close()


def test_worker_can_comment_on_foreign_task(worker_env):
    """Cross-task commenting must remain unrestricted (#19713 policy).

    The author-forgery hardening removed args['author'] but deliberately
    did NOT add an ownership gate to kanban_comment — comments are the
    documented handoff channel between tasks. This test pins that policy
    so a future change accidentally adding ``_enforce_worker_task_ownership``
    to ``_handle_comment`` would fail CI immediately.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        other = kb.create_task(conn, title="sibling")
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_comment({
        "task_id": other,
        "body": "handoff: see prior findings before starting",
    })
    d = json.loads(out)
    assert d.get("ok") is True, f"cross-task comment must succeed: {d}"

    # The comment lands on the foreign task, attributed to the worker's
    # HERMES_PROFILE — never to a caller-controlled string.
    conn = kbc.connect()
    try:
        comments = kb.list_comments(conn, other)
        assert len(comments) == 1
        assert comments[0].author == "test-worker"
        assert comments[0].body.startswith("handoff:")
    finally:
        conn.close()


def test_worker_unblock_rejects_foreign_task_id(worker_env):
    """A worker cannot unblock any task — kanban_unblock is orchestrator-only.

    The check fires before the per-task ownership check, so the error
    surface is the orchestrator-only refusal rather than the
    cross-task-ownership refusal. Either is fine — the property we're
    pinning is "worker cannot mutate foreign task via kanban_unblock".
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        other = kb.create_task(conn, title="blocked sibling", assignee="peer")
        kb.block_task(conn, other, reason="waiting", kind="needs_input")
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_unblock({"task_id": other})
    d = json.loads(out)
    err = d.get("error", "")
    assert "orchestrator-only" in err or "refusing to mutate" in err, (
        f"expected worker-rejection error, got {err}"
    )

    conn = kbc.connect()
    try:
        assert kb.get_task(conn, other).status == "blocked"
    finally:
        conn.close()


def test_orchestrator_complete_any_task_allowed(monkeypatch, tmp_path):
    """Orchestrator profiles (no HERMES_KANBAN_TASK) can still complete
    any task via explicit task_id. The check only applies to workers."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from pathlib import Path as _P
    monkeypatch.setattr(_P, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="child to close out")
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        conn.commit()
    finally:
        conn.close()

    from tools import kanban_tools as kt
    out = kt._handle_complete({"task_id": tid, "summary": "orchestrator close"})
    d = json.loads(out)
    assert d.get("ok") is True and d.get("task_id") == tid


# ---------------------------------------------------------------------------
# kanban_create auto-subscribe behaviour
#
# When a worker calls kanban_create from inside a session that has a
# persistent delivery channel, the originating session should be
# subscribed to the new task's completion/block events automatically.
# - Gateway sessions: HERMES_SESSION_PLATFORM + HERMES_SESSION_CHAT_ID set.
# - TUI sessions: HERMES_SESSION_KEY (or HERMES_SESSION_ID) set, with
#   the platform/chat_id ContextVars intentionally empty.
# - CLI / cron / test sessions: no delivery channel -> no subscription.
# - Config gate kanban.auto_subscribe_on_create: false -> no subscription
#   even when the session has a delivery channel.
# ---------------------------------------------------------------------------

def _list_subs_for_task(task_id):
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn
    conn = kbc.connect()
    try:
        return list(kbn.list_notify_subs(conn, task_id))
    finally:
        conn.close()


def _sub_index(subs):
    """Normalise a list of notify-subs (dicts or objects) into dicts
    keyed by platform+chat_id, so assertions work regardless of the
    return shape."""
    out = []
    for s in subs:
        if isinstance(s, dict):
            out.append(s)
        else:
            out.append({
                "platform": getattr(s, "platform", None),
                "chat_id": getattr(s, "chat_id", None),
                "thread_id": getattr(s, "thread_id", None),
                "user_id": getattr(s, "user_id", None),
                "delivery_metadata": getattr(s, "delivery_metadata", None),
                "notifier_profile": getattr(s, "notifier_profile", None),
            })
    return out


def test_create_subscribes_gateway_session(monkeypatch, worker_env):
    """A gateway session (platform + chat_id set) gets auto-subscribed
    to its own kanban_create result, and the response surfaces the
    ``subscribed`` flag so the orchestrator can react."""
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "chat-42")
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "thread-7")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "user-9")
    monkeypatch.setenv("HERMES_SESSION_USER_ID_ALT", "alt-user-9")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "forum")

    out = kt._handle_create({"board": "default", 
        "title": "auto-sub gateway",
        "assignee": "peer",
    })
    d = json.loads(out)
    assert d["ok"] is True
    new_tid = d["task_id"]
    assert d["subscribed"] is True, d

    subs = _sub_index(_list_subs_for_task(new_tid))
    assert len(subs) == 1
    s = subs[0]
    assert s["platform"] == "telegram"
    assert s["chat_id"] == "chat-42"
    assert s["thread_id"] == "thread-7"
    assert s["user_id"] == "user-9"
    assert s["user_id_alt"] == "alt-user-9"
    assert s["chat_type"] == "forum"
    # Wake is the default (Ace 2026-10-03, t_74bf5296; superseded t_6d6e9467).
    assert s["delivery_mode"] == "notify+wake"


def test_create_wake_false_opts_gateway_session_out_of_wake(monkeypatch, worker_env):
    """``wake=False`` keeps a gateway auto-sub notify-only (t_74bf5296)."""
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "chat-42")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "user-9")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "dm")

    d = json.loads(kt._handle_create({"board": "default", 
        "title": "auto-sub notify only", "assignee": "peer", "wake": False,
    }))
    assert d["ok"] is True and d["subscribed"] is True, d
    subs = _sub_index(_list_subs_for_task(d["task_id"]))
    assert [s["delivery_mode"] for s in subs] == ["notify"]


def test_create_wake_true_opts_gateway_session_into_wake(monkeypatch, worker_env):
    """``wake=True`` forces a notify+wake gateway sub."""
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "chat-42")
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "thread-7")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "user-9")
    monkeypatch.setenv("HERMES_SESSION_USER_ID_ALT", "alt-user-9")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "forum")

    out = kt._handle_create({"board": "default", 
        "title": "auto-sub gateway",
        "assignee": "peer",
        "wake": True,
    })
    d = json.loads(out)
    assert d["ok"] is True
    new_tid = d["task_id"]
    assert d["subscribed"] is True, d

    subs = _sub_index(_list_subs_for_task(new_tid))
    assert len(subs) == 1
    s = subs[0]
    assert s["platform"] == "telegram"
    assert s["chat_id"] == "chat-42"
    assert s["thread_id"] == "thread-7"
    assert s["user_id"] == "user-9"
    assert s["user_id_alt"] == "alt-user-9"
    assert s["chat_type"] == "forum"
    assert s["delivery_mode"] == "notify+wake"


def test_create_subscribes_tui_session_via_session_key(monkeypatch, worker_env):
    """TUI / desktop sessions don't have a platform/chat_id (single
    local channel), but the parent process exports HERMES_SESSION_KEY.
    We should still auto-subscribe, with platform='tui' and
    chat_id=<key>."""
    from tools import kanban_tools as kt
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    monkeypatch.delenv("HERMES_SESSION_CHAT_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_THREAD_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_USER_ID", raising=False)
    monkeypatch.setenv("HERMES_SESSION_KEY", "tui-session-abc")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    out = kt._handle_create({"board": "default", 
        "title": "auto-sub tui",
        "assignee": "peer",
    })
    d = json.loads(out)
    assert d["ok"] is True
    new_tid = d["task_id"]
    assert d["subscribed"] is True, d

    subs = _sub_index(_list_subs_for_task(new_tid))
    assert len(subs) == 1
    assert subs[0]["platform"] == "tui"
    assert subs[0]["chat_id"] == "tui-session-abc"
    assert subs[0]["chat_type"] == "dm"
    assert subs[0]["delivery_mode"] == "notify"


def test_create_does_not_subscribe_in_cli_session(monkeypatch, worker_env):
    """CLI / cron / test sessions have no persistent delivery channel.
    _maybe_auto_subscribe returns False and no row is written."""
    from tools import kanban_tools as kt
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    monkeypatch.delenv("HERMES_SESSION_CHAT_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    out = kt._handle_create({"board": "default", 
        "title": "no sub cli",
        "assignee": "peer",
    })
    d = json.loads(out)
    assert d["ok"] is True
    assert d["subscribed"] is False, d

    assert _list_subs_for_task(d["task_id"]) == []


def test_create_tui_subscription_binds_to_live_session_after_compaction_fork(monkeypatch, worker_env, tmp_path):
    """#110068: the inherited HERMES_SESSION_KEY can name a session already superseded
    by a compaction fork. Auto-subscribe must bind to the live continuation tip resolved
    from the session store, not the stale key the process was launched with."""
    from hermes_constants import get_hermes_home
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tools import kanban_tools as kt

    stale, live = "20260912_231110_stale", "20260913_000649_live"
    db = storage_handle(get_hermes_home())
    seed_session(db, stale, "tui")
    seed_messages(db, stale, {"role": "user", "content": "pre-fork turn"})
    db.sessions.end(stale, "compression")
    seed_session(db, live, "tui", parent_session_id=stale)
    seed_messages(db, live, {"role": "assistant", "content": "post-fork turn"})

    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    monkeypatch.delenv("HERMES_SESSION_CHAT_ID", raising=False)
    monkeypatch.setenv("HERMES_SESSION_KEY", stale)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setenv("HERMES_PROFILE", "default")

    out = kt._handle_create({
        "title": "auto-sub tui post-fork",
        "assignee": "peer",
        "board": "default",
    })
    d = json.loads(out)
    assert d["ok"] is True
    assert d["subscribed"] is True, d

    subs = _sub_index(_list_subs_for_task(d["task_id"]))
    assert len(subs) == 1
    assert subs[0]["platform"] == "tui"
    assert subs[0]["chat_id"] == live


def test_live_tui_session_key_uses_profile_store(monkeypatch, tmp_path):
    """A named-profile session's lineage lives in profiles/<x>/state.db, not the default
    store: resolution must open THAT store."""
    from hermes_cli import profiles as profiles_mod
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tools import kanban_tools as kt

    stale, live = "stale-teamx", "live-teamx"
    store = tmp_path / "profiles" / "teamx"
    store.mkdir(parents=True)
    db = storage_handle(store)
    seed_session(db, stale, "tui")
    seed_messages(db, stale, {"role": "user", "content": "pre-fork turn"})
    db.sessions.end(stale, "compression")
    seed_session(db, live, "tui", parent_session_id=stale)
    seed_messages(db, live, {"role": "user", "content": "post-fork turn"})

    monkeypatch.setattr(profiles_mod, "profile_exists", lambda name: name == "teamx")
    monkeypatch.setattr(profiles_mod, "get_profile_dir", lambda name: str(store))
    assert kt._live_tui_session_key(stale, "teamx") == live


def test_live_tui_session_key_fails_open_to_original_key(monkeypatch):
    """Store unavailability must degrade to current behaviour (subscribe to the inherited
    key), never fail the kanban_create call."""
    import persistence_assembly
    from tools import kanban_tools as kt

    def _boom(*args, **kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(persistence_assembly, "open_persistence", _boom)
    assert kt._live_tui_session_key("stale-key", "default") == "stale-key"
    assert kt._live_tui_session_key("stale-key", None) == "stale-key"
    # An unresolvable profile also falls through to the default store path.
    import hermes_cli.profiles as profiles_mod
    monkeypatch.setattr(profiles_mod, "profile_exists", lambda name: False)
    assert kt._live_tui_session_key("stale-key", "ghost-profile") == "stale-key"


def test_create_respects_auto_subscribe_on_create_false(monkeypatch, worker_env, tmp_path):
    """The config gate kanban.auto_subscribe_on_create=false must
    suppress auto-subscription even when the session has a delivery
    channel. This is the knob that addresses the upstream design
    concern from PR #19718 (reverted in #19721) — users who want
    explicit kanban_notify-subscribe calls per task get that."""
    # worker_env already created <tmp>/.hermes; use a fresh sibling
    # home to avoid mkdir() colliding with the worker's directory.
    home = tmp_path / "gate-home" / ".hermes"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "kanban:\n  auto_subscribe_on_create: false\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "channel-1")

    from tools import kanban_tools as kt
    out = kt._handle_create({"board": "default", 
        "title": "no sub gated",
        "assignee": "peer",
    })
    d = json.loads(out)
    assert d["ok"] is True
    assert d["subscribed"] is False, d

    assert _list_subs_for_task(d["task_id"]) == []


def test_maybe_auto_subscribe_swallows_add_notify_sub_failure(monkeypatch, worker_env):
    """If add_notify_sub itself raises (e.g. DB locked, schema drift),
    _maybe_auto_subscribe must NOT bubble that up and fail the parent
    kanban_create. The function returns False and the parent create
    still succeeds with subscribed=False."""
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "chat-42")

    from hermes_cli import kanban_db_notify as kbn

    def _boom(*a, **kw):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(kbn, "add_notify_sub", _boom)

    out = kt._handle_create({"board": "default", 
        "title": "auto-sub tolerates add_notify_sub failure",
        "assignee": "peer",
    })
    d = json.loads(out)
    assert d["ok"] is True, d
    assert d["subscribed"] is False, d


# ---------------------------------------------------------------------------
# Attachments — kanban_attach / kanban_attach_url / kanban_attachments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [
    pytest.param(b"column     aligned       value\n" * 350, id="spaces"),
    pytest.param(bytes(range(256)) * 32, id="binary"),
])
def test_attach_returns_verified_stored_digest(worker_env, payload):
    import base64
    import hashlib
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    digest = hashlib.sha256(payload).hexdigest()
    result = json.loads(kt._handle_attach({
        "task_id": worker_env, "filename": "artifact.bin",
        "content_base64": base64.b64encode(payload).decode("ascii"),
        "expected_sha256": digest,
    }))
    assert result.get("ok") is True, result
    assert result["sha256"] == digest
    conn = kb.connect()
    try:
        attachment = kb.get_attachment(conn, result["attachment_id"])
        assert attachment is not None
        assert hashlib.sha256(Path(attachment.stored_path).read_bytes()).hexdigest() == digest
    finally:
        conn.close()


def test_attach_rejects_digest_mismatch_without_storing(worker_env):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    result = json.loads(kt._handle_attach({
        "task_id": worker_env, "filename": "artifact.bin", "content_base64": "YWJj",
        "expected_sha256": "0" * 64,
    }))
    assert result.get("ok") is not True, result
    assert "sha256" in result["error"]
    conn = kb.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
    finally:
        conn.close()


def test_attach_requires_source_digest(worker_env):
    from tools import kanban_tools as kt

    out = json.loads(kt._handle_attach({
        "task_id": worker_env, "filename": "artifact.bin", "content_base64": "YWJj",
    }))
    assert "expected_sha256" in out["error"]


def test_attach_rejects_corrupt_disk_write_without_row(worker_env, monkeypatch):
    import base64
    import hashlib
    import io
    from hermes_cli import kanban_attachment_files, kanban_db as kb
    from tools import kanban_tools as kt

    class CorruptFile(io.FileIO):
        def write(self, data):
            return super().write(data.replace(b"     ", b" "))

    monkeypatch.setattr(kanban_attachment_files, "create_new", lambda free: (path := free(), CorruptFile(path, "xb")))
    payload = b"column     aligned\n" * 400
    out = json.loads(kt._handle_attach({
        "task_id": worker_env, "filename": "artifact.txt",
        "content_base64": base64.b64encode(payload).decode("ascii"),
        "expected_sha256": hashlib.sha256(payload).hexdigest(),
    }))
    assert "write verification failed" in out["error"]
    conn = kb.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
        assert list(kb.task_attachments_dir(worker_env).glob("*")) == []
    finally:
        conn.close()


# kanban_attach(path=...) — the bytes never pass through the model. A model
# re-emitting a file as base64 transcribes it and alters long payloads
# (t_31148bf8: 7,408 B in, 7,407 B stored, a digest inside gained a char).


@pytest.mark.parametrize("payload", [
    pytest.param(b"column     aligned       value\n" * 350, id="spaces"),
    pytest.param(bytes(range(256)) * 32, id="binary"),
    pytest.param(("5440c9aeaad7  \u2014 caf\u00e9\n" * 600).encode("utf-8"), id="utf8-hex"),
])
def test_attach_path_is_byte_exact_without_client_digest(worker_env, tmp_path, payload):
    import hashlib
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    src = tmp_path / "evidence.bin"
    src.write_bytes(payload)
    result = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(src)}))
    assert result.get("ok") is True, result
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert result["size"] == len(payload)
    conn = kb.connect()
    try:
        attachment = kb.get_attachment(conn, result["attachment_id"])
        assert attachment.filename == "evidence.bin"
        assert Path(attachment.stored_path).read_bytes() == payload
    finally:
        conn.close()


def test_attach_path_checks_optional_digest_and_stores_nothing_on_mismatch(worker_env, tmp_path):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    src = tmp_path / "a.txt"
    src.write_bytes(b"abc")
    out = json.loads(kt._handle_attach({
        "task_id": worker_env, "path": str(src), "expected_sha256": "0" * 64,
    }))
    assert "expected_sha256" in out["error"]
    conn = kb.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
    finally:
        conn.close()


@pytest.mark.parametrize("args", [
    pytest.param({}, id="neither"),
    pytest.param({"content_base64": "YWJj", "expected_sha256": "x"}, id="both"),
])
def test_attach_requires_exactly_one_source(worker_env, tmp_path, args):
    from tools import kanban_tools as kt

    src = tmp_path / "a.txt"
    src.write_bytes(b"abc")
    if args:
        args = dict(args, path=str(src))
    out = json.loads(kt._handle_attach(dict(args, task_id=worker_env, filename="a.txt")))
    assert "exactly one of path" in out["error"]


@pytest.mark.parametrize("make", [
    pytest.param(lambda d: "relative/a.txt", id="relative"),
    pytest.param(lambda d: str(d), id="directory"),
    pytest.param(lambda d: str(d / "missing.txt"), id="missing"),
])
def test_attach_path_rejects_unreadable_sources(worker_env, tmp_path, make):
    from tools import kanban_tools as kt

    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": make(tmp_path)}))
    assert "cannot read path" in out["error"]


def test_attach_path_enforces_size_cap_without_storing(worker_env, tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    monkeypatch.setattr(kb, "KANBAN_ATTACHMENT_MAX_BYTES", 16)
    src = tmp_path / "big.bin"
    src.write_bytes(b"x" * 17)
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(src)}))
    assert "limit" in out["error"]
    conn = kb.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
    finally:
        conn.close()


def test_attach_schema_offers_path_and_requires_no_inline_bytes():
    from tools import kanban_tools as kt

    params = kt.KANBAN_ATTACH_SCHEMA["parameters"]
    assert "path" in params["properties"]
    assert "content_base64" not in params["required"]


def test_attach_url_rejects_non_http_scheme(worker_env):
    from tools import kanban_tools as kt

    out = kt._handle_attach_url({"url": "file:///etc/passwd"})
    d = json.loads(out)
    assert "error" in d
    assert "scheme" in d["error"]


# ---------------------------------------------------------------------------
# kanban_attach_url — SSRF guard (utils/url_safety.is_safe_url per hop)
# ---------------------------------------------------------------------------


@pytest.fixture
def default_url_guard(monkeypatch):
    """Force the SSRF guard to its secure default for this test.

    Clears HERMES_ALLOW_PRIVATE_URLS and resets url_safety's process-lifetime
    cache on both sides so a prior test's opt-in can't leak in.
    """
    from utils import url_safety

    monkeypatch.delenv("HERMES_ALLOW_PRIVATE_URLS", raising=False)
    url_safety._reset_allow_private_cache()
    yield
    url_safety._reset_allow_private_cache()


def _assert_attach_url_blocked(worker_env, url):
    """Call kanban_attach_url with ``url`` and assert the SSRF guard fired
    (clean tool error, no attachment row, no network fetch needed)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    out = kt._handle_attach_url({"url": url})
    d = json.loads(out)
    assert "error" in d, out
    assert "SSRF" in d["error"] or "blocked" in d["error"].lower(), out
    conn = kbc.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
    finally:
        conn.close()


def test_attach_url_blocks_loopback(worker_env, default_url_guard):
    """http://127.0.0.1/ is rejected before any connection is made."""
    _assert_attach_url_blocked(worker_env, "http://127.0.0.1/")


def _fake_public_dns(monkeypatch, mapping):
    """Patch url_safety's getaddrinfo so hostnames in ``mapping`` resolve to
    the given (public) IPs and literal IPs resolve to themselves — no real
    DNS or network traffic."""
    import ipaddress
    import socket as _socket

    real_af, real_sock = _socket.AF_INET, _socket.SOCK_STREAM

    def fake_getaddrinfo(host, *args, **kwargs):
        ip = mapping.get(host)
        if ip is None:
            # Literal IPs pass through; unknown hostnames fail like NXDOMAIN.
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise _socket.gaierror(f"fake DNS: unknown host {host!r}")
            ip = host
        return [(real_af, real_sock, 6, "", (ip, 0))]

    from utils import url_safety
    monkeypatch.setattr(url_safety.socket, "getaddrinfo", fake_getaddrinfo)


class _FakeStreamResponse:
    def __init__(self, *, status_code=200, headers=None, body=b""):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body

    @property
    def is_redirect(self):
        return 300 <= self.status_code < 400 and "location" in {
            k.lower() for k in self.headers
        }

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_attach_url_refuses_a_name_that_turns_internal_before_the_connect(worker_env, default_url_guard, monkeypatch):
    """DNS rebinding: the name is public when the URL is vetted and loopback when the client dials it."""
    import http.server
    import socket
    import threading

    from tools import kanban_tools as kt

    hits = []

    class _Internal(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *_a):
            pass

    answers = iter(["93.184.216.34"])  # the vetting lookup; every later one is internal
    monkeypatch.setattr(socket, "getaddrinfo", lambda _h, p, *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers, "127.0.0.1"), p or 0))])
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Internal) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            out = json.loads(kt._handle_attach_url({"url": f"http://rebind.example:{server.server_address[1]}/x"}))
        finally:
            server.shutdown()

    assert "error" in out and hits == []


def test_attach_url_happy_path_public_host(worker_env, default_url_guard, monkeypatch):
    """A public URL passes the guard and the bytes are stored (mocked fetch)."""
    from pathlib import Path

    import httpx

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    _fake_public_dns(monkeypatch, {"files.example.com": "93.184.216.34"})

    payload = b"public fetch body"

    def fake_stream(_client, method, url, **kwargs):
        assert url == "http://files.example.com/docs/spec.pdf"
        return _FakeStreamResponse(
            status_code=200,
            headers={"content-type": "application/pdf; charset=binary"},
            body=payload,
        )

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)

    out = kt._handle_attach_url({"url": "http://files.example.com/docs/spec.pdf"})
    d = json.loads(out)
    assert d.get("ok") is True, out
    assert d["size"] == len(payload)

    conn = kbc.connect()
    try:
        atts = kb.list_attachments(conn, worker_env)
        assert [a.filename for a in atts] == ["spec.pdf"]
        assert atts[0].content_type == "application/pdf"
        assert Path(atts[0].stored_path).read_bytes() == payload
    finally:
        conn.close()


def test_complete_superseded_by_needs_no_summary(worker_env):
    """The tool-level honest verb: pointer only, no work evidence, closes done."""
    from tools import kanban_tools as kt
    out = kt._handle_complete({"task_id": worker_env, "superseded_by": "t_0c5ac29a -> #889"})
    d = json.loads(out)
    assert d["ok"] is True

    from hermes_cli import kanban_db as kb
    conn = kb.connect()
    try:
        run = kb.latest_run(conn, worker_env)
        assert run.outcome == "superseded"
        assert run.metadata["superseded_by"] == "t_0c5ac29a -> #889"
        assert kb.get_task(conn, worker_env).status == "done"
    finally:
        conn.close()


def test_complete_superseded_by_empty_is_refused(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_complete({"task_id": worker_env, "superseded_by": "   "})
    assert "superseded_by" in out
    from hermes_cli import kanban_db as kb
    conn = kb.connect()
    try:
        assert kb.get_task(conn, worker_env).status == "running"
    finally:
        conn.close()


def test_complete_still_requires_evidence_without_superseded_by(worker_env):
    from tools import kanban_tools as kt
    out = kt._handle_complete({"task_id": worker_env})
    assert "summary" in out and "superseded_by" in out


def test_complete_schema_exposes_superseded_by():
    from tools.kanban_tools import KANBAN_COMPLETE_SCHEMA
    props = KANBAN_COMPLETE_SCHEMA["parameters"]["properties"]
    assert "superseded_by" in props
    assert props["superseded_by"]["type"] == "string"


@pytest.mark.parametrize("bad", ["", "   ", 123, ["abc"]])
def test_attach_path_rejects_invalid_supplied_digest(worker_env, tmp_path, monkeypatch, bad):
    """C7 k138: an invalid expected_sha256 is refused, never ignored."""
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    src = tmp_path / "artifact.txt"
    src.write_bytes(b"payload\n")
    result = json.loads(kt._handle_attach({
        "task_id": worker_env, "path": str(src), "expected_sha256": bad,
    }))
    assert result.get("ok") is not True, result
    assert "expected_sha256" in result.get("error", ""), result
    conn = kb.connect()
    try:
        assert kb.list_attachments(conn, worker_env) == []
    finally:
        conn.close()


def _write_fable_profile():
    import os
    from pathlib import Path as _Path

    prof = _Path(os.environ["HERMES_HOME"]) / "profiles" / "daedalus-fable"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text("model:\n  default: claude-fable-5-1\n", encoding="utf-8")


def _card_count() -> int:
    from hermes_cli import kanban_db as kb

    conn = kb.connect()
    try:
        return conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    finally:
        conn.close()


def test_create_flagship_profile_assignee_needs_allow_flagship(worker_env):
    """kanban_create on a flagship-default profile is gated like --model (t_9e7ba884)."""
    from tools import kanban_tools as kt

    _write_fable_profile()
    refused = json.loads(kt._handle_create({"board": "default", 
        "title": "fable job", "assignee": "daedalus-fable", "parents": [worker_env],
    }))
    assert "assignee profile default" in refused.get("error", ""), refused


@pytest.mark.parametrize("actor", ["worker", "orchestrator", "unverified"])
@pytest.mark.parametrize("route", [
    {"assignee": "daedalus-fable"},                        # the profile-default route
    {"assignee": "test-worker", "model": "claude-fable-5-1"},  # a flagship pin
])
def test_allow_flagship_without_authority_is_refused(worker_env, monkeypatch, actor, route):
    """ONE authority (t_9e7ba884): allow_flagship is honoured only from an operator
    label outside a dispatched worker. A worker, a non-operator orchestrator profile
    and an unproven operator name are refused before any write."""
    from tools import kanban_tools as kt

    _write_fable_profile()
    if actor != "worker":
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
        monkeypatch.setenv("HERMES_PROFILE", "apollo" if actor == "unverified" else "daedalus-opus")
    before = _card_count()
    refused = json.loads(kt._handle_create({"board": "default", 
        "title": "fable job", "parents": [worker_env], "allow_flagship": "delicate infra", **route,
    }))
    assert "allow_flagship is operator/orchestrator-only" in refused.get("error", ""), refused
    assert _card_count() == before


def test_operator_allow_flagship_creates_and_audits(worker_env, monkeypatch):
    """A proven operator session: the reason is honoured, recorded under the
    operator label, and the card dispatches."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_identity

    _write_fable_profile()
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    monkeypatch.setattr(kanban_identity, "operator_label_proven", lambda _n: True)
    ok = json.loads(kt._handle_create({"board": "default", 
        "title": "fable job", "assignee": "daedalus-fable", "parents": [worker_env],
        "allow_flagship": "delicate infra",
    }))
    assert ok.get("ok") is True, ok
    conn = kb.connect()
    try:
        comments = [(c.author, c.body) for c in kb.list_comments(conn, ok["task_id"])]
        refused = kbd.dispatch_once(conn, dry_run=True).flagship_refused
    finally:
        conn.close()
    assert comments == [("apollo", "flagship override: delicate infra")], comments
    assert ok["task_id"] not in refused


def test_show_keeps_newest_sendback_behind_four_long_older_ones(worker_env):
    """Prism 36303e1376d8 repro (t_5949eafd): four 15,000-char sendbacks, then a fifth
    ending in FIX-FIFTH; the bounded kanban_show still carries the fifth."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        for i in range(5):
            text = ("older line of fix text\n" * 700)[:15_000] if i < 4 else "x" * 3_990 + " FIX-FIFTH"
            assert kb.request_sendback(conn, worker_env, payload={
                "v": 1, "key": f"example/repo#44@{'a' * 40}:ci-red:job{i}", "repo": "example/repo",
                "pr": 44, "head": "a" * 40, "source": "ci-red", "reason": f"ci-red:job{i}",
                "retry": "after_change", "summary": text, "evidence": {}, "round": 1})[0]
    finally:
        conn.close()
    shown = json.loads(kt._handle_show({"task_id": worker_env}))
    assert "FIX-FIFTH" in shown["worker_context"]


def test_show_keeps_newest_sendback_behind_long_prior_attempts(worker_env):
    """Prism 36303e1376d8 round 2 (t_5949eafd): ten prior attempts at the 4 KiB field caps
    push the worker context past the show budget; the cut takes them, not the newest send-back."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        long = "attempt line of old history\n" * 300
        for i in range(10):
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, "
                "summary, error, metadata) VALUES (?, 'test-worker', 'done', ?, ?, 'crashed', ?, ?, ?)",
                (worker_env, 1_000 + i, 1_001 + i, long, long, json.dumps({"note": long})))
        conn.commit()
        assert kb.request_sendback(conn, worker_env, payload={
            "v": 1, "key": f"example/repo#44@{'a' * 40}:ci-red:job", "repo": "example/repo",
            "pr": 44, "head": "a" * 40, "source": "ci-red", "reason": "ci-red:job",
            "retry": "after_change", "summary": "fix line\n" * 900 + "FIX-NEWEST", "evidence": {},
            "round": 1})[0]
    finally:
        conn.close()
    raw = kt._handle_show({"task_id": worker_env})
    shown = json.loads(raw)
    assert "FIX-NEWEST" in shown["worker_context"]
    assert len(raw) < 100_000


def test_show_keeps_newest_sendback_with_heading_in_summary(worker_env):
    """Prism 37b4f309d6a8 (t_5949eafd): a `## ` line inside the send-back summary is not the
    section end; the show-budget cut uses the builder's span, so the tail survives."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        long = "attempt line of old history\n" * 300
        for i in range(10):
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, "
                "summary, error, metadata) VALUES (?, 'test-worker', 'done', ?, ?, 'crashed', ?, ?, ?)",
                (worker_env, 1_000 + i, 1_001 + i, long, long, json.dumps({"note": long})))
        conn.commit()
        assert kb.request_sendback(conn, worker_env, payload={
            "v": 1, "key": f"example/repo#44@{'a' * 40}:ci-red:job", "repo": "example/repo",
            "pr": 44, "head": "a" * 40, "source": "ci-red", "reason": "ci-red:job",
            "retry": "after_change",
            "summary": "fix line\n" * 300 + "## Follow-up\n" + "fix line\n" * 600 + "FIX-NEWEST",
            "evidence": {}, "round": 1})[0]
    finally:
        conn.close()
    raw = kt._handle_show({"task_id": worker_env})
    shown = json.loads(raw)
    assert "## Follow-up" in shown["worker_context"]
    assert "FIX-NEWEST" in shown["worker_context"]
    assert len(raw) < 100_000


@pytest.mark.parametrize("case", ["same-dir", "other-dir", "other-dir-same-profile", "omitted"])
def test_child_filed_by_another_profile_keeps_parent_project_only_in_its_workspace(
        monkeypatch, tmp_path, case, kanban_worker):
    """The filing profile's projects.db never held the parent's project (the board is shared,
    projects are per-profile). A ``dir`` child in the parent's own directory and an omitted
    workspace keep the project; a child pointed at another directory never acquires it, even
    when the filing profile could resolve the project itself."""
    from pathlib import Path as _Path

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import projects_db as pdb
    from tools import kanban_tools as kt

    repo, other = tmp_path / "governed-repo", tmp_path / "unrelated-repo"
    repo.mkdir()
    other.mkdir()
    homes = tmp_path / "board-home" / "profiles"  # one board, two profile homes
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    for name in ("home-owner", "home-filer"):
        (homes / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(homes / "home-owner"))
    with pdb.connect_closing() as pconn:
        project_id = pdb.create_project(pconn, name="Governed Repo", primary_path=str(repo))
    parent_ws = {"workspace_kind": "worktree"} if case == "omitted" else {
        "workspace_kind": "dir", "workspace_path": str(repo)}
    with kbc.connect_closing() as conn:
        parent_id = kb.create_task(conn, title="steward card", assignee="home-owner",
                                   project_id=project_id, **parent_ws)
    if case != "other-dir-same-profile":  # there the filer's own store does hold the project
        monkeypatch.setenv("HERMES_HOME", str(homes / "home-filer"))
    monkeypatch.setenv("HERMES_PROFILE", "builder")
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent_id)

    child_ws = {"same-dir": {"workspace_kind": "dir", "workspace_path": str(repo)},
                "omitted": {}}.get(case, {"workspace_kind": "dir", "workspace_path": str(other)})
    payload = json.loads(kt._handle_create(
        {"title": "builder child", "assignee": "home-owner", "parents": [parent_id], **child_ws}))
    assert payload.get("ok") is True, payload
    with kbc.connect_closing() as conn:
        child = kb.get_task(conn, payload["task_id"])

    expected = {
        "same-dir": (project_id, "dir", str(repo), None),
        "other-dir": (None, "dir", str(other), None),
        "other-dir-same-profile": (None, "dir", str(other), None),
        "omitted": (project_id, "worktree", str(repo / ".worktrees" / child.id), child.branch_name),
    }[case]
    assert (child.project_id, child.workspace_kind, child.workspace_path, child.branch_name) == expected
    if case == "omitted":
        assert child.branch_name and child.id in child.branch_name
    else:
        assert not (repo / ".worktrees").exists()


class TestDefaultTaskId:
    def test_numeric_task_id_is_coerced(self, monkeypatch):
        from tools import kanban_tools as kt
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        assert kt._default_task_id(12345) == "12345"
        assert kt._default_task_id(0) == "0"

    def test_whitespace_task_id_is_stripped(self, monkeypatch):
        from tools import kanban_tools as kt
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        assert kt._default_task_id("  task-99  ") == "task-99"

    def test_blank_task_id_falls_back(self, monkeypatch, worker_env):
        from tools import kanban_tools as kt
        monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: True)
        assert kt._default_task_id("") == worker_env
        assert kt._default_task_id("   ") == worker_env
        assert kt._default_task_id(None) == worker_env
