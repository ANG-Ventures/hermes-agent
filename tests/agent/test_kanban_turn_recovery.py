"""Tests for kanban worker in-place turn recovery and the shared exit policy.

Unit contracts first (retry authority, the live run/claim proof, the recovery
loop), then call-site behaviour, then the goal-mode veto as one table.

Under the unified gateway runtime a dispatcher-spawned worker no longer runs the
agent: ``hermes_cli.kanban_worker_client`` submits the claim to the profile owner,
and the owner runs the turns in ``gateway.session_kanban.run_worker_turns`` against
the bound frame's db/run/claim carrier. The call-site tests therefore drive that
real owner seam (real board, real claim, real lease proof) and read the outcome the
dispatcher books — ``worker_exit_code`` — plus the client's exit/summary half. The
exit mapping itself is ``hermes_cli.turn_exit.turn_exit_code`` (pinned row by row by
``tests/gateway/test_kanban_result_exit.py``); the in-process one-shot mapper keeps
its stripped worker predicate pinned here. The fork still launches workers as
``hermes chat -q``, so its CLI drivers keep their own section at the end.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli import HermesCLI

pytestmark = pytest.mark.usefixtures("execution_from_env")  # the tests play a worker by its variables

# Captured at import: a test may monkeypatch ``cli.HermesCLI`` with a double before reading it.
_REAL_START_PRELOADED_SKILLS = HermesCLI.start_preloaded_skills

from agent.kanban_turn_recovery import (
    DEFAULT_MAX_RECOVERY_ATTEMPTS,
    RECOVERY_DELAYS_SECONDS,
    STORAGE_BUSY_REASON,
    build_recovery_nudge,
    kanban_task_id,
    kanban_turn_recovery_enabled,
    max_recovery_attempts,
    recover_failed_kanban_turns,
    recovery_delay_seconds,
    should_recover_turn,
    worker_claim_is_live,
)
from hermes_cli.kanban_db import KANBAN_RATE_LIMIT_EXIT_CODE
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

KANBAN_ENV = (
    "HERMES_KANBAN_TASK",
    "HERMES_KANBAN_GOAL_MODE",
    "HERMES_KANBAN_TURN_RECOVERY",
    "HERMES_KANBAN_RUN_ID",
    "HERMES_KANBAN_CLAIM_LOCK",
    "HERMES_KANBAN_DB",
    "HERMES_KANBAN_BOARD",
)

#: Any "live" lease for these tests (2100-01-01 UTC).
_FAR_FUTURE_EXPIRY = 4_102_444_800


@pytest.fixture
def clear_kanban_env(monkeypatch):
    for var in KANBAN_ENV:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _failed(*, retryable: bool = True, reason: str = "timeout",
            error: str = "peer closed connection") -> dict:
    return {"failed": True, "failure_retryable": retryable, "failure_reason": reason,
            "error": error, "final_response": f"API call failed after 3 retries: {error}",
            "completed": False, "messages": []}


def _storage_busy() -> dict:
    """The 2026-10-26 00:31 shape (t_d9caaea3): another process held the state.db write lock past
    the patience, so the turn stopped as ``session_persistence_failed:locked``. The finalizer stamps
    no ``failure_retryable`` on this path; the cause alone is the retry authority."""
    return {"failed": True, "failure_reason": STORAGE_BUSY_REASON, "completed": False,
            "error": "session storage could not be written", "final_response": "", "messages": []}


def _success() -> dict:
    return {"failed": False, "completed": True, "final_response": "done", "messages": []}


def _interrupted() -> dict:
    """``agent/turn_interrupt_exit.py::abort_turn_on_interrupt`` already persisted and cleared
    the interrupt — re-entering the model would resurrect cancelled work."""
    return {**_failed(), "interrupted": True, "api_calls": 4}


def _settled() -> dict:
    """#87096: the bounded finalizer recorded a durable ``timed_out`` and released the
    claim while the result still reads ``completed=False`` — and here it ALSO carries a
    retryable failure stamp (the loop exhausted its provider retries, then hit the
    iteration cap). The settlement veto must win over the eligible-looking stamp."""
    return {**_failed(retryable=True), "turn_exit_reason": "max_iterations_reached(60/60)"}


def _partial() -> dict:
    """An outcome, not retry authority: truncation repair belongs in the conversation
    loop (#89289)."""
    return {"partial": True, "completed": False, "final_response": "cut off",
            "error": "truncated", "messages": []}


# ── enablement / budget ──────────────────────────────────────────────


def test_disabled_without_kanban_task(clear_kanban_env):
    assert kanban_task_id() is None
    assert kanban_turn_recovery_enabled() is False
    calls: list[str] = []
    attempts = recover_failed_kanban_turns(
        lambda nudge: calls.append(nudge), lambda: _failed(), sleep_fn=lambda s: None
    )
    assert attempts == 0
    assert calls == []


def test_env_zero_disables_and_blank_ids_are_not_workers(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "0")
    assert kanban_turn_recovery_enabled() is False
    assert should_recover_turn(_failed(), attempt=0) is False

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "   ")
    assert kanban_task_id() is None  # whitespace-only is NOT a worker, anywhere
    assert kanban_turn_recovery_enabled() is False
    clear_kanban_env.delenv("HERMES_KANBAN_TURN_RECOVERY", raising=False)
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "  t_probe  ")
    assert kanban_task_id() == "t_probe"  # padded ids are the same worker
    assert kanban_turn_recovery_enabled() is True


def test_max_attempts_parsing_and_clamp(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    assert max_recovery_attempts() == DEFAULT_MAX_RECOVERY_ATTEMPTS  # unset
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "2")
    assert max_recovery_attempts() == 2
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "99")
    assert max_recovery_attempts() == 10  # clamped
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "abc")
    assert max_recovery_attempts() == DEFAULT_MAX_RECOVERY_ATTEMPTS
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "false")
    assert max_recovery_attempts() == 0


def test_delay_schedule_repeats_last_entry():
    assert recovery_delay_seconds(9) == RECOVERY_DELAYS_SECONDS[-1]


# ── retry authority (the unit contract behind both drivers) ──────────


