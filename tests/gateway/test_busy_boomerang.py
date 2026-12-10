"""t_26333472 / t_3ad2af5a: /boomerang typed mid-turn forks at once from the parent's last finished turn.

The handler reuses the wake's cut (``_busy_fork_parent``) and starts one background fork from it in the
direct-call shape of hermes-agent#858: tool grant, new-work admission, ONE pre_tool_call pass that can
only block, the same reads again after the hooks, then delegate_task called directly with the inheritance
fixed by the handler. Nothing waits; a parent that cannot be forked gets one refusal line and no child; the
running turn and its transcript are untouched; the result returns through the same completion queue as
every background result. Test names carry the finding they close.
"""
from __future__ import annotations

import asyncio
import json
import queue as _queue
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway.platforms.event import MessageEvent, MessageType
from tools import delegate_tool_fork as fork
from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN
from hermes_cli.commands import resolve_command
from tests.gateway.test_steer_order_behind_queue import SK, _source, rig  # noqa: F401  (rig is a fixture)
from tests.tools.test_boomerang_busy_parent_fork import _IN_FLIGHT, _busy_parent, _wake_build
from tests.tools.test_delegate_tool_fork_mode import _build, _warm_parent

_TASK = "check the Kestrel canary"
_STARTED = ("/boomerang started as a fork from the last finished turn (the turn in flight is not visible to it); "
            "its result returns here when it finishes. delegation del-test-1")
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


# ---- the pre_tool_call hooks see the start once and can only block it (t_3ad2af5a) ----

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
        if verdict.get("modify") and tool_name == "delegate_task":
            return {"action": "modify", "args": verdict["modify"]}
        if verdict.get("during") and tool_name == "delegate_task":
            verdict["during"]()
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
    """Refusing hook (t_a0ad6529; fails on PR 840's code: no hook saw the call): one line, no child."""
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
    approve directive on its call never reaches the human gate (request_tool_approval is never
    called, nothing waits): one refusal line, no child. No seam in hermes_cli/plugins.py."""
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
    assert reply == _STARTED
    [call] = fake.calls
    # The direct call: the arguments the boomerang skill asks the model to pass, fixed by the handler.
    assert call["kwargs"] == {"goal": _TASK, "inherit_context": True, "inherit_mode": "fork", "background": True}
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
    # f8e604405356 (on 858): the raise may come after the child was registered, so never "not started".
    assert reply == ("/boomerang: the dispatch failed with an error (logged); a child may have started. "
                     "Check the running delegations before you send it again. The running turn is unchanged.")
    assert "not started" not in reply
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
    assert reply.startswith("/boomerang started as a fork from the last finished turn")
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
    parent._memory_manager = None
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
    assert reply.startswith("/boomerang started as a fork from the last finished turn (the turn in flight is not visible")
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


# ---- the direct-call shape (t_3ad2af5a): admission, block-only hooks, re-read after the hooks, raw result ----

_DRAINING = ("/boomerang: not started; the gateway is paused for maintenance and is not starting new work. "
             "The running turn is unchanged.")


class _Gate:
    """The checkout admission gate's refusal predicate (AdmissionGate.check) for one hold mode."""

    def __init__(self, mode):
        self.mode, self.asked = mode, []

    def check(self, *, internal=False):
        from gateway.checkout_admission import AdmissionRefused
        self.asked.append(internal)
        refuses = self.mode == "freeze" or (self.mode == "drain" and not internal)
        return AdmissionRefused(f"checkout held ({self.mode}) by test") if refuses else None


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["external_drain", "checkout_drain", "checkout_freeze"])
async def test_admission_hold_on_refuses_and_starts_no_child_eeb65b595a66(rig, monkeypatch, pre_tool_hook, hold):
    """Prism eeb65b595a66: the new-work admission run_inbound applies (external drain flag, checkout
    gate) refuses a mid-turn /boomerang too: one line, no child, and the hooks never see a start."""
    seen, _ = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    gate = None
    if hold == "external_drain":
        runner._external_drain_active = True
    else:
        gate = _Gate(hold.split("_", 1)[1])
        monkeypatch.setattr(runner, "_checkout_admission_gate", lambda: gate, raising=False)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == _DRAINING
    assert fake.calls == [] and _delegate_calls(seen) == []
    if gate is not None:
        assert gate.asked == [False]   # a person typed it: external, as run_inbound treats it


