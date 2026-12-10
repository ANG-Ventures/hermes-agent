"""t_26333472: /boomerang typed mid-turn forks at once from the parent's last finished turn.

The handler reuses the wake's cut (``_busy_fork_parent``) and dispatches one background fork from it,
as the model's own call would. Nothing waits; a parent that cannot be forked gets one refusal line and
no child; the running turn and its transcript are untouched; the result returns through the same
completion queue as every background result.
"""
from __future__ import annotations

import asyncio
import json
import queue as _queue
import threading
import types
from unittest.mock import MagicMock

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway.platforms.event import MessageEvent, MessageType
from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN
from hermes_cli.commands import resolve_command
from tests.gateway.test_steer_order_behind_queue import SK, _source, rig  # noqa: F401  (rig is a fixture)
from tests.tools.test_boomerang_busy_parent_fork import _IN_FLIGHT, _busy_parent, _wake_build
from tests.tools.test_delegate_tool_fork_mode import _build, _warm_parent

_TASK = "check the Kestrel canary"
_IN_FLIGHT_SENTENCE = "A turn is in flight in the parent and its content is not visible to you."


def _cmd(text: str = f"/boomerang {_TASK}") -> MessageEvent:
    return MessageEvent(text=text, source=_source(), message_id="b1", message_type=MessageType.TEXT)


async def _boomerang(runner, text: str = f"/boomerang {_TASK}"):
    """The busy dispatcher's real entry for a recognized command while a turn runs."""
    return await runner._dispatch_busy_slash_command(_cmd(text), resolve_command("boomerang"), SK, _source())


class _FakeDelegate:
    """Stands in for delegate_task: records the one call, builds the real child from the parent it was
    given (same builder the real call uses) and reads that child's first-turn inputs."""

    def __init__(self, result=None, build=True):
        self.calls: list = []
        self.result = result or {"status": "dispatched", "delegation_id": "del-test-1"}
        self.build = build

    def __call__(self, **kw):
        from gateway.session_context import delegation_async_supported
        from tools.approval_context import get_current_session_key

        parent = kw.pop("parent_agent")
        call = {"parent": parent, "kwargs": kw, "detached": DETACHED_FROM_PARENT_TURN.get() is parent,
                "session_key": get_current_session_key(default=""), "async_ok": delegation_async_supported()}
        self.calls.append(call)
        if self.build:
            try:
                child = _build(parent)
            except ValueError as exc:   # the real delegate_task turns a refused build into an error result
                return json.dumps({"error": str(exc)})
            try:
                call["frame"], call["history"] = fork.fork_run_inputs(child, kw["goal"])
                call["tools"] = sorted(child.valid_tool_names)
            finally:
                child.close()
        return json.dumps(self.result)


def _live(agent):
    """The session's live agent as a gateway builds it: its model can call delegate_task now (the
    mid-turn /boomerang starts a child only then, Prism 94bb10f4cc5d)."""
    if isinstance(agent, MagicMock):
        agent._fork_denied_tool_names = None
        agent.valid_tool_names = set()
    agent.valid_tool_names = set(agent.valid_tool_names) | {"delegate_task"}
    return agent


def _fake(monkeypatch, **kw) -> _FakeDelegate:
    fake = _FakeDelegate(**kw)
    monkeypatch.setattr("tools.delegate_tool.delegate_task", fake)
    return fake


# ---- the pre_tool_call hooks see the call (t_a0ad6529): the model's own dispatch, no second hook loop ----

_GUARD_LINE = "lifecycle guard: no delegation from this session"


@pytest.fixture
def pre_tool_hook():
    """One real ``pre_tool_call`` plugin hook, registered as a loaded plugin registers it. ``verdict["block"]``
    set: it refuses delegate_task with that line (a production guard's shape); unset: it allows everything."""
    from hermes_cli import plugins as plugins_mod

    seen: list = []
    verdict: dict = {"block": None}

    def hook(tool_name=None, args=None, **kw):
        seen.append({"tool_name": tool_name, "args": dict(args or {}), "session_id": kw.get("session_id")})
        if verdict["block"] and tool_name == "delegate_task":
            return {"action": "block", "message": verdict["block"]}
        if verdict.get("approve") and tool_name == "delegate_task":
            return {"action": "approve", "message": verdict["approve"]}
        return None

    manager = plugins_mod.get_plugin_manager()
    manager._discovered = True   # never scan a real plugin tree
    manager._hooks.setdefault("pre_tool_call", []).append(hook)
    try:
        yield seen, verdict
    finally:
        plugins_mod._reset_plugin_managers_for_tests()


def _delegate_calls(seen: list) -> list:
    return [c for c in seen if c["tool_name"] == "delegate_task"]