def test_retryable_failed_turn_is_eligible(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    assert should_recover_turn(_failed(reason="timeout"), attempt=0) is True
    assert should_recover_turn(_failed(reason="timeout"), attempt=2) is True  # budget 3
    assert should_recover_turn(_failed(reason="timeout"), attempt=3) is False


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(_failed(retryable=False, reason="auth"), id="not-retryable"),
        pytest.param(_success(), id="success"),
        pytest.param(None, id="nothing-settled"),
        pytest.param(_failed(reason="rate_limit"), id="quota-wall"),
        pytest.param(_failed(reason="billing"), id="billing-wall"),
        pytest.param(_failed(reason="upstream_rate_limit"), id="upstream-quota-wall"),
        pytest.param(_interrupted(), id="interrupt"),
        pytest.param(_settled(), id="terminal-settlement"),
        pytest.param(_partial(), id="unfinished-nonfailed"),
        pytest.param({"completed": False, "final_response": "x"}, id="completed-false"),
    ],
)
def test_should_recover_turn_refuses(result, clear_kanban_env):
    """Nothing but a retryable failed turn is retry authority. The aggregator's upstream
    429 is the same quota-class wall as a direct one — the dispatcher owns the cooldown."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    assert should_recover_turn(result, attempt=0) is False


def test_storage_busy_turn_is_eligible(clear_kanban_env):
    """A busy state.db is transient and the conversation is still in memory: retry in place."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    assert should_recover_turn(_storage_busy(), attempt=0) is True
    assert should_recover_turn(_storage_busy(), attempt=3) is False  # same budget as provider failures
    other = {**_storage_busy(), "failure_reason": "session_persistence_failed:disk"}
    assert should_recover_turn(other, attempt=0) is False  # a full disk is not a wait-and-retry


def test_storage_busy_nudge_names_the_cause(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    nudge = build_recovery_nudge(_storage_busy(), attempt=1, max_attempts=3)
    assert "session storage was busy" in nudge and "API call failed" not in nudge
    assert "Do NOT start over" in nudge and "kanban_complete" in nudge


# ── live run/claim proof (the adversarial boundaries) ────────────────


def _make_board(tmp_path, *, status="running", task_pid=None, run_id=1, lock="lk",
                run_ended=None, run_pid=None, task_expires=_FAR_FUTURE_EXPIRY,
                run_expires=_FAR_FUTURE_EXPIRY):
    """A synthetic board whose task carries a LIVE, unexpired task+run lease by default
    (current-main dispatcher shape: ``claim_task`` sets ``claim_expires`` on both rows
    and ``heartbeat_claim`` mirrors the extension)."""
    db = tmp_path / "kanban.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, worker_pid INTEGER,"
        " current_run_id INTEGER, claim_lock TEXT, claim_expires INTEGER);"
        "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, ended_at INTEGER,"
        " worker_pid INTEGER, claim_expires INTEGER);"
    )
    conn.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?)",
                 ("t_live", status, task_pid, run_id, lock, task_expires))
    if run_id is not None:
        conn.execute("INSERT INTO task_runs VALUES (?, ?, ?, ?)",
                     (run_id, run_ended, run_pid, run_expires))
    conn.commit()
    conn.close()
    return db


def _pin_carrier(monkeypatch, db, *, task="t_live", run_id="1", lock="lk"):
    """Pin the full dispatcher-spawn carrier: DB + run id + claim lock."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", task)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", run_id)
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", lock)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="owned-live"),
        pytest.param({"status": "ready"}, id="released-to-the-board"),
        pytest.param({"task_pid": 999_999_999}, id="other-process-owns-the-claim"),
        pytest.param({"run_ended": 12345}, id="run-already-closed"),
        pytest.param({"run_pid": 999_999_999}, id="run-handed-to-another-pid"),
        pytest.param({"run_id": None}, id="no-live-run-pointer"),
        pytest.param({"run_id": 2}, id="board-moved-to-another-run"),
        pytest.param({"lock": "other-lock"}, id="claim-lock-no-longer-ours"),
        pytest.param({"task_expires": 1}, id="task-lease-expired"),
        pytest.param({"run_expires": 1}, id="run-lease-expired"),
        pytest.param({"task_expires": None}, id="null-task-lease-is-not-unbounded"),
        pytest.param({"run_expires": None}, id="null-run-lease-is-not-unbounded"),
    ],
)
def test_claim_ownership_matrix(clear_kanban_env, tmp_path, overrides):
    """``worker_claim_is_live`` authorises model re-entry, so every broken coordinate must
    deny it — a NULL lease is not "unbounded", and the pinned carrier itself stays intact
    (the denial has to come from the board rows, not from a missing pin)."""
    board = {"task_pid": os.getpid(), "run_pid": os.getpid(), **overrides}
    db = _make_board(tmp_path, **board)
    _pin_carrier(clear_kanban_env, db)
    assert worker_claim_is_live() is (overrides == {})


def test_claim_check_fails_closed_without_a_board(clear_kanban_env, tmp_path):
    """No proof, no retry: a missing board must not authorise model re-entry."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_live")
    clear_kanban_env.setenv("HERMES_KANBAN_DB", str(tmp_path / "missing.db"))
    assert worker_claim_is_live() is False
    clear_kanban_env.delenv("HERMES_KANBAN_DB", raising=False)
    assert worker_claim_is_live() is False  # and no ambient fallback rescues it


def test_missing_pinned_carrier_fails_closed(clear_kanban_env, tmp_path):
    """Round-2 P1: the dispatcher pins DB + run id + claim lock at spawn. Any MISSING
    coordinate means there is no exact authority carrier to re-prove — the proof fails
    closed instead of widening to ambient board state or skipping comparisons."""
    db = _make_board(tmp_path)  # a live board with a live lease
    _pin_carrier(clear_kanban_env, db)
    assert worker_claim_is_live() is True  # sanity: the full carrier proves live

    for missing, value in (("HERMES_KANBAN_DB", str(db)), ("HERMES_KANBAN_RUN_ID", "1"),
                           ("HERMES_KANBAN_CLAIM_LOCK", "lk")):
        clear_kanban_env.delenv(missing, raising=False)
        assert worker_claim_is_live() is False, missing  # a missing pin denies
        clear_kanban_env.setenv(missing, value)