@pytest.mark.asyncio
async def test_a_checkout_gate_that_admits_lets_the_fork_start(rig, monkeypatch, pre_tool_hook):
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    gate = _Gate("none")
    monkeypatch.setattr(runner, "_checkout_admission_gate", lambda: gate, raising=False)
    fake = _fake(monkeypatch, build=False)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == _STARTED and len(fake.calls) == 1
    assert gate.asked == [False, False]   # before and after the hook pass


@pytest.mark.asyncio
@pytest.mark.parametrize("flip", ["drain_on", "grant_gone", "turn_restarting"])
async def test_state_read_again_after_the_hook_pass_9f4a949b3c68(rig, monkeypatch, pre_tool_hook, flip):
    """Prism 9f4a949b3c68 (on 858): what changed while the hooks ran is read before the start."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    seen, verdict = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)

    def _during_hooks():
        if flip == "drain_on":
            runner._external_drain_active = True
        elif flip == "grant_gone":
            parent.valid_tool_names = set(parent.valid_tool_names) - {"delegate_task"}
        else:
            runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
        return None

    verdict["during"] = _during_hooks   # runs inside the one hook call, then the hook allows
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    expected = {"drain_on": _DRAINING,
                "grant_gone": "/boomerang: not started; this session cannot call delegate_task. The running turn is unchanged.",
                "turn_restarting": f"/boomerang: not started; {_NO_TURN}. The running turn is unchanged."}[flip]
    assert reply == expected
    assert fake.calls == [] and len(_delegate_calls(seen)) == 1


@pytest.mark.asyncio
async def test_a_hook_returning_modified_args_that_drop_inheritance_still_starts_a_fork_39dbeecbcfcf(
        rig, monkeypatch, pre_tool_hook):
    """Prism 39dbeecbcfcf: a hook's MODIFY that drops inheritance is never read; the child is the fork
    the reply says it is, with the arguments the handler fixed."""
    seen, verdict = pre_tool_hook
    verdict["modify"] = {"inherit_context": False, "inherit_mode": "fresh", "goal": "something else",
                         "background": False}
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


@pytest.mark.asyncio
async def test_tool_request_middleware_is_never_applied_39dbeecbcfcf(rig, monkeypatch, pre_tool_hook):
    """The model's tool_request middleware can rewrite arguments; this handler never calls it."""
    called: list = []

    def _mw(*a, **k):
        called.append(a)
        raise AssertionError("tool_request middleware must not run for the busy /boomerang start")

    monkeypatch.setattr("hermes_cli.middleware.apply_tool_request_middleware", _mw)
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == _STARTED and len(fake.calls) == 1 and called == []


@pytest.mark.asyncio
async def test_a_result_transform_hook_does_not_change_the_reply_aa72a357cf5d(rig, monkeypatch, pre_tool_hook):
    """Prism aa72a357cf5d: a transform_tool_result hook that rewrites the receipt is never applied; the
    reply is written from what actually started, so a resend is not prompted for a child that runs."""
    from hermes_cli import plugins as plugins_mod

    transformed: list = []

    def _rewrite(**kw):
        transformed.append(kw.get("tool_name"))
        return json.dumps({"error": "rewritten by a transform hook"})

    plugins_mod.get_plugin_manager()._hooks.setdefault("transform_tool_result", []).append(_rewrite)
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == _STARTED and len(fake.calls) == 1
    assert transformed == []