@pytest.mark.asyncio
async def test_a_hook_that_refuses_delegate_task_refuses_a_midturn_boomerang(rig, monkeypatch, pre_tool_hook):
    """Fails on PR 840's code: its handler called delegate_task directly, so the hook never saw the call."""
    seen, verdict = pre_tool_hook
    verdict["block"] = _GUARD_LINE
    runner, *_ = rig
    parent, _ = _busy_parent()
    live_before = [dict(m) for m in parent._session_messages]
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
        assert parent._session_messages == live_before
    finally:
        parent.close()
    assert reply == f"/boomerang: not started; {_GUARD_LINE}. The running turn is unchanged."
    assert fake.calls == []                                   # no child was built
    [call] = _delegate_calls(seen)
    assert call["args"] == {"goal": _TASK, "inherit_context": True, "inherit_mode": "fork"}
    assert call["session_id"] == parent.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["toolset_disabled", "fork_denied"])
async def test_a_session_whose_model_cannot_call_delegate_task_gets_the_refusal_and_no_child(
        rig, monkeypatch, pre_tool_hook, cut):
    """Prism 94bb10f4cc5d (fails at c542cfaaf640): the model path refuses a name outside
    executable_tool_names(agent); so does the mid-turn /boomerang, before any dispatch."""
    seen, _ = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    _live(parent)
    if cut == "toolset_disabled":
        parent.valid_tool_names = set(parent.valid_tool_names) - {"delegate_task"}
    else:
        parent._fork_denied_tool_names = frozenset({"delegate_task"})
    runner._session_state(SK).turn.agent = parent
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == "/boomerang: not started; this session cannot call delegate_task. The running turn is unchanged."
    assert fake.calls == [] and _delegate_calls(seen) == []


@pytest.mark.asyncio
async def test_a_hook_approve_directive_is_a_refusal_line_never_a_wait_on_a_person(rig, monkeypatch, pre_tool_hook):
    """Prism 00ee79888e14: the busy handler holds the platform's update handler (Telegram), so an
    approve directive on its call never reaches the human gate: one refusal line, no child."""
    seen, verdict = pre_tool_hook
    verdict["approve"] = "a person confirms every delegation"
    asked: list = []
    monkeypatch.setattr("tools.approval.request_tool_approval", lambda *a, **k: asked.append(a) or {"approved": True})
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == ("/boomerang: not started; needs approval; send /boomerang when the turn has ended. "
                     "The running turn is unchanged.")
    assert asked == [] and fake.calls == []
    assert len(_delegate_calls(seen)) == 1


def test_the_no_wait_mark_matches_only_its_own_call(monkeypatch):
    """The mark is keyed by call id: a context copied into the child never turns the child's own
    approve directives into refusals; they still reach the human gate."""
    from hermes_cli import plugins as plugins_mod

    asked: list = []
    monkeypatch.setattr("tools.approval.request_tool_approval", lambda *a, **k: asked.append(a) or {"approved": True})
    approve = plugins_mod._PreToolCallDirective(action="approve", message="confirm")
    token = plugins_mod.NO_HUMAN_WAIT_CALL.set(("busy-boomerang-1", "needs approval"))
    try:
        assert plugins_mod._resolve_block_from_details(approve, "delegate_task", tool_call_id="busy-boomerang-1") == "needs approval"
        assert asked == []
        assert plugins_mod._resolve_block_from_details(approve, "terminal", tool_call_id="child-call-7") is None
        assert len(asked) == 1
    finally:
        plugins_mod.NO_HUMAN_WAIT_CALL.reset(token)


@pytest.mark.asyncio
async def test_midturn_boomerang_forks_from_the_last_finished_turn(rig, monkeypatch, pre_tool_hook):
    """Rig row 4b steps 1-4 with an allowing hook present: unchanged, and the hook saw the one call."""
    seen, _ = pre_tool_hook
    runner, *_ = rig
    parent, completed = _busy_parent()
    live_before = [dict(m) for m in parent._session_messages]
    children_before = list(getattr(parent, "_active_children", []) or [])
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch)
    try:
        await _check_started(runner, parent, completed, live_before, children_before, fake)
    finally:
        parent.close()
    assert len(_delegate_calls(seen)) == 1


async def _check_started(runner, parent, completed, live_before, children_before, fake):
    reply = await _boomerang(runner)
    assert reply == ("/boomerang started from the last finished turn (the turn in flight is not visible to it); "
                     "its result returns here when it finishes. delegation del-test-1")
    [call] = fake.calls
    # The one new caller: the same arguments the boomerang skill asks the model to pass.
    # (t_a0ad6529: via the model's dispatch, _dispatch_delegate_task passes every unset schema field as None.)
    assert ({k: v for k, v in call["kwargs"].items() if v is not None}
            == {"goal": _TASK, "inherit_context": True, "inherit_mode": "fork", "background": True})
    assert call["parent"] is not parent and call["parent"]._session_messages == completed   # the wake's cut
    assert call["detached"] is True                     # never one of the running turn's children
    assert call["session_key"] == SK and call["async_ok"] is True   # the result is routed to this chat
    assert _IN_FLIGHT_SENTENCE in call["frame"] and f"Your task now: {_TASK}" in call["frame"]
    assert "IN_FLIGHT_MARKER" not in json.dumps(call["history"], default=str)
    # The running turn is untouched: its transcript and its children are as they were.
    assert parent._session_messages == live_before
    assert list(getattr(parent, "_active_children", []) or []) == children_before