def test_missing_db_pin_never_resolves_an_ambient_board(tmp_path, monkeypatch):
    """Round-2 P1: the old code reconstructed the board from ``HERMES_KANBAN_BOARD`` /
    the default when the pin was absent — the proof could silently move to whatever board
    is ambient NOW. With the pin gone the canonical resolver must not be consulted at all,
    even when it would return a fully live board whose row matches this worker (built with
    the real board API, so this is not a strawman)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="ambient live task")
        assert kb.claim_task(conn, task_id, claimer="lk", ttl_seconds=3600) is not None
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_CLAIM_LOCK", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)

    import agent.kanban_turn_recovery as rec

    consulted: list = []
    real_resolve = kb.kanban_db_path

    def _spy(board=None):
        consulted.append(board)
        return real_resolve(board=board)

    monkeypatch.setattr(kb, "kanban_db_path", _spy)
    assert rec.worker_claim_is_live() is False
    assert consulted == []  # no ambient resolution was attempted


def test_lease_expired_during_the_backoff_blocks_model_reentry(
    clear_kanban_env, tmp_path, monkeypatch
):
    """Round-2 P1 (the reviewer's exact race): failure near TTL expiry → the pre-backoff
    proof passes → the 15/45/90s sleep crosses expiry → the post-backoff re-proof must FAIL
    on the unexpired-lease check even though status/run-id/lock/pid/ended_at are all
    unchanged. No model turn is made."""
    import agent.kanban_turn_recovery as rec

    db = _make_board(tmp_path, task_expires=1_600, run_expires=1_600)
    _pin_carrier(clear_kanban_env, db, run_id="1", lock="lk")
    clock = iter([1_000, 1_700])  # pre-backoff proof sees a live lease; the re-proof does not
    monkeypatch.setattr(rec, "_now", lambda: next(clock))
    turns: list[str] = []
    emitted: list[str] = []

    attempts = rec.recover_failed_kanban_turns(
        lambda nudge: turns.append(nudge), lambda: _failed(),
        sleep_fn=lambda s: None, emit=emitted.append,  # default claim_check: the real proof
    )
    assert attempts == 1
    assert turns == []  # the expired lease vetoed re-entry before the model call
    assert "no longer holds a live run/claim" in emitted[-1]


@pytest.mark.parametrize(
    "lost_during_persist",
    [
        pytest.param({"clock": 1_700}, id="lease-expired-while-persisting"),
        pytest.param({"status": "ready"}, id="reclaimed-while-persisting"),
        pytest.param({"run_ended": 12345}, id="settled-while-persisting"),
    ],
)
def test_claim_lost_during_the_pending_write_blocks_model_reentry(
    lost_during_persist, clear_kanban_env, tmp_path, monkeypatch
):
    """Prism P1 06234f7f93c4: the pending-transcript write can block on SQLite contention
    long enough for the run to expire, be reclaimed or be settled. A write that then
    SUCCEEDS must not carry the old worker into the model: ownership is re-proved after
    the persist step, on the real board proof."""
    import agent.kanban_turn_recovery as rec

    db = _make_board(tmp_path, task_pid=os.getpid(), run_pid=os.getpid(),
                     task_expires=1_600, run_expires=1_600)
    _pin_carrier(clear_kanban_env, db, run_id="1", lock="lk")
    now = {"t": 1_000}
    monkeypatch.setattr(rec, "_now", lambda: now["t"])
    turns: list[str] = []
    emitted: list[str] = []

    def persist_pending() -> bool:
        # The blocking write: while it waits, the board moves on without us.
        now["t"] = lost_during_persist.get("clock", now["t"])
        cols = {k: v for k, v in lost_during_persist.items() if k != "clock"}
        if cols:
            conn = sqlite3.connect(db)
            if "status" in cols:
                conn.execute("UPDATE tasks SET status = ?", (cols["status"],))
            if "run_ended" in cols:
                conn.execute("UPDATE task_runs SET ended_at = ?", (cols["run_ended"],))
            conn.commit()
            conn.close()
        return True  # the write eventually succeeded

    attempts = rec.recover_failed_kanban_turns(
        turns.append, lambda: _failed(), sleep_fn=lambda s: None, emit=emitted.append,
        persist_pending=persist_pending,  # default claim_check: the real proof
    )
    assert attempts == 1
    assert turns == []  # authority ended during the write: no model re-entry
    assert "no longer holds a live run/claim" in emitted[-1]


# ── the loop ─────────────────────────────────────────────────────────


def _loop_ok(result=None):
    return (lambda: True) if result is None else result


def test_recovery_loop_retries_until_success_and_reports(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    latest = {"r": _failed()}
    turns: list[str] = []
    delays: list[float] = []
    emitted: list[str] = []

    def turn_fn(nudge: str) -> None:
        turns.append(nudge)
        latest["r"] = _success()  # provider recovered

    attempts = recover_failed_kanban_turns(
        turn_fn, lambda: latest["r"], sleep_fn=delays.append, emit=emitted.append,
        claim_check=_loop_ok(),
    )
    assert attempts == 1
    assert delays == [15.0]
    assert "Do NOT start over" in turns[0]
    assert "t_probe" in turns[0]
    assert len(emitted) == 1
    assert "[kanban]" in emitted[0] and "attempt 1/3" in emitted[0]


def test_recovery_loop_bounded_when_result_never_changes(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    delays: list[float] = []
    attempts = recover_failed_kanban_turns(
        lambda nudge: None,
        lambda: _failed(),  # stuck result: must NOT loop forever
        sleep_fn=delays.append, emit=lambda m: None, claim_check=_loop_ok(),
    )
    assert attempts == DEFAULT_MAX_RECOVERY_ATTEMPTS
    assert delays == [15.0, 45.0, 90.0]


def test_recovery_loop_order_is_check_sleep_check_turn(clear_kanban_env):
    """Round-5 finding F1, both halves in one pass: the proof is taken BEFORE the backoff
    and re-taken immediately before model re-entry (check → sleep → check → turn), so a run
    lost during the 15/45/90s sleep stops the loop WITHOUT re-entering the model."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", "3")
    events: list[str] = []
    latest = {"r": _failed()}
    proofs = {"n": 0}

    def claim_check() -> bool:
        proofs["n"] += 1
        events.append("check")
        return proofs["n"] == 1  # first proof holds; the run is lost during the backoff

    def turn_fn(nudge: str) -> None:
        events.append("turn")  # a model entry: must NOT happen on the denied path
        latest["r"] = _success()

    attempts = recover_failed_kanban_turns(
        turn_fn, lambda: latest["r"], sleep_fn=lambda s: events.append("sleep"),
        emit=lambda m: None, claim_check=claim_check,
    )
    assert events == ["check", "sleep", "check"]  # the lost run vetoed re-entry
    assert attempts == 1  # the attempt was authorised …

    # …and with the proof intact, the happy path is the full check → sleep → check → turn.
    events.clear()
    latest["r"] = _failed()
    attempts = recover_failed_kanban_turns(
        turn_fn, lambda: latest["r"], sleep_fn=lambda s: events.append("sleep"),
        emit=lambda m: None, claim_check=lambda: (events.append("check"), True)[1],
    )
    assert attempts == 1
    assert events == ["check", "sleep", "check", "turn"]

    # With a persist step, the proof is re-taken after the (blocking) write, right before
    # the model: check → sleep → check → persist → check → turn.
    events.clear()
    latest["r"] = _failed()
    attempts = recover_failed_kanban_turns(
        turn_fn, lambda: latest["r"], sleep_fn=lambda s: events.append("sleep"),
        emit=lambda m: None, claim_check=lambda: (events.append("check"), True)[1],
        persist_pending=lambda: (events.append("persist"), True)[1],
    )
    assert attempts == 1
    assert events == ["check", "sleep", "check", "persist", "check", "turn"]