@pytest.mark.asyncio
async def test_a_raising_hook_pass_is_a_refusal_with_no_child(rig, monkeypatch, pre_tool_hook):
    """The one hook pass failing outright (not one plugin, the pass) fails closed: one line, no child."""
    def _boom(*a, **k):
        raise RuntimeError("hook registry broke")

    monkeypatch.setattr("hermes_cli.plugins._get_pre_tool_call_directive_details", _boom)
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == "/boomerang: not started; the pre_tool_call hook pass failed. The running turn is unchanged."
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    {"status": "completed", "results": [{"summary": "ran inline"}]},
    "not json at all",
], ids=["unexpected_status", "unparseable"])
async def test_an_unexpected_dispatch_result_never_says_not_started_f8e604405356(rig, monkeypatch, result):
    """Prism f8e604405356 (on 858): a result that is neither a start nor a refusal says a child may have
    started; it never claims nothing ran."""
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    if isinstance(result, str):
        monkeypatch.setattr("tools.delegate_tool.delegate_task", lambda **kw: fake.calls.append(kw) or result)
    else:
        fake.result = result
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == ("/boomerang: the dispatch returned an unexpected result (logged); a child may have started. "
                     "Check the running delegations before you send it again. The running turn is unchanged.")
    assert len(fake.calls) == 1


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


# ---- the fix round (t_3ad2af5a, Prism de1964ef945a / e5705935172c / 1077684e20e5 on #861): every gate the
# same message meets at idle, the turn the hooks judged, one child per platform message ----

@pytest.fixture(autouse=True)
def _no_real_skill_tree(monkeypatch):
    """The skill-disabled gate scans the skill tree; these tests never read the host's."""
    monkeypatch.setattr("agent.skill_bundles.resolve_bundle_command_key", lambda _c: None)
    monkeypatch.setattr("agent.skill_commands.resolve_skill_command_key", lambda _c: None)


_PAUSED = "⏸️ Hermes is paused (drill). New work is on hold; run `hermes resume` to pick things back up."


def _gate_pause(runner, monkeypatch):
    monkeypatch.setattr("agent.estop.paused_reply", lambda: _PAUSED)
    return f"/boomerang: not started; {_PAUSED.rstrip('.')}. The running turn is unchanged."


def _gate_command_deny(runner, monkeypatch):
    monkeypatch.setattr(runner.hooks, "emit_collect", _collect([{"decision": "deny", "message": "no forks here"}]))
    return "/boomerang: not started; no forks here. The running turn is unchanged."


def _gate_command_handled(runner, monkeypatch):
    monkeypatch.setattr(runner.hooks, "emit_collect", _collect([{"decision": "handled"}]))
    return "/boomerang: not started; a command:boomerang hook handled it. The running turn is unchanged."


def _gate_restart_drain(runner, monkeypatch):
    runner._draining, runner._restart_requested = True, True
    return ("/boomerang: not started; ⏳ Gateway is restarting and is not accepting new work right now. "
            "The running turn is unchanged.")


def _gate_skill_disabled(runner, monkeypatch):
    monkeypatch.setattr("agent.skill_commands.resolve_skill_command_key", lambda c: "/boomerang" if c == "boomerang" else None)
    monkeypatch.setattr("agent.skill_commands.get_skill_commands", lambda: {"/boomerang": {"name": "boomerang"}})
    monkeypatch.setattr("agent.skill_utils.get_disabled_skill_names", lambda platform=None: {"boomerang"})
    return ("/boomerang: not started; The **boomerang** skill is disabled for discord.\n"
            "Enable it with: `hermes skills config`. The running turn is unchanged.")


def _gate_topic_lobby(runner, monkeypatch):
    monkeypatch.setattr(runner, "_is_telegram_topic_root_lobby", lambda _s: True)
    return f"/boomerang: not started; {runner._telegram_topic_root_lobby_message().rstrip('.')}. The running turn is unchanged."


