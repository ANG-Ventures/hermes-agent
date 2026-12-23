"""The /background foreground wait on a late child is bounded (Prism 3620a12a4d78, t_51f9a00f).

``_join_late_result`` waited on ``handle.done`` with no timeout. A late thread that exited without
publishing (a child turn raising ``SystemExit`` past the late thread's ``except Exception``) left
the gateway /background reply waiting forever. Now the late thread catches ``BaseException`` and
always publishes (and still tears the child down), and the join waits at most the child's wall
ceiling plus a margin, then returns an honest "result not published" entry.

No stopwatch races: a child is held on an Event until the wait has reported TIMED_OUT_RUNNING,
and join bounds are checked against the handle's absolute ``join_deadline``.
"""
from __future__ import annotations

import threading
import time

import pytest

from tests.tools.test_delegate_late_completion import (  # noqa: F401 (fixtures)
    _Agent,
    _Pool,
    _clean_registry,
    _late_results,
    _registered,
    _wait_until,
    fleet_home,
)

_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "integer"}},
    "required": ["answer"],
}


def _join_in_thread(entry, timeout):
    """Run the join off-thread; return (late entry or None, monotonic time it returned)."""
    from agent.subagents import spawn as delegate_tool

    out = {}

    def _run():
        out["late"] = delegate_tool._join_late_result(entry)
        out["at"] = time.monotonic()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    return out.get("late"), out.get("at")


def _handle(entry):
    from agent.subagents import spawn as delegate_tool

    with delegate_tool._late_results_lock:
        return delegate_tool._late_handles[entry["late_result_id"]]


def test_child_raising_systemexit_after_its_budget_is_published(fleet_home, monkeypatch):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: 0.3)
    # Wall far past the test's work: only the join bound is under test here.
    monkeypatch.setattr(delegate_tool, "_get_child_max_wall_seconds", lambda _t: 60.0)
    monkeypatch.setattr(delegate_tool, "_LATE_JOIN_MARGIN_SECONDS", 1.0)
    release = threading.Event()

    def _exit_late(self):
        release.wait(30)  # held until the wait has reported timed_out_running
        raise SystemExit(3)

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-sysexit", parent=parent, api_calls=2, behavior=_exit_late)
    child._delegate_join_late = True  # the /background (join_late) shape
    try:
        entry = delegate_tool._run_single_child(0, "exit goal", child, parent)
        assert entry["status"] == delegate_tool.TIMED_OUT_RUNNING
        handle = _handle(entry)
    finally:
        release.set()

    late, at = _join_in_thread(entry, timeout=30.0)
    assert late is not None, "join never returned"
    assert at <= handle.join_deadline, "join waited past its deadline for a published result"
    assert late["status"] == "error"
    assert "SystemExit" in late["error"]
    assert late["subagent_id"] == "sa-0-sysexit"


def test_join_returns_an_unpublished_note_at_the_bound(fleet_home):
    from agent.subagents import spawn as delegate_tool

    handle = delegate_tool._LateCompletion("late-sa-never-0001", absorbed=True)
    handle.join_deadline = time.monotonic() + 0.5  # never set done: a thread that died silently
    with delegate_tool._late_results_lock:
        delegate_tool._late_handles[handle.late_result_id] = handle
    entry = {
        "task_index": 4,
        "status": delegate_tool.TIMED_OUT_RUNNING,
        "subagent_id": "sa-never",
        "late_result_id": handle.late_result_id,
    }

    late, at = _join_in_thread(entry, timeout=30.0)
    assert late is not None, "join never returned"
    assert at >= handle.join_deadline, "join gave up before its deadline"
    assert late["status"] == "error"
    assert late["exit_reason"] == "late_result_unpublished"
    assert "not published" in late["error"]
    assert late["task_index"] == 4 and late["late_result_id"] == handle.late_result_id
    with delegate_tool._late_results_lock:
        assert handle.late_result_id not in delegate_tool._late_handles