def test_nudge_terminal_contract(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
    nudge = build_recovery_nudge(_failed(error="peer closed connection"), attempt=1, max_attempts=3)
    assert "t_probe" in nudge
    assert "1/3" in nudge
    assert "kanban_complete" in nudge
    assert "kanban_block" in nudge
    assert "Do NOT start over" in nudge
    assert "peer closed connection" in nudge


# ── what this PR adds to the shared exit mapping ─────────────────────


def test_exit_mapping_composes_with_the_stripped_worker_predicate(monkeypatch):
    """``cli._single_query_exit_code`` is main's (its own contract test pins the mapping);
    this PR's contribution is that it asks ``kanban_task_id()`` whether this is a worker.
    Pin exactly that: surrounding whitespace must not decide worker-ness, or a
    bare-whitespace id would hand a quota wall the neutral 75."""
    from cli import _single_query_exit_code

    monkeypatch.setenv("HERMES_KANBAN_TASK", "   ")
    assert _single_query_exit_code(_failed(reason="rate_limit")) == 1
    monkeypatch.setenv("HERMES_KANBAN_TASK", "  t_probe  ")
    assert _single_query_exit_code(_failed(reason="rate_limit")) == KANBAN_RATE_LIMIT_EXIT_CODE


def test_explicit_blank_carrier_never_falls_back_to_the_env_pin(clear_kanban_env):
    """Owner-side workers pass the bound frame's task id explicitly; a blank explicit id is
    not a worker and must not be rescued by whatever ``HERMES_KANBAN_TASK`` the owner
    process happens to carry."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_foreign")
    assert should_recover_turn(_failed(), attempt=0, task_id="   ") is False
    assert should_recover_turn(_failed(), attempt=0, task_id="  t_bound  ") is True


# ── call-site behaviour: the owner-side worker seam ──────────────────


@pytest.fixture
def owner_worker(tmp_path, clear_kanban_env, monkeypatch):
    """Run the real owner-side worker turns for one claimed task on a real board.

    ``install(script, ...)`` claims a task, records this interpreter's ``worker_bound``
    event (what ``bind_worker_context`` writes), and returns ``(run, entered, context)``:
    ``run()`` executes ``session_kanban.run_worker_turns`` and returns the exit code the
    dispatcher books (``worker_exit_code``); ``entered`` records every model entry's user
    message. ``script`` is a list of settled turn results or a callable returning one.
    The owner process deliberately carries a FOREIGN env carrier: the proof must come
    from the frame, never from the owner's environment.
    """
    import agent.kanban_turn_recovery as rec
    from gateway import session_kanban
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key, value in (("HERMES_KANBAN_TASK", "t_foreign"), ("HERMES_KANBAN_DB", str(tmp_path / "nope.db")),
                       ("HERMES_KANBAN_RUN_ID", "999"), ("HERMES_KANBAN_CLAIM_LOCK", "foreign")):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    monkeypatch.setattr("agent.skill_commands.build_preloaded_skills_prompt", lambda *a, **k: ("", [], []))

    def install(script, *, goal_mode=False, expires=None, recovery=None):
        if recovery is not None:
            monkeypatch.setenv("HERMES_KANBAN_TURN_RECOVERY", str(recovery))
        kb.init_db()
        path = kb.kanban_db_path()
        with connect_closing(path) as conn:
            task_id = kb.create_task(conn, title="recover", assignee="coder")
            task = kb.claim_task(conn, task_id, claimer="private-host:owner")
            assert task is not None
            with kb.write_txn(conn):
                kb._append_event(conn, task_id, "worker_bound",
                                 {"pid": os.getpid(), "claim_lock": task.claim_lock}, run_id=task.current_run_id)
                if expires is not None:  # status/run/lock all still match: only the lease moves
                    conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (expires, task_id))
                    conn.execute("UPDATE task_runs SET claim_expires = ? WHERE id = ?",
                                 (expires, task.current_run_id))
        context = {"db": str(path), "task_id": task_id, "run_id": task.current_run_id,
                   "claim_lock": task.claim_lock, "skills": [], "context": "", "goal_mode": goal_mode,
                   "goal_text": "g", "goal_max_turns": 2}
        entered: list[str] = []
        seen = {"n": 0}

        class _Agent:
            session_id = "s1"

            def __init__(self):
                self._session_db = self

            def get_messages_as_conversation(self, _sid, **_kwargs):
                return [{"role": "user", "content": "from-store"}]

            def run_conversation(self, message, conversation_history=None, **_kwargs):
                entered.append(message)
                result = script() if callable(script) else script[seen["n"]]
                seen["n"] += 1
                return result

        frame = {"text": "work", "policy": {"kanban_json": json.dumps(context)}}

        def run() -> int:
            session_kanban.run_worker_turns(_Agent(), frame, [])
            return session_kanban.worker_exit_code(path, context)

        return run, entered, context

    return install


def test_recovers_in_place(owner_worker):
    run, entered, context = owner_worker([_failed(), _success()], recovery=2)

    assert run() == 0  # settled successfully
    assert len(entered) == 2  # the failed turn, then the recovery turn
    assert "Do NOT start over" in entered[1]
    assert context["task_id"] in entered[1] and "t_foreign" not in entered[1]


def test_budget_exhausted_stops_and_releases(owner_worker):
    """Bounded, then released: the loop stops at the cap, and the exhausted transient wall
    still reaches the dispatcher as the neutral code."""
    run, entered, _ = owner_worker(_failed, recovery=1)  # never recovers

    assert run() == KANBAN_RATE_LIMIT_EXIT_CODE
    assert len(entered) == 2  # original + one recovery attempt


@pytest.mark.parametrize(
    ("script", "code"),
    [
        pytest.param([None], 1, id="nothing-settled"),
        pytest.param([_partial()], 1, id="denial-unfinished-turn"),
        pytest.param([_failed(reason="rate_limit")], KANBAN_RATE_LIMIT_EXIT_CODE, id="quota-wall"),
        pytest.param([_failed(reason="billing")], KANBAN_RATE_LIMIT_EXIT_CODE, id="billing-wall"),
        pytest.param([_failed(reason="upstream_rate_limit")], KANBAN_RATE_LIMIT_EXIT_CODE,
                     id="upstream-quota-wall"),
    ],
)
def test_single_turn_route_outcomes(script, code, owner_worker):
    """Every row takes exactly ONE model turn, so what is under test is what the worker does
    AFTER that turn: the neutral release for a quota wall (#48000-class boundary, including
    the aggregator's upstream 429) versus an honest 1 for a turn that is not retry authority
    (partial / nothing-settled) rather than a silent rc=0."""
    run, entered, _ = owner_worker(list(script))

    assert run() == code
    assert len(entered) == 1


def test_non_worker_frame_is_never_recovered(clear_kanban_env, monkeypatch):
    """A turn whose frame carries no kanban claim is not a worker, even inside an owner
    process whose environment names a task: one model entry, result returned untouched."""
    from gateway import session_kanban

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_foreign")
    entered: list[str] = []
    failed = _failed()

    class _Agent:
        def run_conversation(self, message, conversation_history=None):
            entered.append(message)
            return failed

    frame = {"text": "hello", "policy": {}}
    assert session_kanban.run_worker_turns(_Agent(), frame, []) is failed
    assert entered == ["hello"]


def test_claim_denial_stops_before_model_reentry(owner_worker, caplog):
    """A worker whose run/claim proof fails (lease lapsed, not yet reaped) gets no recovery
    nudge, says so, and still leaves the dispatcher its neutral release."""
    import logging

    run, entered, _ = owner_worker([_failed()], expires=1)
    with caplog.at_level(logging.WARNING, logger="agent.kanban_turn_recovery"):
        assert run() == KANBAN_RATE_LIMIT_EXIT_CODE
    assert len(entered) == 1
    assert "no longer holds a live run/claim" in caplog.text


def test_worker_client_reports_the_owner_exit_and_reply(owner_worker, monkeypatch, capsys):
    """The dispatcher-spawned process is the client half: it exits with the code the owner
    booked for this exact attempt, ends its log with the attempt's reply, and writes the
    exit trailer the dead-worker sweep reads — so an exhausted wall still releases as 75."""
    import asyncio
    from contextlib import asynccontextmanager

    from hermes_cli import gateway_client, kanban_worker_client
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

    run, _entered, context = owner_worker(_failed, recovery=1)
    assert run() == KANBAN_RATE_LIMIT_EXIT_CODE
    submitted = []

    class _Owner:
        events: asyncio.Queue = asyncio.Queue()

        async def rpc(self, method, **params):
            submitted.append(method)
            assert method == "kanban.run" and params["task_id"] == context["task_id"]
            return {"session_id": "s1", "receipt": {"status": "terminal", "admission_id": "a1"}}

    @asynccontextmanager
    async def _connect():
        yield _Owner()

    monkeypatch.setattr(gateway_client, "connect_gateway", _connect)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    for key, value in (("HERMES_KANBAN_BOARD", "default"), ("HERMES_KANBAN_TASK", context["task_id"]),
                       ("HERMES_KANBAN_RUN_ID", str(context["run_id"])),
                       ("HERMES_KANBAN_CLAIM_LOCK", context["claim_lock"]),
                       ("HERMES_KANBAN_DB", context["db"])):
        monkeypatch.setenv(key, value)
    capsys.readouterr()

    assert kanban_worker_client.main() == KANBAN_RATE_LIMIT_EXIT_CODE
    out, err = capsys.readouterr()
    assert submitted == ["kanban.run"]  # the client never re-enters the model itself
    assert "API call failed" in out
    assert f"{KANBAN_WORKER_EXIT_TRAILER}{KANBAN_RATE_LIMIT_EXIT_CODE}" in err


@pytest.mark.asyncio
async def test_non_worker_one_shot_prints_its_exit_summary(capsys):
    """Smoke pin kept from the pre-gateway file: a plain failed ``chat -q`` run exits 1 after
    printing the turn's text and its stderr ``session_id`` summary, and takes exactly one
    admission — recovery is never a client-side resubmit."""
    import asyncio

    from hermes_cli.gateway_chat_view import GatewayChatView

    submitted = []

    class _Owner:
        events: asyncio.Queue = asyncio.Queue()

        async def rpc(self, method, **params):
            submitted.append(method)
            self.events.put_nowait({"method": "event", "params": {
                "type": "message.complete", "session_id": "stored", "admission_id": "mine",
                "payload": {"text": "API call failed after 3 retries", "outcome": "failed"}}})
            return {"admission_id": "mine"}

    view = GatewayChatView(_Owner(), {"stored_session_id": "stored"}, quiet=True)
    assert await asyncio.wait_for(view.run("hello", oneshot=True), 2) == 1
    out, err = capsys.readouterr()
    # One admission, never a resubmit; the settled-result read (prompt.receipt) is read-only.
    assert submitted.count("prompt.submit") == 1 and set(submitted) <= {"prompt.submit", "prompt.receipt"}
    assert "API call failed" in out and "session_id: stored" in err


# ── goal mode: a refused recovery stops ALL model entry (one table) ──


def _goal_cases():
    """One row per way model entry can be refused while goal mode is ON:
    ``(id, setup, script, expected exit code, expected model entries)``. Each row carries
    its own setup, because the refusal reason IS the setup."""
    neutral = KANBAN_RATE_LIMIT_EXIT_CODE
    return [
        pytest.param("recovery-denied", {"expires": 1}, _failed, neutral, 1),
        pytest.param("lease-expired-during-backoff", {"expires": 1_600, "clock": (1_000, 1_700)},
                     _failed, neutral, 1),
        pytest.param("quota-wall-billing", {}, lambda: _failed(reason="billing"), neutral, 1),
        pytest.param("quota-wall-upstream", {}, lambda: _failed(reason="upstream_rate_limit"),
                     neutral, 1),
        pytest.param("interrupt", {}, _interrupted, 130, 1),
        pytest.param("terminal-settlement", {}, _settled, neutral, 1),
        pytest.param("budget-exhausted", {"recovery": 1}, _failed, neutral, 2),
        pytest.param("unfinished-nonfailed", {}, _partial, 1, 1),
    ]


@pytest.fixture
def goal_spy(monkeypatch):
    """Spy on the goal continuation loop the owner-side worker enters. The loop is
    pre-existing (its status check sees only run identity, not the claim lease); the
    invariant under test is the call-site veto."""
    calls: list = []
    monkeypatch.setattr("hermes_cli.goals.run_kanban_goal_loop", lambda **kw: calls.append(kw))
    return calls


@pytest.mark.parametrize(("case_id", "setup", "script", "code", "entries"), _goal_cases())
def test_goal_mode_does_not_continue(case_id, setup, script, code, entries, owner_worker, goal_spy,
                                     monkeypatch):
    """With goal mode ON, every refusal path reaches the honest exit without a judge-driven
    continuation: the goal loop's own status check sees only run identity, not the claim
    lease, so continuing would re-enter the model under an authority this worker can no
    longer prove."""
    import agent.kanban_turn_recovery as rec

    run, entered, _ = owner_worker(script, goal_mode=True, expires=setup.get("expires"),
                                   recovery=setup.get("recovery"))
    if setup.get("clock"):
        clock = iter(setup["clock"])  # pre-backoff proof live; the re-proof is not
        monkeypatch.setattr(rec, "_now", lambda: next(clock))

    assert run() == code
    assert len(entered) == entries
    assert goal_spy == []  # no continuation after a refused recovery


def test_goal_mode_continues_after_a_successful_authorized_recovery(owner_worker, goal_spy):
    """Positive control: a settled, authorized recovery still continues in goal mode — the
    veto must not swallow the happy path — and the judge receives the RECOVERED response,
    not the initial provider error."""
    run, entered, _ = owner_worker([_failed(), _success()], goal_mode=True, recovery=2)

    assert run() == 0
    assert len(entered) == 2
    assert [call["first_response"] for call in goal_spy] == ["done"]


# ── call-site behaviour: the CLI worker route ────────────────────────
# The fork's dispatcher still launches ``hermes -p <profile> chat -q`` itself (pool placement, browser
# lease and capability modes travel in that process's env), so the one-shot CLI drivers stay a live
# recovery call site beside the owner-side seam above.

DRIVERS = ("chat", "quiet")


def _worker_env(monkeypatch, *, task="t_probe", goal_mode=False, recovery=None):
    """The environment a dispatcher-spawned worker sees (goal mode is its flag)."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", task)
    monkeypatch.delenv("HERMES_KANBAN_GOAL_MODE", raising=False)
    if goal_mode:
        monkeypatch.setenv("HERMES_KANBAN_GOAL_MODE", "1")
    if recovery is not None:
        monkeypatch.setenv("HERMES_KANBAN_TURN_RECOVERY", str(recovery))


@pytest.fixture
def cli_harness(monkeypatch):
    """Drive the real ``cli.main`` on either one-shot route through one fake CLI.

    ``script`` is the sequence of settled turn results — or a callable returning one on
    every call. Returns ``(cli_mod, entered, ui)``, where ``entered`` records the user
    message of every model entry, so a test can prove how many turns were taken and what
    the recovery nudge carried, and ``ui`` records non-turn route marks (the exit summary).
    """

    def _install(driver, script):
        import cli as cli_mod

        entered: list[str] = []
        ui: list[str] = []
        seen = {"n": 0}

        class _Feed:
            """Superset of both routes' surfaces: ``chat -q`` drives ``chat()``, the quiet
            route drives ``agent.run_conversation``."""

            def __init__(self, **_kwargs):
                self.console = SimpleNamespace(print=lambda *a, **k: None)
                self.provider = "test-provider"
                self.model = "test-model"
                self.session_id = "single-query-session"
                self.conversation_history = []
                self._active_agent_route_signature = "same-route"
                self.agent = SimpleNamespace(
                    session_id="single-query-session", platform="cli", quiet_mode=False,
                    suppress_status_output=False, stream_delta_callback=object(),
                    tool_gen_callback=object(), run_conversation=self._run_conversation,
                )

            def _next(self):
                result = script() if callable(script) else script[seen["n"]]
                seen["n"] += 1
                return result

            def _run_conversation(self, *, user_message, conversation_history):
                entered.append(user_message)
                return self._next()

            def chat(self, query, images=None):
                entered.append(query)
                result = self._next()
                self._last_turn_result = result
                # Mirror production: chat() returns the settled turn's rendered response —
                # for a failed turn that IS the provider error text.
                return result.get("final_response", "") if isinstance(result, dict) else ""

            # route plumbing
            # The real (idempotent) preload start: a no-op here, no preload thread was built.
            start_preloaded_skills = _REAL_START_PRELOADED_SKILLS

            def _claim_active_session(self, surface, *, stderr=False):
                return True

            def _ensure_runtime_credentials(self):
                return True

            def _resolve_turn_agent_config(self, effective_query):
                return {"signature": "same-route", "model": None, "runtime": None,
                        "request_overrides": None}

            def _init_agent(self, **kwargs):
                return True

            def _show_security_advisories(self):
                pass

            def _print_exit_summary(self, clear_screen=True):
                ui.append("summary")

        monkeypatch.setattr(cli_mod, "HermesCLI", _Feed)
        monkeypatch.setattr(cli_mod.atexit, "register", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_finalize_single_query", lambda fake_cli: None)
        monkeypatch.setattr(cli_mod, "_collect_query_images", lambda q, img: (q, []))
        monkeypatch.setattr(cli_mod, "_collect_kanban_task_images", lambda imgs: [])
        return cli_mod, entered, ui

    return _install


def _drive(cli_mod, driver) -> int:
    """Run one one-shot query on ``driver`` and return the exit code it raised."""
    kwargs: dict = {"query": "hello", "toolsets": "terminal"}
    if driver == "chat":
        kwargs.update(quiet=False, oneshot=True)
    else:
        kwargs.update(quiet=True)
    with pytest.raises(SystemExit) as exc_info:
        cli_mod.main(**kwargs)
    return exc_info.value.code


@pytest.fixture
def live_claim(monkeypatch):
    """The board proof is a separate contract (unit-tested above); the call-site tests run
    against a worker that owns its run unless the test overrides it."""
    import agent.kanban_turn_recovery as rec

    monkeypatch.setattr(rec, "worker_claim_is_live", lambda: True)
    return rec


@pytest.fixture
def cli_goal_spy(monkeypatch):
    """Spy on BOTH goal continuation loops at the cli-module seam. The loops are
    pre-existing (their status check sees only run identity, not the claim lease); the
    invariant under test is the call-site veto this PR adds."""
    import cli as cli_mod

    calls: list = []
    monkeypatch.setattr(cli_mod, "_run_kanban_goal_loop_q",
                        lambda c, resp: calls.append((resp, "quiet")))
    monkeypatch.setattr(cli_mod, "_run_kanban_goal_loop_chat",
                        lambda c, resp: calls.append((resp, "chat")))
    return calls


@pytest.mark.parametrize("driver", DRIVERS)
def test_cli_recovers_in_place(driver, cli_harness, live_claim, monkeypatch):
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch, recovery=2)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    cli_mod, entered, ui = cli_harness(driver, [_failed(), _success()])

    assert _drive(cli_mod, driver) == 0  # settled successfully
    assert len(entered) == 2  # the failed turn, then the recovery turn
    assert "Do NOT start over" in entered[1]
    assert "t_probe" in entered[1]


@pytest.mark.parametrize("driver", DRIVERS)
def test_cli_budget_exhausted_stops_and_releases(driver, cli_harness, live_claim, monkeypatch):
    """Bounded, then released: the loop stops at the cap, and the exhausted transient wall
    still reaches the dispatcher as the neutral code."""
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch, recovery=1)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    cli_mod, entered, ui = cli_harness(driver, _failed)  # never recovers

    assert _drive(cli_mod, driver) == KANBAN_RATE_LIMIT_EXIT_CODE
    assert len(entered) == 2  # original + one recovery attempt