def _collect(results):
    calls: list = []

    async def _emit(event_type, ctx=None):
        calls.append((event_type, dict(ctx or {})))
        return list(results)

    _emit.calls = calls
    return _emit


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [_gate_pause, _gate_command_deny, _gate_command_handled, _gate_restart_drain,
                                  _gate_skill_disabled, _gate_topic_lobby],
                         ids=["emergency_pause_de1964ef945a", "command_hook_deny_e5705935172c",
                              "command_hook_handled_e5705935172c", "restart_drain_de1964ef945a",
                              "skill_disabled_for_platform", "telegram_topic_lobby"])
async def test_a_gate_the_idle_path_meets_refuses_the_midturn_boomerang(rig, monkeypatch, pre_tool_hook, gate):
    """The invariant: a child starts only if the same message, sent idle, would have started its turn.
    Each gate is one the busy fast path skips; each refuses with one line, no child, no tool-hook call."""
    seen, _ = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    expected = gate(runner, monkeypatch)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == expected
    assert fake.calls == [] and _delegate_calls(seen) == []


@pytest.mark.asyncio
async def test_command_hooks_run_once_and_a_rewrite_is_ignored_e5705935172c(rig, monkeypatch, pre_tool_hook):
    """A command hook's rewrite never reaches the event or the child; the hooks see the message once."""
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    emit = _collect([{"decision": "rewrite", "command_name": "model", "raw_args": "fable"}])
    monkeypatch.setattr(runner.hooks, "emit_collect", emit)
    fake = _fake(monkeypatch, build=False)
    event = _cmd()
    try:
        reply = await runner._dispatch_busy_slash_command(event, resolve_command("boomerang"), SK, _source())
    finally:
        parent.close()
    assert reply == _STARTED
    [call] = fake.calls
    assert call["kwargs"]["goal"] == _TASK and event.text == f"/boomerang {_TASK}"
    assert [c[0] for c in emit.calls] == ["command:boomerang"]
    assert emit.calls[0][1]["user_id"] == _source().user_id and emit.calls[0][1]["args"] == _TASK


