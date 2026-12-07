"""t_cc0f520a: a boomerang-wake child runs detached from its home session's turn.

12-06 21:42:55 the owner's /stop in #dgx-spark hard-interrupted the home agent, and its interrupt()
fan-out over ``_active_children`` killed the four wake children forked from it ("child interrupted: no
interrupt reason recorded"). Here the home agent is a bare real ``AIAgent`` (real interrupt fan-out,
real ``_close_active_children``), the child goes through the real ``_attach_child`` and the real
subagent registry; only the model call is replaced by a wait the test releases. Board, session store
and adapter are the dispatch suite's fixtures.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent.interrupt_compat import request_hard_interrupt
from gateway import kanban_boomerang_wake as ah
from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART, _INTERRUPT_REASON_STOP
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401 (env is a fixture)
    _REAL_RUN_ENTRY, _card, _claimed_entry, _verdict, _worker_close, env,
)
from tools import delegate_tool, delegate_tool_registry as reg
from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN, _attach_child


def _bare_agent():
    """A bare AIAgent with the interrupt state (the test_interrupt_propagation shape)."""
    from run_agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._interrupt_requested = False
    agent._interrupt_message = None
    agent._hard_interrupt_requested = threading.Event()
    agent._execution_thread_id = None
    agent._interrupt_thread_signal_pending = False
    agent._active_children = []
    agent._active_children_lock = threading.Lock()
    agent.quiet_mode = True
    agent.provider, agent.model, agent._base_url = "claude-apx-0", "claude-opus", "http://localhost:1"
    agent.session_id = "20261008_184838_dbe0955f"
    return agent


class FakeDelegate:
    """``delegate_task`` up to the model call: builds the child, attaches it to the parent through the
    real ``_attach_child``, registers it, then waits until the test releases it or it is interrupted."""

    def __init__(self, final_for):
        self.final_for = final_for   # callable(goal) -> the child's final message when it completes
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.child = None

    def __call__(self, *, goal, parent_agent, **_kw):
        self.calls += 1
        child = _bare_agent()
        sid = f"sa-test-{self.calls}"
        child._subagent_id = sid
        _attach_child(parent_agent, child)
        with reg._active_subagents_lock:
            reg._active_subagents[sid] = {"subagent_id": sid, "goal": goal, "agent": child}
        self.child = child
        self.started.set()
        try:
            deadline = time.monotonic() + 10
            while not self.release.is_set() and not child._interrupt_requested and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            with reg._active_subagents_lock:
                reg._active_subagents.pop(sid, None)
        if child._interrupt_requested:
            res = {"status": "interrupted", "summary": "partial",
                   **({"interrupt_message": child._interrupt_message} if child._interrupt_message else {})}
        else:
            res = {"status": "completed", "summary": self.final_for(goal)}
        return json.dumps({"results": [res]})


def _start(env, entry, fake, parent):
    """The real run_entry (real run_child -> delegate_task seam) on its own loop and thread."""
    env["monkeypatch"].setattr(delegate_tool, "delegate_task", fake)

    async def resolved(*_a, **_k):
        return parent, "fork"

    env["monkeypatch"].setattr(ah, "parent_resolver", resolved)
    th = threading.Thread(target=lambda: asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState())))
    th.start()
    assert fake.started.wait(10), "the child never started"
    return th


def test_stop_model_switch_and_fallback_in_home_do_not_end_the_wake_child(env):
    """/stop (and /queue: the same hard interrupt), the model switch's cache eviction and a provider
    fallback in the home session leave the wake child running; it finishes and its result is delivered."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    parent = _bare_agent()
    fake = FakeDelegate(lambda goal: _verdict(entry, "complete", summary="verified: the PR merged"))
    th = _start(env, entry, fake, parent)

    request_hard_interrupt(parent, _INTERRUPT_REASON_STOP)   # /stop and /queue: run_busy / queue_mgmt
    parent._close_active_children(soft=True)                  # /m: _evict_cached_agent -> release_clients
    parent.provider, parent.model = "claude-alr", "claude-fable"   # a fallback swaps the home's route
    time.sleep(0.2)
    assert parent._interrupt_requested is True, "the home agent itself was stopped"
    assert fake.child not in parent._active_children
    assert fake.child._interrupt_requested is False, "the home's stop reached the wake child"

    fake.release.set()
    th.join(10)
    assert not th.is_alive()
    assert fake.calls == 1
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and claim.get("outcome") != "failed"
    assert not any("boomerang-wake failed" in s for s in env["adapter"].sent)
    [turn] = env["adapter"].handled
    assert f"child completed {tid}" in turn.text and "verified: the PR merged" in turn.text


def test_explicit_child_stop_ends_it_with_its_reason_and_keeps_the_wake(env):
    """Only a stop of the child itself ends it (delegate_task action=stop -> interrupt_subagent). It is
    not re-run, the claim records why, and the original card wake still reaches the home."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    fake = FakeDelegate(lambda goal: _verdict(entry, "complete"))
    th = _start(env, entry, fake, _bare_agent())

    assert reg.interrupt_subagent(fake.child._subagent_id)
    th.join(10)
    assert not th.is_alive()
    assert fake.calls == 1, "an explicit stop must not be re-run"
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["outcome"] == "failed"
    assert claim["reason"] == f"child interrupted: Interrupted via TUI ({fake.child._subagent_id})"
    assert [t.text for t in env["adapter"].handled] == [entry["wake_text"]]


def test_interrupted_child_is_rerun_once_with_its_reason_recorded(env):
    """A child interrupted by anything but an explicit stop or the gateway's own stop runs once more;
    the first cause stays on the claim and the second run's result is delivered."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    outcomes = [("interrupted", "provider watchdog"),
                ("completed", _verdict(entry, "complete", summary="verified on the re-run"))]
    calls = []

    async def resolved(*_a, **_k):
        return object(), "fork"

    env["monkeypatch"].setattr(ah, "parent_resolver", resolved)
    env["monkeypatch"].setattr(ah, "run_child", lambda parent, goal, mode: calls.append(goal) or outcomes.pop(0))
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert len(calls) == 2
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["interrupt_reason"] == "provider watchdog"
    assert claim.get("outcome") != "failed"
    [turn] = env["adapter"].handled
    assert "verified on the re-run" in turn.text