@pytest.mark.parametrize("driver", DRIVERS)
def test_storage_busy_turn_recovers_in_place_instead_of_exiting_1(driver, cli_harness, live_claim,
                                                                   monkeypatch):
    """t_d9caaea3: two workers exited rc=1 ("crashed") at 00:31 because a turn stopped on a busy
    state.db. The worker now backs off and retries the same session."""
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    cli_mod, entered, ui = cli_harness(driver, [_storage_busy(), _success()])

    assert _drive(cli_mod, driver) == 0
    assert len(entered) == 2
    assert "session storage was busy" in entered[1]


def _single_turn_cases():
    """One row per single-turn outcome on either route: ``(env, script, exit code)``. Every
    row takes exactly ONE model turn, so what is under test is what the route does AFTER
    that turn: the neutral release for a quota wall (#48000-class boundary, including the
    aggregator's upstream 429) versus an honest 1 for a turn that is not retry authority
    (partial / nothing-settled) or for a run that is not a worker at all."""
    neutral = KANBAN_RATE_LIMIT_EXIT_CODE
    return [
        pytest.param({}, [None], 1, id="nothing-settled"),
        pytest.param({}, [_partial()], 1, id="denial-unfinished-turn"),
        pytest.param({}, [_failed(reason="rate_limit")], neutral, id="quota-wall"),
        pytest.param({}, [_failed(reason="billing")], neutral, id="billing-wall"),
        pytest.param({}, [_failed(reason="upstream_rate_limit")], neutral,
                     id="upstream-quota-wall"),
        pytest.param({"task": "   "}, [_failed(reason="rate_limit")], 1,
                     id="blank-task-id-is-not-a-worker"),
        pytest.param({"task": None}, [_failed()], 1, id="non-worker-failed"),
        pytest.param({"task": None}, [None], 1, id="non-worker-unsettled"),
    ]


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize(("env", "script", "code"), _single_turn_cases())
def test_cli_single_turn_route_outcomes(driver, env, script, code, cli_harness, live_claim,
                                    monkeypatch):
    """One representative end-to-end denial per driver, plus the quota-wall release and the
    non-worker rows. An unfinished, non-failed turn is not retry authority (the unit table
    above pins interrupt / terminal settlement / partial as well), so exactly one model turn
    is taken and the exit is the honest code rather than a silent rc=0; ``task=None`` means
    no worker env at all, and a blank id is not a worker either (its wall is NOT
    neutralized into 75 — raw env truthiness would)."""
    if "task" in env:
        if env["task"] is None:
            monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
            monkeypatch.delenv("HERMES_KANBAN_GOAL_MODE", raising=False)
        else:
            _worker_env(monkeypatch, task=env["task"])
    else:
        _worker_env(monkeypatch)
    cli_mod, entered, ui = cli_harness(driver, list(script))

    assert _drive(cli_mod, driver) == code
    assert len(entered) == 1


