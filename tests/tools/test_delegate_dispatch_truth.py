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


def _final_event(n):
    """The dispatched batch's last event. Unread at teardown, it could reach the next test's queue."""
    event = process_registry.completion_queue.get(timeout=20)
    assert not event.get("task_failure_notice") and len(event["results"]) == n, event
    return event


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
    _final_event(3)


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


@pytest.fixture
def movable(monkeypatch):
    """``make(runtime)`` -> ``(module, children, handed)``: a durable batch of 2 whose hand-off to another process
    succeeds. ``handed`` receives the arguments of the dispatch; nothing is launched."""
    from gateway.session_context import restore_session_vars
    from tests.tools.test_delegate_apiserver_background import _patch_delegate

    monkeypatch.setattr("tools.delegate_detached.spawn_mode", lambda: "supervised")
    monkeypatch.setattr(background, "kanban_launch_runtime", lambda *a, **k: "kanban")
    tokens = []

    def make(runtime):
        monkeypatch.setattr("tools.async_delegation_kanban.ineligible_reason",
                            lambda **kw: None if runtime == "kanban" else "knob_in_process")
        monkeypatch.setattr("agent.subagents.config._load_config", lambda: {
            "background_runtime": "kanban" if runtime == "kanban" else "in_process",
            "detached_background": runtime == "detached"})
        tokens.append(set_session_vars(platform="telegram", source="", chat_id="c", session_key="k",
                                       session_id="parent-sess", async_delivery=True))
        builders = []
        for _ in range(2):
            dt = _patch_delegate(monkeypatch)
            builders.append(dt._build_child_agent)
        children, handed = [], {}

        def build(*, task_index, **kw):
            child = builders[task_index](task_index=task_index, **kw)
            child._subagent_id, child._parent_session_id = f"sa-move-{task_index}", "parent-sess"
            child._inherit_mode, child._interrupt_requested = None, False
            children.append(child)
            return child

        def dispatch(**kw):
            handed.update(kw)
            return {"status": "dispatched", "delegation_id": kw["delegation_id"]}

        monkeypatch.setattr(dt, "_build_child_agent", build)
        monkeypatch.setattr(dt, "_get_detached_background", lambda: runtime == "detached")
        monkeypatch.setattr(background, "dispatch_async_delegation_batch", dispatch)
        return dt, children, handed

    yield make
    for token in tokens:
        restore_session_vars(token)


def _stop_first_while_second_is_built(dt, monkeypatch, parent):
    build, replies = dt._build_child_agent, []

    def stop_then_build(*, task_index, **kw):
        if task_index == 1:
            replies.append(json.loads(dt.delegate_task(
                action="stop", subagent_id="sa-move-0", parent_agent=parent)))
            replies.append(registry.interrupt_subagent("sa-move-0"))  # the TUI and desktop route
        return build(task_index=task_index, **kw)

    monkeypatch.setattr(dt, "_build_child_agent", stop_then_build)
    out = json.loads(dt.delegate_task(tasks=_tasks(2), background=True, parent_agent=parent))
    assert out.get("status") == "dispatched", out
    return out, replies


@pytest.mark.parametrize("runtime", ["kanban", "detached"])
def test_no_stop_is_acknowledged_for_a_queued_child_another_process_will_run(movable, monkeypatch, runtime):
    dt, children, handed = movable(runtime)
    out, (reply, direct) = _stop_first_while_second_is_built(dt, monkeypatch, _parent())
    assert handed[runtime], "the batch was not handed off: the test proves nothing"
    # The other process runs every task it is handed, so an acknowledged stop would have been a lost one.
    assert [t["goal"] for t in handed["durable_spec"]["source"]["tasks"]] == out["goals"]
    assert "queued, cannot stop yet" in reply.get("error", ""), reply
    assert direct is False
    assert getattr(children[0], "_delegate_stop_requested", None) is not True
    assert out["child_states"] == ["dispatched"] * 2


def test_a_child_that_stays_after_all_can_be_stopped(movable, monkeypatch):
    """Guards the line in ``_register_child`` that clears ``_delegate_may_leave`` when a run starts here. Without it a
    child whose hand-off fell back to this process refuses every stop while it runs. This also held before
    t_bdeaf853: that change added the mark, and with no mark no stop was refused. So it passes on that base too."""
    dt, _children, handed = movable("kanban")
    parent = _parent()
    running, release = threading.Event(), threading.Event()

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        dt._register_child(child, parent_agent, goal, **kw)  # as the real run does first
        if task_index == 0:
            running.set()
        release.wait(20)
        return _entry(task_index)

    monkeypatch.setattr(dt, "_run_single_child", run)
    _stop_first_while_second_is_built(dt, monkeypatch, parent)
    fallback = threading.Thread(target=handed["runner"], daemon=True)  # the card could not spawn: it runs here
    fallback.start()
    try:
        assert running.wait(10)
        reply = json.loads(dt.delegate_task(action="stop", subagent_id="sa-move-0", parent_agent=parent))
        assert reply.get("status") == "interrupt_requested", reply
    finally:
        release.set()
        fallback.join(20)


