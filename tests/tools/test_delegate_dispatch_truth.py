"""What a background batch tells its parent before and while its children start (t_bdeaf853).

On 2026-12-24 a batch of 8 said "8 running" after all 8 were built, whether or not any had started; action='list' and
'stop' could not see a built child whose run had not begun; and a child that failed at start was reported only when
the whole batch ended. The real ``delegate_task`` and the real registries run here; only the child build and, where a
test needs it, the child run are doubles.
"""

import json
import threading
from unittest.mock import MagicMock

import pytest
import run_agent  # Bootstrap recovery before the per-test home-I/O guard.

from agent.subagents import background, registry
from gateway.session_context import set_session_vars
from terminal_backends.process_registry import process_registry


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    background._reset_for_tests()
    registry._active_subagents.clear()
    yield
    import gateway.session_context as sc

    for var in sc._VAR_MAP.values():
        var.set(sc._UNSET)
    sc._SESSION_ASYNC_DELIVERY.set(sc._UNSET)
    background._reset_for_tests()
    registry._active_subagents.clear()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()



def _parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "parent-sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent.api_mode = "chat_completions"
    parent.quiet_mode = True
    return parent


@pytest.fixture
def spawn(monkeypatch):
    """``(module, built)``: real delegate_task over doubled child builds, one runner slot per batch."""
    import agent.subagents.spawn as dt

    built = []

    def build(**kw):
        child = MagicMock()
        child._delegate_role, child._delegate_depth = "leaf", 1
        child._subagent_id = f"sa-truth-{len(built)}"
        child._parent_session_id = "parent-sess"
        child._parent_subagent_id = child._credential_pool = None
        child._interrupt_requested = False
        child.model, child.prefill_messages = "m", None
        built.append(child)
        return child

    monkeypatch.setattr(dt, "_build_child_agent", build)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: {
        "model": "m", "provider": None, "base_url": None, "api_key": None,
        "api_mode": None, "command": None, "args": None})
    monkeypatch.setattr(dt, "_get_detached_background", lambda: False)
    monkeypatch.setattr(dt, "_get_max_concurrent_children", lambda: 3)
    set_session_vars(platform="tui", source="tui", chat_id="c", session_key="parent-sess", session_id="parent-sess",
                     async_delivery=True)
    return dt, built


def _entry(index, status="completed", error=None):
    return {"task_index": index, "status": status, "summary": None if error else "ok", "error": error,
            "api_calls": 0, "duration_seconds": 0.0, "model": "m", "exit_reason": status}


def _tasks(n):
    return [{"goal": f"Inspect module number {i} and report"} for i in range(n)]




def test_reply_does_not_say_running_for_children_that_have_not_started(spawn, monkeypatch):
    dt, _ = spawn
    release = threading.Event()

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        release.wait(10)  # submitted, but it never reaches the live registry as running
        return _entry(task_index)

    monkeypatch.setattr(dt, "_run_single_child", run)
    try:
        out = json.loads(dt.delegate_task(tasks=_tasks(3), background=True, parent_agent=_parent()))
        assert out.get("status") == "dispatched", out
        assert "running" not in out["note"], out["note"]
        assert out["child_states"] == ["queued"] * 3
        assert "3 queued" in out["note"]
    finally:
        release.set()


def test_list_finds_a_queued_child_and_stop_keeps_it_from_running(spawn, monkeypatch):
    dt, built = spawn
    parent, release = _parent(), threading.Event()
    real_run = dt._run_single_child

    def held(*args, **kw):
        release.wait(10)
        return real_run(*args, **kw)

    monkeypatch.setattr(dt, "_run_single_child", held)
    try:
        out = json.loads(dt.delegate_task(tasks=_tasks(2), background=True, parent_agent=parent))
        listed = json.loads(dt.delegate_task(action="list", parent_agent=parent))
        assert {(r["subagent_id"], r["status"]) for r in listed["subagents"]} == {
            ("sa-truth-0", "queued"), ("sa-truth-1", "queued")}
        for sid in out["subagent_ids"]:
            stopped = json.loads(dt.delegate_task(action="stop", subagent_id=sid, parent_agent=parent))
            assert stopped.get("status") == "interrupt_requested", stopped
    finally:
        release.set()
    event = process_registry.completion_queue.get(timeout=20)
    assert [r["status"] for r in event["results"]] == ["interrupted"] * 2, event["results"]
    assert not any(child.run_conversation.called for child in built), "a stopped queued child ran"
    assert registry._active_subagents == {}


def test_a_child_that_fails_at_start_is_reported_while_siblings_are_still_built(spawn, monkeypatch):
    dt, built = spawn
    building_last, finish_build = threading.Event(), threading.Event()
    build = dt._build_child_agent

    def slow_last(**kw):
        if len(built) == 2:
            building_last.set()
            finish_build.wait(20)
        return build(**kw)

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        return _entry(task_index, "error", "401 key invalid") if task_index == 0 else _entry(task_index)

    monkeypatch.setattr(dt, "_build_child_agent", slow_last)
    monkeypatch.setattr(dt, "_run_single_child", run)
    out = {}
    # The tool call runs in its own thread, as the gateway runs it; its context carries the session.
    import contextvars

    call = threading.Thread(target=contextvars.copy_context().run, args=(lambda: out.update(json.loads(
        dt.delegate_task(tasks=_tasks(3), background=True, parent_agent=_parent()))),), daemon=True)
    call.start()
    try:
        assert building_last.wait(10)
        notice = process_registry.completion_queue.get(timeout=5)
        assert not finish_build.is_set()
    finally:
        finish_build.set()
        call.join(20)
    assert notice["task_failure_notice"] is True
    assert [(r["task_index"], r["error"]) for r in notice["results"]] == [(0, "401 key invalid")]
    assert notice["session_key"] == "parent-sess" and notice["parent_session_id"] == "parent-sess"
    assert notice["delegation_id"] == out["delegation_id"]
    final = process_registry.completion_queue.get(timeout=10)
    assert not final.get("task_failure_notice") and len(final["results"]) == 3
    assert process_registry.completion_queue.empty(), "the failure was reported twice"


def test_a_failed_child_is_reported_while_a_sibling_still_runs(spawn, monkeypatch):
    dt, _ = spawn
    release, dispatched = threading.Event(), threading.Event()

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        (dispatched if task_index == 0 else release).wait(20)
        return _entry(task_index, "error", "boom") if task_index == 0 else _entry(task_index)

    monkeypatch.setattr(dt, "_run_single_child", run)
    out = json.loads(dt.delegate_task(tasks=_tasks(2), background=True, parent_agent=_parent()))
    assert out.get("status") == "dispatched", out
    dispatched.set()
    try:
        notice = process_registry.completion_queue.get(timeout=5)
        assert notice["task_failure_notice"] is True and notice["results"][0]["error"] == "boom"
    finally:
        release.set()
    final = process_registry.completion_queue.get(timeout=10)
    assert not final.get("task_failure_notice") and len(final["results"]) == 2
    assert process_registry.completion_queue.empty()