@pytest.mark.parametrize("driver", DRIVERS)
def test_cli_claim_denial_stops_before_model_reentry(driver, cli_harness, capsys, monkeypatch):
    """A worker whose run/claim proof fails gets no recovery nudge, says so, and still
    leaves the dispatcher its neutral release."""
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch)
    monkeypatch.setattr(rec, "worker_claim_is_live", lambda: False)
    cli_mod, entered, ui = cli_harness(driver, [_failed()])

    assert _drive(cli_mod, driver) == KANBAN_RATE_LIMIT_EXIT_CODE
    assert len(entered) == 1
    assert "no longer holds a live run/claim" in capsys.readouterr().err


def test_non_quiet_route_prints_its_exit_summary(cli_harness, live_claim, monkeypatch):
    """Smoke pin kept from the pre-trim file: a plain (non-worker) failed `chat -q` run still
    prints its exit summary before exiting 1 — the non-quiet tail exits unconditionally, so
    the summary has to be printed on the way out."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    cli_mod, entered, ui = cli_harness("chat", [_failed()])

    assert _drive(cli_mod, "chat") == 1
    assert entered == ["hello"]  # no recovery outside a worker
    assert "summary" in ui


def _cli_goal_cases():
    """One row per way model entry can be refused while goal mode is ON:
    ``(id, env setup, script, expected exit code, expected model entries)``. Each row
    carries its own setup, because the refusal reason IS the setup."""
    neutral = KANBAN_RATE_LIMIT_EXIT_CODE
    return [
        pytest.param("recovery-denied", {"live": False}, _failed, neutral, 1),
        pytest.param("lease-expired-during-backoff", {"lease_expiry": True}, _failed, neutral, 1),
        pytest.param("quota-wall-billing", {}, lambda: _failed(reason="billing"), neutral, 1),
        pytest.param("quota-wall-upstream", {}, lambda: _failed(reason="upstream_rate_limit"),
                     neutral, 1),
        pytest.param("interrupt", {}, _interrupted, 130, 1),
        pytest.param("terminal-settlement", {}, _settled, neutral, 1),
        pytest.param("budget-exhausted", {"recovery": 1}, _failed, neutral, 2),
        pytest.param("unfinished-nonfailed", {}, _partial, 1, 1),
    ]


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize(("case_id", "setup", "script", "code", "entries"), _cli_goal_cases())
def test_cli_goal_mode_does_not_continue(
    case_id, setup, script, code, entries, driver, clear_kanban_env, tmp_path, monkeypatch,
    cli_harness, cli_goal_spy,
):
    """With goal mode ON, every refusal path reaches the shared exit without a judge-driven
    continuation: the goal loop's own status check sees only run identity, not the claim
    lease, so continuing would re-enter the model under an authority this process can no
    longer prove."""
    import agent.kanban_turn_recovery as rec

    clear_kanban_env.setenv("HERMES_KANBAN_GOAL_MODE", "1")
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    if setup.get("lease_expiry"):
        db = _make_board(tmp_path, task_expires=1_600, run_expires=1_600)
        _pin_carrier(clear_kanban_env, db, run_id="1", lock="lk")
        clock = iter([1_000, 1_700])  # pre-backoff proof live; the re-proof is not
        monkeypatch.setattr(rec, "_now", lambda: next(clock))
    else:
        clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_probe")
        monkeypatch.setattr(rec, "worker_claim_is_live", lambda: setup.get("live", True))
    if setup.get("recovery") is not None:
        clear_kanban_env.setenv("HERMES_KANBAN_TURN_RECOVERY", str(setup["recovery"]))

    cli_mod, entered, ui = cli_harness(driver, script)

    assert _drive(cli_mod, driver) == code
    assert len(entered) == entries
    assert cli_goal_spy == []  # no continuation after a refused recovery


@pytest.mark.parametrize("driver", DRIVERS)
def test_cli_goal_mode_continues_after_a_successful_authorized_recovery(
    driver, cli_harness, live_claim, cli_goal_spy, monkeypatch,
):
    """Positive control on both drivers: a settled, authorized recovery still continues in
    goal mode — the veto must not swallow the happy path — and the judge receives the
    RECOVERED response, not the initial provider error (re-review P2: the recovery
    callback's return value carries through)."""
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch, goal_mode=True, recovery=2)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    cli_mod, entered, ui = cli_harness(driver, [_failed(), _success()])

    assert _drive(cli_mod, driver) == 0
    assert len(entered) == 2
    assert cli_goal_spy == [("done", driver)]