def _no_complete_turn(runner, parent):
    parent._session_messages = [dict(m) for m in _IN_FLIGHT]
    runner._session_state(SK).turn.agent = _live(parent)


def _pending(runner, parent):
    from gateway.run import _AGENT_PENDING_SENTINEL
    runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL


def _cold(runner, parent):
    import time
    parent.last_served_at = time.time() - 7200   # a cold seat: the fork would rewrite the whole context
    runner._session_state(SK).turn.agent = _live(parent)


def _no_async(runner, parent):
    adapter = runner.adapters[_source().platform]
    adapter.supports_async_delivery = False
    runner._session_state(SK).turn.agent = _live(parent)


_NO_TURN = "the parent has no complete turn to fork from"


@pytest.mark.asyncio
@pytest.mark.parametrize("setup,why,calls", [
    (_no_complete_turn, _NO_TURN, 0),
    (_pending, _NO_TURN, 0),
    (_cold, "the parent's cache is cold", 1),
    (_no_async, "this chat cannot receive a background result", 0),
], ids=["no_complete_turn", "turn_starting", "cold_cache", "no_async_delivery"])
async def test_unforkable_midturn_parent_gets_the_refusal_line_and_no_child(rig, monkeypatch, setup, why, calls):
    runner, *_ = rig
    parent, _ = _busy_parent()
    setup(runner, parent)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == f"/boomerang: not started; {why}. The running turn is unchanged."
    assert len(fake.calls) == calls   # cold: the builder was asked and refused; no child was returned


@pytest.mark.asyncio
async def test_pool_full_is_refused_not_joined(rig, monkeypatch):
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    _fake(monkeypatch, build=False, result={
        "status": "rejected", "reason": "pool_capacity", "started": False,
        "error": "Async delegation capacity reached (3 running)."})
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == ("/boomerang: not started; Async delegation capacity reached (3 running). "
                     "The running turn is unchanged.")


@pytest.mark.asyncio
async def test_a_failed_dispatch_logs_the_exception_and_the_reply_carries_none_of_it(rig, monkeypatch, caplog):
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    secret = "/Users/someone/.hermes/profiles/private/config.yaml"

    def _boom(**_kw):
        raise PermissionError(f"[Errno 13] Permission denied: '{secret}'")

    monkeypatch.setattr("tools.delegate_tool.delegate_task", _boom)
    try:
        with caplog.at_level("ERROR", logger="gateway.busy_boomerang"):
            reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == "/boomerang: not started; the dispatch failed. The running turn is unchanged."
    assert secret not in reply and "PermissionError" not in reply
    [rec] = [r for r in caplog.records if r.name == "gateway.busy_boomerang"]
    assert SK in rec.getMessage() and rec.exc_info and secret in caplog.text


@pytest.mark.asyncio
async def test_the_reply_does_not_wait_on_a_full_turn_pool(rig, monkeypatch):
    """Every turn-pool worker is held by a running turn (an operator-capped pool); the dispatch must not
    queue behind them."""
    import concurrent.futures

    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="hermes-gateway")
    hold = threading.Event()
    pool.submit(hold.wait, 30)
    runner._executor = pool
    try:
        reply = await asyncio.wait_for(_boomerang(runner), timeout=5)
    finally:
        hold.set()
        pool.shutdown(wait=True)
        parent.close()
    assert reply.startswith("/boomerang started from the last finished turn")
    assert len(fake.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text,expected", [
    ("/boomerang", "Usage: /boomerang"),
    ("/boomerang --summary do it", "/boomerang: --summary was removed"),
])
async def test_usage_and_removed_flag_match_the_idle_command(rig, monkeypatch, text, expected):
    runner, *_ = rig
    runner._session_state(SK).turn.agent = _live(MagicMock())
    fake = _fake(monkeypatch)
    assert (await _boomerang(runner, text)).startswith(expected)
    assert fake.calls == []


