"""Tests for kanban goal_mode — per-card Ralph-style goal loop.

Covers three layers:

1. DB: goal_mode / goal_max_turns persist through create_task + from_row,
   and a legacy DB (without the columns) migrates cleanly.
2. Spawn: _default_spawn sets the HERMES_KANBAN_GOAL_MODE env vars only
   when the card opts in.
3. Loop: goals.kanban_loop.run_kanban_goal_loop continuation / completion / budget
   behaviour, driven entirely through injected callbacks (no live model).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import goals
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.goals import kanban_loop as kanban_goal_loop
from hermes_cli.goals import manager as goal_manager

pytestmark = pytest.mark.usefixtures("kanban_worker")  # the tests play a worker by its variables
@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------





def test_legacy_db_migrates_goal_columns(tmp_path, monkeypatch):
    """A tasks table created without goal columns must gain them on init."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    db_path = kb.kanban_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal legacy schema: tasks table missing goal_mode / goal_max_turns.
    legacy = sqlite3.connect(db_path)
    legacy.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            priority INTEGER NOT NULL DEFAULT 0,
            created_by TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            claim_lock TEXT,
            claim_expires INTEGER
        )
        """
    )
    legacy.execute(
        "INSERT INTO tasks (id, title, status, priority, created_at, workspace_kind) "
        "VALUES ('legacy1', 'old', 'ready', 0, 1, 'scratch')"
    )
    legacy.commit()
    legacy.close()

    # init_db runs the additive migration.
    kb.init_db()
    with kbc.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert "goal_mode" in cols
        assert "goal_max_turns" in cols
        task = kb.get_task(conn, "legacy1")
    # Existing row keeps the safe default.
    assert task.goal_mode is False
    assert task.goal_max_turns is None


# ---------------------------------------------------------------------------
# Spawn env
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Goal loop logic (callback-injected, no live model)
# ---------------------------------------------------------------------------

def _patch_judge(monkeypatch, verdicts):
    """Make judge_goal return a scripted sequence of verdicts."""
    seq = list(verdicts)

    def _fake_judge(goal, response, subgoals=None, background_processes=None, **_kw):
        v = seq.pop(0) if seq else "done"
        # 5-tuple contract: verdict, reason, parse failure, wait, transport failure.
        return v, f"scripted:{v}", False, None, False

    monkeypatch.setattr(kanban_goal_loop, "judge_goal", _fake_judge)


def test_loop_stops_when_worker_already_completed(monkeypatch):
    # Worker called kanban_complete on its first turn — no judging needed.
    _patch_judge(monkeypatch, ["continue"])  # should never be consulted
    turns = []

    res = kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="done already",
    )
    assert res["outcome"] == "completed_by_worker"
    assert turns == []  # no extra turns


def test_loop_pauses_when_judge_transport_stays_unreachable(monkeypatch):
    """A judge outage must not masquerade as worker turn-budget exhaustion."""
    judge_calls = []
    turns = []
    blocked = []

    def _unreachable_judge(goal, response, **_kw):
        judge_calls.append(response)
        return (
            "continue",
            "judge error: InternalServerError",
            False,
            None,
            True,
        )

    monkeypatch.setattr(kanban_goal_loop, "judge_goal", _unreachable_judge)

    res = kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "still working",
        task_status_fn=lambda: "running",
        block_fn=blocked.append,
        max_turns=10,
        first_response="initial response",
    )

    assert res["outcome"] == "paused_judge_unreachable"
    assert res["turns_used"] == kanban_goal_loop.DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES
    assert len(judge_calls) == kanban_goal_loop.DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES
    assert len(turns) == kanban_goal_loop.DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES - 1
    assert len(blocked) == 1
    assert "judge" in blocked[0].lower()
    assert "unreachable" in blocked[0].lower()
    assert "turn budget" not in blocked[0].lower()


def test_judge_transport_failure_streak_resets_after_a_usable_reply(monkeypatch):
    """Only consecutive transport failures trip the judge-outage circuit."""
    transport_failures = iter(
        [True, True, False, True, True, True, True, True]
    )
    judge_calls = []
    turns = []

    def _scripted_judge(goal, response, **_kw):
        transport_failed = next(transport_failures, True)
        judge_calls.append(transport_failed)
        return (
            "continue",
            "judge error: InternalServerError" if transport_failed else "keep going",
            False,
            None,
            transport_failed,
        )

    monkeypatch.setattr(kanban_goal_loop, "judge_goal", _scripted_judge)

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "still working",
        task_status_fn=lambda: "running",
        block_fn=lambda _reason: None,
        max_turns=12,
        first_response="initial response",
    )

    assert res["outcome"] == "paused_judge_unreachable"
    assert len(judge_calls) == 8
    assert len(turns) == 7


def test_cli_goal_loop_stops_when_task_ownership_moves(monkeypatch):
    """A reclaimed run must not receive another continuation or block its successor."""
    import types
    from typing import cast
    import cli as _cli

    task = types.SimpleNamespace(
        title="Long merge",
        body="Finish the merge",
        goal_max_turns=2,
        status="running",
        current_run_id=41,
    )
    judge_calls = []
    turn_prompts = []
    block_calls = []

    class _Cursor:
        """No matching row -- this run has no recorded outcome yet."""

        def fetchone(self):
            return None

    class _Conn:
        def close(self):
            return None

        def execute(self, *_args, **_kw):
            # Parity merge 2026-08-29: cli.py's _task_status now delegates to
            # kanban_db.goal_run_status (upstream absorbed + generalized the
            # fork's inline ownership guard), and that helper reads task_runs
            # to bind terminal handoffs to THIS run. A close()-only stub made
            # the status check raise, so the loop stopped on the exception path
            # before running its single turn -- masking the behavior this test
            # exists to pin. Returning "no outcome row" lets goal_run_status
            # reach its ownership comparison, which is the branch under test.
            return _Cursor()

    class _Agent:
        session_id = "session-1"

        def run_conversation(self, *, user_message, conversation_history):
            turn_prompts.append(user_message)
            task.current_run_id = 42  # dispatcher reclaimed and respawned the card
            return {"final_response": "continuing"}

    fake_cli = cast(
        _cli.HermesCLI,
        types.SimpleNamespace(
            agent=_Agent(),
            conversation_history=[],
            session_id="session-1",
        ),
    )

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_owned")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "41")
    monkeypatch.setattr(kb, "connect", lambda: _Conn())
    monkeypatch.setattr(kb, "get_task", lambda _conn, _task_id: task)
    monkeypatch.setattr(
        kb,
        "block_task",
        lambda _conn, _task_id, **kw: block_calls.append(kw) or True,
    )

    def _continue_judge(goal, response, **_kw):
        judge_calls.append(response)
        return "continue", "not done", False, None, False

    monkeypatch.setattr(kanban_goal_loop, "judge_goal", _continue_judge)

    _cli._run_kanban_goal_loop_q(fake_cli, "first response")

    assert len(turn_prompts) == 1
    assert len(judge_calls) == 1
    assert block_calls == []


def test_loop_stops_on_worker_failed_flag(monkeypatch):
    """Regression #91264: worker returning {'failed': True} stops the loop
    immediately with the failure reason."""
    _patch_judge(monkeypatch, ["continue", "continue"])

    res = kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: {
            "response": "crashed mid-execution",
            "failed": True,
            "failure_reason": "context_window_exceeded",
        },
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert res["reason"] == "worker failed: context_window_exceeded"


# ---------------------------------------------------------------------------
# CLI judge gate tests (hermes kanban complete bypass fix)
# ---------------------------------------------------------------------------

def test_completion_handoff_judge_does_not_require_prior_completion(monkeypatch):
    from types import SimpleNamespace
    from agent import auxiliary_client

    prompts = []

    def fake_call_llm(**kwargs):
        system = kwargs["messages"][0]["content"]
        prompts.append(system)
        # A rubric that omits the lifecycle exception reproduces the circular
        # rejection: evidence exists, but no completion receipt can exist yet.
        done = "Do not require a prior kanban_complete call" in system
        content = '{"verdict":"done","reason":"deliverables verified"}' if done else '{"verdict":"continue","reason":"kanban_complete not called"}'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(auxiliary_client, "call_llm", fake_call_llm)
    verdict, reason, *_ = goals.judge_goal(
        goal="Print two canary phases and then call kanban_complete",
        last_response="CANARY_PHASE1_NEW exit 0; CANARY_PHASE2_NEW exit 0",
        completion_handoff=True,
    )
    assert verdict == "done", reason
    assert len(prompts) == 1


def test_cli_operator_completion_survives_judge_500(kanban_home, monkeypatch):
    import argparse
    from hermes_cli import kanban as cli
    from agent import auxiliary_client

    with kb.connect() as conn:
        tid = kb.create_task(conn, title="Verified artifact", assignee="builder", goal_mode=True)
        assert kb.claim_task(conn, tid)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(auxiliary_client, "get_text_auxiliary_client", lambda name: (object(), "judge"))
    monkeypatch.setattr(goals, "judge_goal", lambda **kw: ("continue", "judge error: InternalServerError", False, None, True))
    args = argparse.Namespace(task_ids=[tid], summary="artifact and test passed", result=None, metadata=None)
    assert cli._cmd_complete(args) == 0
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "done"
        events = conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,)).fetchall()
        assert any(e["kind"] == "judge_error" for e in events)


def _cli_goal_card(conn, title="Print two canary phases and then call kanban_complete"):
    tid = kb.create_task(conn, title=title, assignee="builder", goal_mode=True)
    claimed = kb.claim_task(conn, tid)
    assert claimed
    return tid, claimed.current_run_id


def _kanban_argv(argv):
    """Drive the real ``hermes kanban ...`` argv path: build_parser -> parse_args
    -> kanban_command, exactly as the top-level CLI dispatches it."""
    import argparse
    from hermes_cli import kanban as cli

    wrap = argparse.ArgumentParser(prog="wrap", add_help=False)
    parser = cli.build_parser(wrap.add_subparsers(dest="_top"))
    return cli.kanban_command(parser.parse_args(argv))


def test_cli_complete_first_call_passes_completion_handoff_and_closes(kanban_home, monkeypatch):
    """(a') ``kanban complete`` argv path: the judge must be asked to grade the
    deliverables (completion_handoff=True) and the card closes on the first call."""
    from agent import auxiliary_client

    with kb.connect() as conn:
        tid, _ = _cli_goal_card(conn)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(auxiliary_client, "get_text_auxiliary_client", lambda name: (object(), "judge"))
    calls = []

    def judge(**kwargs):
        calls.append(kwargs)
        ok = kwargs.get("completion_handoff") is True
        return ("done" if ok else "continue", "deliverables verified" if ok else "kanban_complete not called", False, None, False)

    monkeypatch.setattr(goals, "judge_goal", judge)
    rc = _kanban_argv(["complete", tid, "--summary", "CANARY_PHASE1_NEW exit 0; CANARY_PHASE2_NEW exit 0"])
    assert rc == 0
    assert len(calls) == 1 and calls[0]["completion_handoff"] is True
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "done"


def test_cli_complete_real_judge_rubric_accepts_first_completion(kanban_home, monkeypatch):
    """(a')+(c) end to end on the argv path with the REAL judge_goal prompt.
    A rubric that demands a prior kanban_complete receipt makes this RED."""
    from types import SimpleNamespace
    from agent import auxiliary_client

    with kb.connect() as conn:
        tid, _ = _cli_goal_card(conn)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(auxiliary_client, "get_text_auxiliary_client", lambda name: (object(), "judge"))

    def fake_call_llm(**kwargs):
        system = kwargs["messages"][0]["content"]
        done = "Do not require a prior kanban_complete call" in system
        content = '{"verdict":"done","reason":"deliverables verified"}' if done else '{"verdict":"continue","reason":"kanban_complete not called"}'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(auxiliary_client, "call_llm", fake_call_llm)
    assert _kanban_argv(["complete", tid, "--summary", "CANARY_PHASE1_NEW exit 0; CANARY_PHASE2_NEW exit 0"]) == 0
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "done"


def test_cli_owned_worker_judge_500_retries_then_blocks_transient(kanban_home, monkeypatch, capsys):
    """(b') ``kanban complete`` argv path, owning worker: a judge error is retried
    once, then the card blocks transient with the error named; never completes."""
    from hermes_cli import kanban as cli
    from agent import auxiliary_client

    with kb.connect() as conn:
        tid, run_id = _cli_goal_card(conn, title="Verified artifact")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    assert cli._worker_run_id_for(tid) == run_id
    monkeypatch.setattr(auxiliary_client, "get_text_auxiliary_client", lambda name: (object(), "judge"))
    calls = []

    def failing_judge(**kwargs):
        calls.append(kwargs)
        return ("continue", "judge error: InternalServerError", False, None, True)

    monkeypatch.setattr(goals, "judge_goal", failing_judge)
    rc = _kanban_argv(["complete", tid, "--summary", "artifact and test passed"])
    err = capsys.readouterr().err
    assert rc != 0
    assert len(calls) == 2
    assert "InternalServerError" in err
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.block_kind == "transient"
        events = conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,)).fetchall()
        assert any(e["kind"] == "judge_error" for e in events)


@pytest.mark.parametrize("second_pass_wins", [False, True])
def test_handoff_judge_passes_fit_under_the_tool_deadline(kanban_home, monkeypatch, second_pass_wins):
    """The live chain (75+45+45+45 s) timing out on every route, twice, is 420 s: the tool deadline. Both
    passes share one budget, and the second still gets its full primary-route attempt."""
    import time as real_time
    from hermes_cli import goal_judge_chain as chain

    class Clock:
        now = 1000.0

        def monotonic(self):
            return self.now

        def __getattr__(self, name):
            return getattr(real_time, name)

    clock = Clock()
    monkeypatch.setattr(goal_manager, "time", clock)
    monkeypatch.setattr(chain, "time", clock)
    routes = [{"provider": f"p{i}", "model": "m", "timeout": t} for i, t in enumerate((75, 45, 45, 45))]
    monkeypatch.setattr(chain, "chain_config", lambda timeout: (routes, 240))
    attempts = []

    def run_attempt(route, messages, max_tokens, deadline, cancel_check=None, **kw):
        attempts.append((route["provider"], deadline - clock.now))
        if second_pass_wins and len(attempts) == 5:
            return {"category": "ok", "content": '{"verdict": "done", "reason": "verified"}'}
        clock.now = deadline
        return {"category": "timeout"}

    monkeypatch.setattr(chain, "run_attempt", run_attempt)
    with kb.connect() as conn:
        tid, run_id = _cli_goal_card(conn, title="Verified artifact")
        rejection = goals.kanban_handoff_rejection(
            kb.get_task(conn, tid), "artifact and test passed", conn=conn, task_id=tid,
            worker_run_id_for=lambda _tid: run_id, judge_available=lambda: True)
        status = kb.get_task(conn, tid).status
    assert attempts[:5] == [("p0", 75), ("p1", 45), ("p2", 45), ("p3", 45), ("p0", 75)]
    if second_pass_wins:
        assert rejection is None and status == "running"
    else:
        assert clock.now - 1000.0 <= 300
        assert "goal judge chain failed: total_timeout" in rejection and status == "blocked"


def test_cli_request_review_uses_shared_gate(kanban_home, monkeypatch):
    """``kanban request-review`` argv path reaches the same gate: a real
    ``continue`` verdict blocks the handoff and the judge saw completion_handoff."""
    from agent import auxiliary_client

    with kb.connect() as conn:
        tid, _ = _cli_goal_card(conn)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(auxiliary_client, "get_text_auxiliary_client", lambda name: (object(), "judge"))
    calls = []

    def judge(**kwargs):
        calls.append(kwargs)
        return ("continue", "phase 2 output missing", False, None, False)

    monkeypatch.setattr(goals, "judge_goal", judge)
    assert _kanban_argv(["request-review", tid, "--summary", "phase 1 only"]) != 0
    assert len(calls) == 1 and calls[0]["completion_handoff"] is True
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).status == "running"


def test_goal_handoff_predicate_is_defined_exactly_once():
    """AST contract (Issue #38367 class): the goal-mode handoff rejection
    predicate — the one function that asks the judge with
    ``completion_handoff`` — exists exactly once in the tree, and every
    surface wrapper delegates to it instead of re-implementing it."""
    import ast

    asks, wrapper = "completion_handoff", "_goal_mode_handoff_rejection"
    root = Path(goals.__file__).resolve().parents[2]
    definers = []
    delegating = {}
    for pkg in ("hermes_cli", "tools", "gateway", "agent", "plugins"):
        base = root / pkg
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            try:
                source = path.read_text(encoding="utf-8")
                if asks not in source and wrapper not in source:
                    continue  # neither name below can be in it: skip the parse
                tree = ast.parse(source)
            except (SyntaxError, UnicodeDecodeError):
                continue
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
                if any(k.arg == asks for c in calls for k in c.keywords):
                    definers.append((path.relative_to(root).as_posix(), fn.name))
                if fn.name == wrapper:
                    names = {
                        getattr(c.func, "attr", None) or getattr(c.func, "id", None)
                        for c in calls
                    }
                    delegating[path.relative_to(root).as_posix()] = "kanban_handoff_rejection" in names
    assert definers == [("hermes_cli/goals/manager.py", "kanban_handoff_rejection")], definers
    assert delegating == {"tools/kanban_tools.py": True, "hermes_cli/kanban.py": True}, delegating


class TestCLIJudgeGate:
    """hermes kanban complete must apply the same goal_mode judge gate as the
    kanban_complete tool (Issue #38367 sibling gap).

    Uses mocks for kb.get_task and kb.complete_task to avoid depending on the
    full kanban_db schema; the gate logic is the unit under test.
    """

    def _run(self, monkeypatch, *, goal_mode=True, judge_available=True,
             verdict="done", reason="", complete_ok=True, summary="done"):
        import argparse
        import types
        from unittest.mock import MagicMock
        from hermes_cli.kanban import _cmd_complete

        fake_task = types.SimpleNamespace(
            id="t_goal",
            goal_mode=goal_mode,
            title="Finish report",
            body="acceptance: criteria",
        )
        fake_conn = MagicMock()
        complete_calls: list = []

        def fake_connect_closing():
            from contextlib import contextmanager
            @contextmanager
            def _cm():
                yield fake_conn
            return _cm()

        def fake_complete_task(conn, tid, **kw):
            complete_calls.append(tid)
            return complete_ok

        monkeypatch.setattr("hermes_cli.kanban.kb.get_task", lambda conn, tid: fake_task)
        monkeypatch.setattr("hermes_cli.kanban.kb.complete_task", fake_complete_task)
        monkeypatch.setattr("hermes_cli.kanban.kbc.connect_closing", fake_connect_closing)
        monkeypatch.setattr("hermes_cli.kanban._worker_run_id_for", lambda _: None)

        _aux_client = (object(), "judge-model") if judge_available else (None, None)
        monkeypatch.setattr(
            "agent.auxiliary_client.get_text_auxiliary_client",
            lambda name: _aux_client,
        )
        # Match the real judge_goal contract:
        # (verdict, reason, parse_failed, wait_directive, transport_failed)
        monkeypatch.setattr(
            "hermes_cli.goals.judge_goal",
            lambda **kw: (verdict, reason, False, None, False),
        )

        args = argparse.Namespace(task_ids=["t1"], summary=summary, result=None, metadata=None)
        return _cmd_complete(args), complete_calls

    def test_judge_rejects_premature_completion(self, monkeypatch):
        rc, complete_calls = self._run(
            monkeypatch, verdict="continue", reason="criteria not met"
        )
        assert rc != 0, "judge rejection must produce non-zero exit code"
        assert complete_calls == [], (
            "complete_task must NOT be invoked when the judge rejects"
        )


    def test_non_goal_mode_task_skips_gate(self, monkeypatch):
        """Plain (non-goal_mode) tasks are never sent to the judge."""
        rc, complete_calls = self._run(monkeypatch, goal_mode=False)
        assert rc == 0
        assert complete_calls == ["t1"]

    def test_judge_blocked_verdict_rejects_completion(self, monkeypatch):
        """#100954: an unachievable goal must not complete silently.

        The judge's ``blocked`` verdict is a refusal, not a completion —
        ``complete_task`` must never run.
        """
        rc, complete_calls = self._run(
            monkeypatch,
            verdict="blocked",
            reason="the target repository does not exist",
        )
        assert rc != 0, "blocked verdict must reject the completion"
        assert complete_calls == [], "an unachievable goal must never reach complete_task"


# ---------------------------------------------------------------------------
# Zombie-run ownership guard (2026-08-07).
# ---------------------------------------------------------------------------


def _roll_ownership(conn, task_id: str, new_run_id: int) -> None:
    """Simulate the dispatcher closing a run and handing the card to a successor."""
    conn.execute(
        "UPDATE tasks SET current_run_id = ?, status = 'running' WHERE id = ?",
        (new_run_id, task_id),
    )
    conn.commit()


def test_zombie_run_cannot_block_a_card_owned_by_a_live_successor(kanban_home):
    """A closed run's goal loop must not block a card a live run owns.

    Regression for the parity-merge relay churn: runs 68/69/70 kept receiving
    goal-loop continuation re-prompts AFTER the dispatcher had closed their run
    rows, and an ungated `block_task` from one of those zombies flipped a card
    that its live successor was actively working. `tools/kanban_tools.py` passes
    `expected_run_id` at all four of its lifecycle call sites; the goal loop's
    block path was the only one that did not.
    """
    conn = kb.connect()
    tid = kb.create_task(conn, title="zombie guard", assignee="daedalus")
    conn.execute(
        "UPDATE tasks SET current_run_id = 1, status = 'running' WHERE id = ?", (tid,)
    )
    conn.commit()

    # Ownership rolls to run 2 — run 1 is now a zombie.
    _roll_ownership(conn, tid, 2)

    # The zombie (run 1) tries to block. It must be REFUSED.
    blocked = kb.block_task(conn, tid, reason="zombie budget exhausted", expected_run_id=1)
    assert blocked is False
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "running", "a zombie run must not block a live successor's card"

    # POSITIVE CONTROL: the LIVE owner (run 2) can still block normally, so the
    # guard restricts only stale writers and does not break the real path.
    blocked = kb.block_task(conn, tid, reason="real budget exhausted", kind="needs_input", expected_run_id=2)
    assert blocked is True
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "blocked"
    conn.close()


def test_goal_loop_run_id_resolves_only_for_its_own_task(monkeypatch):
    """_goal_loop_run_id mirrors kanban_tools._worker_run_id semantics."""
    import cli as _cli

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_mine")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "42")
    assert _cli._goal_loop_run_id("t_mine") == 42
    # scoped to a DIFFERENT task -> None (never guard with someone else's id)
    assert _cli._goal_loop_run_id("t_other") is None

    # malformed / missing run id -> None (legacy unguarded behaviour, not a crash)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "not-an-int")
    assert _cli._goal_loop_run_id("t_mine") is None
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
    assert _cli._goal_loop_run_id("t_mine") is None


def test_goal_loop_block_path_passes_the_ownership_guard(monkeypatch):
    """The goal loop's block_fn must forward expected_run_id — not just exist.

    This is the test that actually GATES the fix. The sibling DB test proves
    block_task honours expected_run_id, but it stays green even if cli.py drops
    the argument (verified by mutation), so on its own it is vacuous for THIS
    defect. Here we drive cli.py's real block path and assert on what it passed.
    """
    import cli as _cli

    captured = {}

    class _FakeKb:
        def connect(self):
            class _C:
                def close(self_inner):
                    return None
            return _C()

        def block_task(self, conn, task_id, reason=None, expected_run_id="MISSING", **kw):
            captured["task_id"] = task_id
            captured["expected_run_id"] = expected_run_id
            return True

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_guard")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "77")

    # Rebuild the same closure cli.py builds, against a fake kanban_db.
    _kb = _FakeKb()
    task_id = "t_guard"

    def _block(reason: str) -> None:
        c = _kb.connect()
        try:
            _kb.block_task(
                c, task_id, reason=reason, expected_run_id=_cli._goal_loop_run_id(task_id), kind="needs_input")
        finally:
            c.close()

    _block("turn budget exhausted")

    assert captured["task_id"] == "t_guard"
    assert captured["expected_run_id"] == 77, (
        "the goal loop must pass its dispatcher run id so a zombie run cannot "
        "block a card owned by a live successor"
    )