def _real_flush_agent(tmp_path, sid="S-rec"):
    """A real store behind the real flush: the durability contract is the store's."""
    from run_agent import AIAgent

    db = storage_handle(tmp_path)
    seed_session(db, sid, "cli")
    agent = SimpleNamespace(
        _session_db=db, persistence=db, _session_db_created=True, _persist_disabled=False, session_id=sid,
        _session_persist_lock=None, _flushed_db_message_ids=set(), _flushed_db_message_session_id=None,
        _last_flushed_db_idx=0, _persist_user_message_idx=None, _persist_user_message_override=None,
        _persist_user_message_timestamp=None, _pending_cli_user_message=None,
    )
    agent._ensure_db_session = lambda: None
    agent._flush_messages_to_session_db = AIAgent._flush_messages_to_session_db.__get__(agent, AIAgent)
    agent._flush_messages_to_session_db_unlocked = (
        AIAgent._flush_messages_to_session_db_unlocked.__get__(agent, AIAgent))
    return agent, db


def _lock_writes(db):
    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    db.messages.append_batch = _locked


def _storage_busy_turn(agent, db, prior):
    """The original turn: its flush hits a held write lock, so its new rows stay unsaved."""
    turn = [*prior, {"role": "user", "content": "accepted input"},
            {"role": "assistant", "content": "partial answer"}]
    real_write = db.messages.append_batch
    _lock_writes(db)
    try:
        assert agent._flush_messages_to_session_db(turn, prior) is False
    finally:
        db.messages.append_batch = real_write
    return {**_storage_busy(), "messages": turn}