def test_join_deadline_past_timeout_max_waits_in_chunks(fleet_home):
    """A huge join_deadline must not raise OverflowError out of Event.wait (Prism 6e129f6f63b4)."""
    from agent.subagents import spawn as delegate_tool

    handle = delegate_tool._LateCompletion("late-sa-huge-0001", absorbed=True)
    handle.join_deadline = time.monotonic() + threading.TIMEOUT_MAX * 10
    with delegate_tool._late_results_lock:
        delegate_tool._late_handles[handle.late_result_id] = handle
    entry = {
        "task_index": 1,
        "status": delegate_tool.TIMED_OUT_RUNNING,
        "subagent_id": "sa-huge",
        "late_result_id": handle.late_result_id,
    }
    errors = []

    def _run():
        try:
            out["late"] = delegate_tool._join_late_result(entry)
        except BaseException as exc:  # the overflow this guards against
            errors.append(exc)

    out = {}
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    time.sleep(0.2)
    handle.entry = {"task_index": 1, "status": "completed", "summary": "ok"}
    handle.done.set()
    t.join(10)
    assert errors == []
    assert out["late"]["status"] == "completed"


@pytest.mark.parametrize("val", ["inf", "nan", float("inf"), "1e400"])
def test_non_finite_child_max_wall_seconds_uses_the_default(monkeypatch, val):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {"child_max_wall_seconds": val})
    default = max(60.0, delegate_tool._CHILD_TIMEOUT_FLOOR_S) * delegate_tool.DEFAULT_CHILD_MAX_WALL_MULTIPLIER
    assert delegate_tool._get_child_max_wall_seconds(60.0) == default


def test_systemexit_in_the_correction_turn_tears_the_child_down(fleet_home, monkeypatch):
    """Prism 7973505ed1fa: the fallback must release the lease and close through the door."""
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: 0.3)
    monkeypatch.setattr(delegate_tool, "_get_child_max_wall_seconds", lambda _t: 60.0)
    release = threading.Event()
    closed = threading.Event()

    def _answers(self):
        if len(self.calls) == 1:
            release.wait(30)  # held until the wait has reported timed_out_running
            return {"final_response": "not json", "completed": True, "api_calls": 3}
        raise SystemExit(4)  # the schema-correction turn

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-corrsx", parent=parent, api_calls=2, behavior=_answers)
    child._delegate_output_schema = _SCHEMA
    child._delegate_join_late = True
    child.close = closed.set
    pool = _Pool()
    child._credential_pool = pool
    try:
        entry = delegate_tool._run_single_child(0, "corr goal", child, parent)
        assert entry["status"] == delegate_tool.TIMED_OUT_RUNNING
        assert pool.released == []
    finally:
        release.set()

    late, _ = _join_in_thread(entry, timeout=30.0)
    assert late is not None, "join never returned"
    assert late["status"] == "error" and "SystemExit" in late["error"]
    assert late["summary"] == "not json", "the first answer must survive (Prism 9c8dcc5d6723)"
    assert len(child.calls) == 2
    assert _wait_until(lambda: pool.released == ["cred-1"], timeout=10.0), (
        f"credential lease not released after SystemExit: {pool.released}"
    )
    assert not _registered("sa-0-corrsx")
    assert _wait_until(closed.is_set, timeout=10.0), "child never closed through the teardown door"


def test_systemexit_in_the_correction_turn_keeps_the_accepted_steer(fleet_home, monkeypatch):
    """Prism 2138d65fa1cf: a steer accepted before the fallback is reported as missed_steer."""
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: 0.3)
    monkeypatch.setattr(delegate_tool, "_get_child_max_wall_seconds", lambda _t: 60.0)
    release = threading.Event()
    in_correction = threading.Event()
    end_correction = threading.Event()

    def _answers(self):
        if len(self.calls) == 1:
            release.wait(30)  # held until the wait has reported timed_out_running
            return {"final_response": "not json", "completed": True, "api_calls": 3}
        in_correction.set()
        end_correction.wait(30)  # held until the steer is accepted
        raise SystemExit(4)

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-corrst", parent=parent, api_calls=2, behavior=_answers)
    child._delegate_output_schema = _SCHEMA
    child._delegate_join_late = True
    try:
        entry = delegate_tool._run_single_child(0, "corr goal", child, parent)
        assert entry["status"] == delegate_tool.TIMED_OUT_RUNNING
        release.set()
        assert in_correction.wait(30), "correction turn never started"
        assert delegate_tool.steer_subagent("sa-0-corrst", "use the alternate input") is True
    finally:
        release.set()
        end_correction.set()

    late, _ = _join_in_thread(entry, timeout=30.0)
    assert late is not None, "join never returned"
    assert late["status"] == "error" and "SystemExit" in late["error"]
    assert late["missed_steer"] == "use the alternate input"
    assert late["summary"].startswith("not json")
    assert "use the alternate input" in late["summary"]
    assert _wait_until(lambda: _late_results(parent))
    (listed,) = _late_results(parent)
    assert listed["missed_steer"] == "use the alternate input"