@pytest.mark.parametrize("final", ["Interrupted via TUI (sa-0-1)", _INTERRUPT_REASON_GATEWAY_RESTART])
def test_explicit_and_restart_interrupts_are_not_rerun(env, final):
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    calls = []

    async def resolved(*_a, **_k):
        return object(), "fork"

    env["monkeypatch"].setattr(ah, "parent_resolver", resolved)
    env["monkeypatch"].setattr(ah, "run_child", lambda parent, goal, mode: calls.append(goal) or ("interrupted", final))
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    assert len(calls) == 1


def test_attach_child_skips_the_parent_list_only_when_detached():
    parent = _bare_agent()
    request_hard_interrupt(parent, _INTERRUPT_REASON_STOP)   # a stop already pending on the parent
    attached, detached = _bare_agent(), _bare_agent()
    _attach_child(parent, attached)
    grandchild = _bare_agent()
    token = DETACHED_FROM_PARENT_TURN.set(parent)
    try:
        _attach_child(parent, detached)
        # Prism de0b159cc1a1: the flag is still set on the wake child's own run; its subagents stay its own.
        _attach_child(detached, grandchild)
    finally:
        DETACHED_FROM_PARENT_TURN.reset(token)
    assert parent._active_children == [attached]
    assert attached._interrupt_requested is True and detached._interrupt_requested is False
    assert detached._active_children == [grandchild]


def test_shutdown_still_interrupts_wake_children_with_its_reason(monkeypatch):
    """Detached from the parent, a wake child gets the shutdown's reason from the gateway directly, so
    its claim stays open for the next boot (t_abf5cae7); an ordinary subagent is left to its own owner."""
    wake, other = _bare_agent(), _bare_agent()
    with reg._active_subagents_lock:
        reg._active_subagents["sa-w"] = {"subagent_id": "sa-w", "goal": ah.GOAL + " card t_x", "agent": wake}
        reg._active_subagents["sa-o"] = {"subagent_id": "sa-o", "goal": "summarise the log", "agent": other}
    try:
        assert ah.interrupt_wake_children(SimpleNamespace(), _INTERRUPT_REASON_GATEWAY_RESTART) == 1
    finally:
        with reg._active_subagents_lock:
            reg._active_subagents.pop("sa-w", None)
            reg._active_subagents.pop("sa-o", None)
    assert wake._interrupt_message == _INTERRUPT_REASON_GATEWAY_RESTART and wake._hard_interrupt_requested.is_set()
    assert other._interrupt_requested is False


def test_explicit_stop_of_an_overridden_child_starts_no_fallback_child(monkeypatch):
    """Prism 29f5475ef2ee: an explicitly stopped child on a wake-model override is not re-run on the
    parent's route either (t_54bbaca0's fallback); only the one child ran."""
    from gateway.kanban_wake_child_route import CURRENT_ROUTE

    calls = []
    monkeypatch.setattr(ah, "_run_child_once", lambda parent, goal, mode, route: calls.append(route)
                        or ("interrupted", f"{reg.EXPLICIT_STOP_PREFIX}sa-0-1)"))
    route = {"label": "x/y", "model": "y", "provider": "x", "fall_back": lambda line: True}
    token = CURRENT_ROUTE.set(route)
    try:
        status, final = ah._run_child_delegate(object(), "goal", "fork")
    finally:
        CURRENT_ROUTE.reset(token)
    assert (status, final) == ("interrupted", "Interrupted via TUI (sa-0-1)")
    assert len(calls) == 1 and "fell_back" not in route


def test_wake_child_after_the_shutdown_sweep_is_interrupted_or_never_starts(monkeypatch):
    """Prism 7f53f6051b6a: a wake child that registers after the shutdown's sweep gets the shutdown's
    reason from its watcher, and a child (or the one re-run) not started yet does not start."""
    runner = SimpleNamespace()
    assert ah.interrupt_wake_children(runner, _INTERRUPT_REASON_GATEWAY_RESTART) == 0   # nothing live at the sweep
    calls = []
    monkeypatch.setattr(ah, "run_child", lambda *a: calls.append(a) or ("completed", "x"))
    entry = {"key": "k", "delegation_id": "del-late-1"}
    assert asyncio.run(ah._run_child_watched(runner, entry, None, object(), "fork")) == (
        "interrupted", _INTERRUPT_REASON_GATEWAY_RESTART)
    assert calls == []

    late = _bare_agent()
    with reg._active_subagents_lock:
        reg._active_subagents["sa-late"] = {"subagent_id": "sa-late", "goal": f"{ah.GOAL} del-late-1", "agent": late}
    try:
        asyncio.run(asyncio.wait_for(ah._note_child_session(entry, None, runner), 5))
    finally:
        with reg._active_subagents_lock:
            reg._active_subagents.pop("sa-late", None)
    assert late._interrupt_message == _INTERRUPT_REASON_GATEWAY_RESTART and late._hard_interrupt_requested.is_set()