def _contents(db, sid="S-rec"):
    return [m.get("content") for m in transcript_rows(db, sid)]


@pytest.mark.parametrize("wire_persist", [True, False], ids=["persisted", "unwired-base-shape"])
def test_recovery_writes_the_failed_turns_unsaved_rows(wire_persist, clear_kanban_env, tmp_path,
                                                       monkeypatch):
    """The recovery turn gets the failed turn's messages as ``conversation_history``, and the
    flush stamps unmarked history rows durable WITHOUT writing them. The pending rows must
    reach state.db first. ``unwired-base-shape`` is the #2317 loop (no persist step): the rows
    are lost for good, which pins the bug the persist step closes."""
    from agent.kanban_turn_recovery import persist_pending_transcript

    _worker_env(monkeypatch, recovery=1)
    agent, db = _real_flush_agent(tmp_path)
    result = _storage_busy_turn(agent, db, prior=[])
    assert _contents(db) == []  # nothing landed on the busy turn

    def _recovery_turn(nudge):
        history = result["messages"]  # exactly what both drivers hand the next turn
        live = [*history, {"role": "user", "content": nudge}, {"role": "assistant", "content": "done"}]
        assert agent._flush_messages_to_session_db(live, history) is True

    recover_failed_kanban_turns(
        _recovery_turn, lambda: result, sleep_fn=lambda _s: None, claim_check=lambda: True,
        persist_pending=(lambda: persist_pending_transcript(agent, result["messages"], []))
        if wire_persist else None,
    )

    rows = _contents(db)
    if wire_persist:
        assert rows[:2] == ["accepted input", "partial answer"]
        assert len(rows) == 4 and rows[3] == "done"  # every row exactly once
    else:
        assert "accepted input" not in rows and rows[-1] == "done"


def test_recovery_does_not_reenter_when_the_pending_write_fails(clear_kanban_env, tmp_path,
                                                                monkeypatch):
    """Still locked: the turn is not run on history that would be stamped durable unsaved."""
    from agent.kanban_turn_recovery import persist_pending_transcript

    _worker_env(monkeypatch, recovery=2)
    agent, db = _real_flush_agent(tmp_path)
    result = _storage_busy_turn(agent, db, prior=[])
    _lock_writes(db)
    entered: list = []

    attempts = recover_failed_kanban_turns(
        entered.append, lambda: result, sleep_fn=lambda _s: None, claim_check=lambda: True,
        persist_pending=lambda: persist_pending_transcript(agent, result["messages"], []),
    )

    assert entered == [] and attempts == 2  # budget spent, model never re-entered


def test_pending_write_keeps_the_original_history_boundary(clear_kanban_env, tmp_path):
    """Rows the first turn was given as history are not written a second time."""
    from agent.kanban_turn_recovery import persist_pending_transcript

    agent, db = _real_flush_agent(tmp_path)
    prior = [{"role": "user", "content": "old q"}, {"role": "assistant", "content": "old a"}]
    seed_messages(db, "S-rec", *prior)
    result = _storage_busy_turn(agent, db, prior=prior)

    assert persist_pending_transcript(agent, result["messages"], prior) is True
    assert _contents(db) == ["old q", "old a", "accepted input", "partial answer"]


@pytest.mark.parametrize("driver", DRIVERS)
def test_drivers_persist_the_failed_turns_messages_before_reentry(driver, cli_harness, live_claim,
                                                                  monkeypatch):
    """Both drivers wire the persist step with the messages the next turn receives."""
    import agent.kanban_turn_recovery as rec

    _worker_env(monkeypatch, recovery=1)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    pending = [{"role": "user", "content": "accepted input"}]
    calls: list = []
    monkeypatch.setattr(rec, "persist_pending_transcript",
                        lambda agent, messages, history: calls.append((messages, history)) or True)
    busy = {**_storage_busy(), "messages": pending}
    cli_mod, entered, ui = cli_harness(driver, [busy, _success()])
    if driver == "chat":
        # chat() syncs the failed turn's messages onto cli.conversation_history, as production does.
        orig_init = cli_mod.HermesCLI.__init__

        def _init(self, **kw):
            orig_init(self, **kw)
            orig_chat = self.chat

            def _chat(query, images=None):
                resp = orig_chat(query, images)
                self.conversation_history = self._last_turn_result.get("messages") or []
                return resp

            self.chat = _chat

        monkeypatch.setattr(cli_mod.HermesCLI, "__init__", _init)

    assert _drive(cli_mod, driver) == 0
    assert len(entered) == 2
    assert calls and calls[0][0] == pending and calls[0][1] == []