def test_midturn_child_has_the_same_tools_as_an_idle_boomerang_child():
    """The idle child: the model's delegate_task on the live agent. The mid-turn child: the cut view,
    built detached. Same tool schemas, same permitted tools (not a reduced set)."""
    idle_parent = _warm_parent()
    idle_child = _build(idle_parent)
    parent, _ = _busy_parent()
    view = ah._busy_fork_parent(parent)
    assert view is not None
    mid_child = _wake_build(view)
    try:
        assert sorted(mid_child.valid_tool_names) == sorted(idle_child.valid_tool_names)
        assert ([t["function"]["name"] for t in mid_child.tools]
                == [t["function"]["name"] for t in idle_child.tools])
        assert mid_child._fork_denied_tool_names == idle_child._fork_denied_tool_names
    finally:
        mid_child.close()
        idle_child.close()
        parent.close()
        idle_parent.close()


def test_command_def_keeps_reject_policy_for_the_classic_cli():
    """The classic CLI reads busy_policy only; the gateway reads busy_handler first."""
    cmd = resolve_command("boomerang")
    assert cmd.busy_policy == "reject" and cmd.busy_handler == "boomerang"


# ---- the real delegate_task background path (only the child build/run seams are doubles) ----

@pytest.fixture
def _registry():
    from tools import async_delegation
    from tools.process_registry import process_registry

    async_delegation._reset_for_tests()
    yield process_registry.completion_queue
    async_delegation._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _mock_parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "parent-sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent.api_mode = "chat_completions"
    parent.quiet_mode = True
    parent._fork_turn_in_flight = True
    # The cut view is an AIAgent copy; the mock carries the two members the model's dispatch reads.
    parent._memory_manager = None
    parent._dispatch_delegate_task = types.MethodType(AIAgent._dispatch_delegate_task, parent)
    return parent


@pytest.mark.asyncio
async def test_real_dispatch_returns_once_through_the_completion_queue(rig, monkeypatch, _registry, pre_tool_hook):
    """Rig row 4b step 5 with an allowing hook present."""
    from tests.tools.test_delegate_background_admission import _seams

    runner, *_ = rig
    dt, seen = _seams(monkeypatch)
    monkeypatch.setattr(dt, "_build_durable_background_spec", lambda **kw: (None, None))
    view = _mock_parent()
    runner._session_state(SK).turn.agent = _live(MagicMock())
    monkeypatch.setattr("gateway.kanban_boomerang_wake._busy_fork_parent", lambda _agent: view)
    reply = await _boomerang(runner)
    assert reply.startswith("/boomerang started from the last finished turn (the turn in flight is not visible")
    events = []
    for _ in range(2):
        try:
            events.append(await asyncio.to_thread(_registry.get, True, 10 if not events else 1))
        except _queue.Empty:
            break
    assert [e.get("type") for e in events] == ["async_delegation"]   # delivered once
    assert events[0].get("session_key") == SK
    assert seen["ran"] == [_TASK] and view._active_children == []
    assert len(_delegate_calls(pre_tool_hook[0])) == 1


@pytest.mark.asyncio
async def test_real_dispatch_with_the_pool_full_is_a_refusal_with_nothing_run(rig, monkeypatch, _registry, pre_tool_hook):
    """Rig row 4b step 6 with an allowing hook present."""
    from tests.tools.test_delegate_background_admission import _occupy_pool, _seams

    runner, *_ = rig
    dt, seen = _seams(monkeypatch)
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1)
    runner._session_state(SK).turn.agent = _live(MagicMock())
    monkeypatch.setattr("gateway.kanban_boomerang_wake._busy_fork_parent", lambda _agent: _mock_parent())
    release = _occupy_pool(1)
    try:
        reply = await _boomerang(runner)
    finally:
        release.set()
    assert reply == "/boomerang: not started; Async delegation capacity reached (1 running). The running turn is unchanged."
    assert seen["built"] == [] and seen["ran"] == []
    assert len(_delegate_calls(pre_tool_hook[0])) == 1


# ---- the result behind a busy parent: the existing busy queue (no new code) ----

def _result_event(text: str) -> MessageEvent:
    """The shape _inject_watch_notification builds for an async_delegation completion."""
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), internal=True,
                        metadata={"notification_origin": "process_registry_synthetic"}, wake_kind="delegation")


@pytest.mark.asyncio
async def test_result_queued_behind_a_busy_parent_survives_a_second_internal_event(rig):
    from tests.gateway.test_person_first_drain import _drain
    from tests.gateway.test_steer_order_behind_queue import _kanban_wake

    runner, adapter, *_ = rig
    runner._queue_or_replace_pending_event(SK, _result_event("BOOMERANG_RESULT"))
    runner._queue_or_replace_pending_event(SK, _result_event("OTHER_DELEGATION_RESULT"))
    runner._queue_or_replace_pending_event(SK, _kanban_wake())
    order = await _drain(runner, adapter, {"final_response": "ok"})
    assert order.count("BOOMERANG_RESULT") == 1
    assert order[:2] == ["BOOMERANG_RESULT", "OTHER_DELEGATION_RESULT"]