def test_an_early_failure_notice_follows_the_spawning_profiles_redaction(spawn, monkeypatch, tmp_path):
    from agent import redact
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    dt, built = spawn
    secret = "sk-" + "a1B2c3D4" * 5  # synthetic
    building_last, finish_build, fail = threading.Event(), threading.Event(), threading.Event()
    build = dt._build_child_agent

    def slow_last(**kw):
        if len(built) == 1:
            building_last.set()
            finish_build.wait(20)
        return build(**kw)

    def run(task_index, goal, child=None, parent_agent=None, **kw):
        if task_index == 0:
            fail.wait(20)
            raise RuntimeError(f"401 for {secret}")
        return _entry(task_index)

    monkeypatch.setattr(dt, "_build_child_agent", slow_last)
    monkeypatch.setattr(dt, "_run_single_child", run)
    monkeypatch.setattr(redact, "_REDACT_ENABLED", False)  # the launch profile opted out; the spawning one did not
    import contextvars

    def call():
        token = set_hermes_home_override(str(tmp_path / "secondary"))
        try:
            dt.delegate_task(tasks=_tasks(2), background=True, parent_agent=_parent())
        finally:
            reset_hermes_home_override(token)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(call,), daemon=True)
    thread.start()
    try:
        assert building_last.wait(10)
        fail.set()  # its callback is attached: the worker thread sends the notice
        notice = process_registry.completion_queue.get(timeout=5)
    finally:
        fail.set()
        finish_build.set()
        thread.join(20)
    _final_event(2)
    assert notice["task_failure_notice"] is True and "401 for" in notice["results"][0]["error"]
    assert secret not in json.dumps(notice, default=str)


def test_no_notice_arrives_after_the_call_has_failed(monkeypatch):
    from agent.subagents.dispatch_state import FailureNotices

    notices = FailureNotices(True, "deleg_x", _tasks(2), _parent(), origin_ui_session_id="", origin_session_id="",
                             live_paths=[], show_paths=False)
    sending, send, sent = threading.Event(), threading.Event(), []

    def push(*a, **kw):
        sending.set()
        send.wait(10)
        sent.append(a)

    monkeypatch.setattr(background, "push_task_failure_notice", push)
    report = threading.Thread(target=notices.report, args=(_entry(0, "error", "boom"),), daemon=True)
    report.start()
    assert sending.wait(10)
    seen = []
    mute = threading.Thread(target=lambda: (notices.mute(), seen.append(len(sent))), daemon=True)
    mute.start()
    mute.join(0.3)
    send.set()
    mute.join(10)
    report.join(10)
    assert seen == [1], "the call went on to report its failure with a notice still on its way"
    notices.report(_entry(1, "error", "late"))
    assert len(sent) == 1


def test_child_states_line_up_with_goals_when_a_task_is_refused(spawn, monkeypatch):
    from tools.delegate_tool_fork import ForkRefused

    dt, _ = spawn
    build, release = dt._build_child_agent, threading.Event()

    def refuse_second(*, task_index, **kw):
        if task_index == 1:
            raise ForkRefused("no_parent_prompt")
        return build(task_index=task_index, **kw)

    monkeypatch.setattr(dt, "_build_child_agent", refuse_second)
    monkeypatch.setattr(dt, "_run_single_child", lambda task_index, goal, **kw: (release.wait(10), _entry(task_index))[1])
    try:
        out = json.loads(dt.delegate_task(tasks=_tasks(3), background=True, parent_agent=_parent()))
        assert len(out["goals"]) == 3 and out["child_states"] == ["queued", "refused", "queued"]
        assert out["note"].startswith("2 subagents") and "2 queued" in out["note"]
    finally:
        release.set()
    _final_event(3)


@pytest.mark.parametrize("refused", [0, 1])
def test_a_refused_task_is_not_a_sibling_still_to_come(spawn, monkeypatch, refused):
    """One of two tasks is refused and the only built child fails before the join: the final result alone."""
    from agent.subagents.dispatch_state import FailureNotices
    from tools.delegate_tool_fork import ForkRefused

    dt, _ = spawn
    build, all_built, ended = dt._build_child_agent, threading.Event(), threading.Event()
    ended_early, join_started = FailureNotices._ended_early, FailureNotices.join_started

    def refuse_one(*, task_index, **kw):
        if task_index == refused:
            raise ForkRefused("no_parent_prompt")
        return build(task_index=task_index, **kw)

    def note_ended(self, *args):
        ended_early(self, *args)
        ended.set()

    def run(task_index, goal, **kw):
        all_built.wait(10)
        return _entry(task_index, "error", "boom")

    def join_after_the_failure(self):
        all_built.set()
        assert ended.wait(10)
        join_started(self)

    monkeypatch.setattr(dt, "_build_child_agent", refuse_one)
    monkeypatch.setattr(dt, "_run_single_child", run)
    monkeypatch.setattr(FailureNotices, "_ended_early", note_ended)
    monkeypatch.setattr(FailureNotices, "join_started", join_after_the_failure)
    out = json.loads(dt.delegate_task(tasks=_tasks(2), background=True, parent_agent=_parent()))
    assert out.get("status") == "dispatched", out
    event = process_registry.completion_queue.get(timeout=20)
    assert not event.get("task_failure_notice"), "an early notice although no sibling was pending"
    assert sorted(r["task_index"] for r in event["results"]) == [0, 1]
    assert process_registry.completion_queue.empty()