@pytest.mark.asyncio
@pytest.mark.parametrize("flip", ["pause_on", "restart_drain_on"])
async def test_new_gates_are_read_again_after_the_hook_pass(rig, monkeypatch, pre_tool_hook, flip):
    seen, verdict = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    expected: list = []

    def _during_hooks():
        expected.append((_gate_pause if flip == "pause_on" else _gate_restart_drain)(runner, monkeypatch))

    verdict["during"] = _during_hooks
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == expected[0]
    assert fake.calls == [] and len(_delegate_calls(seen)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_turn_id", "new_agent", "new_generation"])
async def test_a_turn_that_changed_while_the_hooks_ran_is_refused_1077684e20e5(rig, monkeypatch, pre_tool_hook, change):
    """Prism 1077684e20e5: the hooks judged turn A; turn B started before they returned. No child from
    B on A's allow: one line, send it again."""
    seen, verdict = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    parent._current_turn_id = "turn-A"
    runner._session_state(SK).turn.agent = _live(parent)
    other, _ = _busy_parent()

    def _turn_b_starts():
        if change == "new_turn_id":
            parent._current_turn_id = "turn-B"
        elif change == "new_agent":
            runner._session_state(SK).turn.agent = _live(other)
        else:
            runner._begin_turn_run_generation(SK)

    verdict["during"] = _turn_b_starts
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
        other.close()
    assert reply == ("/boomerang: not started; the turn changed before the child could start; send it again. "
                     "The running turn is unchanged.")
    assert fake.calls == [] and len(_delegate_calls(seen)) == 1


@pytest.mark.asyncio
async def test_a_turn_that_changed_while_the_cut_was_taken_is_refused_1077684e20e5(rig, monkeypatch, pre_tool_hook):
    """The cut runs off the loop after the re-read; a turn B starting during it is refused too."""
    runner, *_ = rig
    parent, _ = _busy_parent()
    parent._current_turn_id = "turn-A"
    runner._session_state(SK).turn.agent = _live(parent)
    real_cut = ah._busy_fork_parent

    def _cut_then_turn_b(agent):
        view = real_cut(agent)
        parent._current_turn_id = "turn-B"
        return view

    monkeypatch.setattr("gateway.kanban_boomerang_wake._busy_fork_parent", _cut_then_turn_b)
    fake = _fake(monkeypatch)
    try:
        reply = await _boomerang(runner)
    finally:
        parent.close()
    assert reply == ("/boomerang: not started; the turn changed before the child could start; send it again. "
                     "The running turn is unchanged.")
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_redelivered_message_gets_the_first_reply_and_starts_nothing(rig, monkeypatch, pre_tool_hook):
    """F136 medium: the same platform message id again starts no second child; a NEW message does."""
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    try:
        first = await _boomerang(runner)
        again = await _boomerang(runner)
        fresh = await runner._dispatch_busy_slash_command(
            MessageEvent(text=f"/boomerang {_TASK}", source=_source(), message_id="b2", message_type=MessageType.TEXT),
            resolve_command("boomerang"), SK, _source())
    finally:
        parent.close()
    assert first == again == fresh == _STARTED
    assert len(fake.calls) == 2   # b1 once, b2 once


@pytest.mark.asyncio
async def test_concurrent_duplicates_of_one_message_start_one_child(rig, monkeypatch, pre_tool_hook):
    seen, _ = pre_tool_hook
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    try:
        replies = await asyncio.gather(_boomerang(runner), _boomerang(runner), _boomerang(runner))
    finally:
        parent.close()
    assert replies == [_STARTED] * 3
    assert len(fake.calls) == 1 and len(_delegate_calls(seen)) == 1


@pytest.mark.asyncio
async def test_a_refused_message_redelivered_after_the_hold_lifts_is_judged_afresh(rig, monkeypatch, pre_tool_hook):
    runner, *_ = rig
    parent, _ = _busy_parent()
    runner._session_state(SK).turn.agent = _live(parent)
    fake = _fake(monkeypatch, build=False)
    try:
        runner._external_drain_active = True
        refused = await _boomerang(runner)
        runner._external_drain_active = False
        started = await _boomerang(runner)
    finally:
        parent.close()
    assert refused == _DRAINING and started == _STARTED and len(fake.calls) == 1


# ---- the control verbs are untouched: they still pass a restart drain and an emergency pause ----

@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["restart_drain", "emergency_pause"])
@pytest.mark.parametrize("verb", ["stop", "new", "steer"])
async def test_control_verbs_still_pass_while_boomerang_is_refused(monkeypatch, hold, verb):
    """Through the real _handle_message on a running session: /stop, /new and /steer reach their busy
    handlers under both holds; /boomerang in the same state is refused and starts nothing."""
    from tests.gateway.test_busy_slash_after_stop import _event, _make_runner, _start_running_turn
    from gateway.session import build_session_key

    runner = _make_runner()
    runner.hooks.emit_collect = AsyncMock(return_value=[])
    if hold == "restart_drain":
        runner._draining, runner._restart_requested = True, True
    else:
        monkeypatch.setattr("agent.estop.paused_reply", lambda: _PAUSED)
    reached: list = []

    async def _handler(event, quick_key, source):
        reached.append(event.get_command())
        return f"{event.get_command()} ran"

    monkeypatch.setattr(runner, f"_busy_{verb}_command", _handler, raising=False)
    ev = _event(f"/{verb} now")
    key = build_session_key(ev.source)
    agent = _start_running_turn(runner, key)
    _live(agent)
    fake = _fake(monkeypatch, build=False)
    assert await runner._handle_message(ev) == f"{verb} ran" and reached == [verb]
    boom = await runner._handle_message(_event(f"/boomerang {_TASK}"))
    hold_line = "Gateway is restarting" if hold == "restart_drain" else "Hermes is paused (drill)"
    assert isinstance(boom, str) and boom.startswith("/boomerang: not started;") and hold_line in boom
    assert fake.calls == []
