"""An ungranted top-level delegate_task from an ACP session must hand its result to that session (t_09a0e73f).

Nothing under acp_adapter drains ``process_registry.completion_queue``, so a detached (background) delegation
result had no consumer: the call returned a handle and the child's result never reached the editor. ACP now
declares itself stateless for delegation only, so the model's background call joins inline and the result is
the tool result of the same turn. Background processes (``terminal`` notify) and the gateway are unchanged.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import agent.subagents.spawn as dt
from acp_adapter.server import HermesACPAgent
from tests.tools.test_delegate_cron_sync_fallback import _make_real_child
from tools.registry import registry


@pytest.fixture(autouse=True)
def _not_a_kanban_worker(monkeypatch):
    # A kanban worker env forces inline delegation on its own; the fault is about a plain ACP session.
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)


def _parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "acp-sess-1"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._session_db = None
    return parent


def test_acp_ungranted_delegate_task_result_reaches_the_acp_session(monkeypatch, tmp_path):
    child = _make_real_child()
    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None,
             "api_mode": None, "command": None, "args": None}
    monkeypatch.setattr(dt, "_build_child_agent", lambda **kw: child)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    dispatched = []
    monkeypatch.setattr("agent.subagents.background.dispatch_async_delegation_batch",
                        lambda *a, **k: dispatched.append(k) or {"status": "dispatched", "delegation_id": "d1"})

    parent = _parent()
    seen: dict = {}

    def run_conversation(**kwargs):
        # The model's call, as the registry dispatches it: no grant => background chosen for the model.
        seen["out"] = registry.dispatch("delegate_task", {"goal": "do trivial work and finish"},
                                        parent_agent=parent)
        return {"final_response": "", "messages": []}

    acp_agent = HermesACPAgent(session_manager=MagicMock())
    state = SimpleNamespace(agent=SimpleNamespace(_on_session_title=None, run_conversation=run_conversation),
                            cwd=str(tmp_path), history=[])
    loop = asyncio.new_event_loop()
    try:
        acp_agent._run_agent_turn(state=state, session_id="acp-sess-1", user_text="go", user_content="go",
                                  conn=None, loop=loop, approval_cb=None, edit_approval_requester=None)
    finally:
        loop.close()

    assert dispatched == [], "an ACP delegation was detached to a queue nothing under acp_adapter drains"
    out = json.loads(seen["out"])
    assert [r["status"] for r in out["results"]] == ["completed"]
    assert out["results"][0]["summary"] == "child work done"


def test_acp_binding_leaves_other_async_capabilities_and_gateway_unchanged(tmp_path):
    from gateway.session_context import (
        async_delivery_supported, clear_session_vars, delegation_async_supported, set_session_vars,
    )

    seen = {}

    def run_conversation(**kwargs):
        seen["acp"] = (async_delivery_supported(), delegation_async_supported())
        return {"final_response": "", "messages": []}

    acp_agent = HermesACPAgent(session_manager=MagicMock())
    state = SimpleNamespace(agent=SimpleNamespace(_on_session_title=None, run_conversation=run_conversation),
                            cwd=str(tmp_path), history=[])
    loop = asyncio.new_event_loop()
    try:
        acp_agent._run_agent_turn(state=state, session_id="s1", user_text="hi", user_content="hi",
                                  conn=None, loop=loop, approval_cb=None, edit_approval_requester=None)
    finally:
        loop.close()

    # Delegation only: terminal notify / cron keep reading async_delivery_supported() as before.
    assert seen["acp"] == (True, False)
    # The declaration does not leak out of the ACP turn, and a gateway-style binding is untouched.
    assert delegation_async_supported() is True
    tokens = set_session_vars(platform="discord", session_key="agent:main:discord:1", session_id="g1")
    try:
        assert (async_delivery_supported(), delegation_async_supported()) == (True, True)
    finally:
        clear_session_vars(tokens)
    tokens = set_session_vars(platform="api_server", async_delivery=False)
    try:
        assert delegation_async_supported() is False
    finally:
        clear_session_vars(tokens)


def test_acp_delegation_declaration_survives_a_failed_session_binding(monkeypatch, tmp_path):
    """The stateless-for-delegation declaration is its own binding (t_02b39be4): if ``set_session_vars`` raises,
    ``_bind_guarded`` skips only the session vars and an ungranted delegate_task still returns inline."""
    import gateway.session_context as sc

    def _boom(**_kw):
        raise RuntimeError("session vars unavailable")

    monkeypatch.setattr(sc, "set_session_vars", _boom)
    child = _make_real_child()
    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None,
             "api_mode": None, "command": None, "args": None}
    monkeypatch.setattr(dt, "_build_child_agent", lambda **kw: child)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    dispatched = []
    monkeypatch.setattr("agent.subagents.background.dispatch_async_delegation_batch",
                        lambda *a, **k: dispatched.append(k) or {"status": "dispatched", "delegation_id": "d1"})

    parent = _parent()
    seen: dict = {}

    def run_conversation(**kwargs):
        seen["out"] = registry.dispatch("delegate_task", {"goal": "do trivial work and finish"},
                                        parent_agent=parent)
        return {"final_response": "", "messages": []}

    acp_agent = HermesACPAgent(session_manager=MagicMock())
    state = SimpleNamespace(agent=SimpleNamespace(_on_session_title=None, run_conversation=run_conversation),
                            cwd=str(tmp_path), history=[])
    loop = asyncio.new_event_loop()
    try:
        acp_agent._run_agent_turn(state=state, session_id="acp-sess-1", user_text="go", user_content="go",
                                  conn=None, loop=loop, approval_cb=None, edit_approval_requester=None)
    finally:
        loop.close()

    assert dispatched == [], "a failed session binding let an ACP delegation detach again"
    out = json.loads(seen["out"])
    assert [r["status"] for r in out["results"]] == ["completed"]
    assert sc.delegation_async_supported() is True, "the declaration leaked past the ACP turn"


def test_dispatch_shim_wake_target_honours_the_delegation_declaration():
    """Pins ``delegate_tool_dispatch._resolve_async_wake_sid`` (the shim the api_delegation eval probes call) to
    ``delegation_async_supported()``: an ACP-style declaration with async delivery still on answers inline (None),
    not push (""). Mutant N4 on #757 (back to ``async_delivery_supported()``) survived without this."""
    from gateway.session_context import (
        _SESSION_DELEGATION_ASYNC, async_delivery_supported, declare_stateless_for_delegation,
    )
    from agent.subagents.batch import _resolve_async_wake_sid

    assert _resolve_async_wake_sid("") == ""
    token = declare_stateless_for_delegation()
    try:
        assert async_delivery_supported() is True
        assert _resolve_async_wake_sid("") is None
    finally:
        _SESSION_DELEGATION_ASYNC.reset(token)
