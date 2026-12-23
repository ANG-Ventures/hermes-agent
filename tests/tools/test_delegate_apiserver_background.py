"""delegate_task(background=true) on stateless API-server sessions.

Previously async_delivery_supported()=False forced SYNCHRONOUS execution for
every background dispatch on the API server, blocking the whole turn. Now
that background completions can wake the originating session via the
/v1/chat/completions self-post (gateway/wake.py), a session-continuable
turn (raw session id bound as the api_server chat_id) dispatches async; only
session-id-less one-shot requests keep the sync fallback.

The wake target must be captured from the request-scoped chat_id binding,
NOT from HERMES_SESSION_ID: constructing a child agent calls
set_current_session_id(child.session_id), clobbering the HERMES_SESSION_ID
ContextVar and os.environ with the subagent's internal id before the
dispatch code reads it — the fake child build below reproduces that clobber.
"""

import json
import time
from unittest.mock import MagicMock

import pytest

from gateway.session_context import set_session_vars
from terminal_backends.process_registry import process_registry


@pytest.fixture(autouse=True)
def _clean_queue_and_context(monkeypatch):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    while not process_registry.completion_queue.empty():
        try:
            process_registry.completion_queue.get_nowait()
        except Exception:
            break
    yield
    # Restore ContextVars to the pristine "never set" sentinel rather than
    # clear_session_vars()'s explicit-"" state, which would mask env vars for
    # unrelated tests running later in the same worker.
    import gateway.session_context as sc

    for var in sc._VAR_MAP.values():
        var.set(sc._UNSET)
    sc._SESSION_ASYNC_DELIVERY.set(sc._UNSET)
    sc._SESSION_HISTORY_DELIVERY.set(sc._UNSET)
    # set_current_session_id (invoked by the clobber-reproducing fake child
    # build) writes os.environ directly — scrub it so it can't leak into
    # other test modules.
    import os

    os.environ.pop("HERMES_SESSION_ID", None)
    while not process_registry.completion_queue.empty():
        try:
            process_registry.completion_queue.get_nowait()
        except Exception:
            break


def _drain_one(timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not process_registry.completion_queue.empty():
            return process_registry.completion_queue.get_nowait()
        time.sleep(0.02)
    return None


def _fake_parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = None
    return parent


def _patch_delegate(monkeypatch):
    import agent.subagents.spawn as dt

    # The child double is also the ``effective_agent`` the fork's
    # ``_build_durable_background_spec`` reads to persist the restart-safe
    # background intent (a FORK feature, absent upstream — this file is
    # upstream-new and its bare ``MagicMock()`` predates it). A bare MagicMock
    # auto-creates a Mock for every attribute the spec reads (``provider``,
    # ``api_mode``, ``reasoning_config``, ``service_tier``, ``providers_*``,
    # ``enabled_toolsets``, …), which is NOT JSON-serializable → the persist
    # raises → delegate_task's "durable persistence unavailable" guard falls
    # back to SYNCHRONOUS execution, and the returned payload is a results
    # block with no ``status`` key. Give the double concrete, serializable
    # values (matching the fork's own SimpleNamespace pattern in
    # tests/tools/test_delegate_restart_recovery.py::_parent) so the durable
    # spec persists and the real background-dispatch path under test runs.
    fake_child = MagicMock()
    fake_child._delegate_role = "leaf"
    fake_child._subagent_id = "s1"
    fake_child.model = "m"
    fake_child.provider = "openrouter"
    fake_child.custom_provider = None
    fake_child.base_url = "https://parent.invalid/v1"
    fake_child.api_mode = "chat_completions"
    fake_child.acp_command = None
    fake_child.acp_args = None
    fake_child.enabled_toolsets = ["file", "terminal"]
    fake_child.reasoning_config = None
    fake_child.fallback_model = None
    fake_child._fallback_chain = []
    fake_child._boomerang_route_source = "delegation-default"
    fake_child._boomerang_route = None
    fake_child.service_tier = None
    fake_child.providers_allowed = None
    fake_child.providers_ignored = None
    fake_child.providers_order = None
    fake_child.provider_sort = None
    fake_child.provider_require_parameters = False
    fake_child.provider_data_collection = None
    fake_child.openrouter_min_coding_score = None
    fake_child.prefill_messages = None
    fake_child.terminal_cwd = "/tmp"

    def fast_child(task_index, goal, child=None, parent_agent=None, **kw):
        return {
            "task_index": 0, "status": "completed", "summary": f"done: {goal}",
            "api_calls": 1, "duration_seconds": 0.1, "model": "m",
            "exit_reason": "completed",
        }

    creds = {
        "model": "m", "provider": None, "base_url": None, "api_key": None,
        "api_mode": None, "command": None, "args": None,
    }
    def clobbering_build_child(**kw):
        # Reproduce what the real _build_child_agent -> AIAgent -> agent_init
        # path does: it synchronizes the child's internal session id into the
        # HERMES_SESSION_ID ContextVar + os.environ, clobbering the spawner's
        # id ~milliseconds before delegate_tool dispatches the batch.
        from gateway.session_context import set_current_session_id

        set_current_session_id("20260715_child1")
        return fake_child

    monkeypatch.setattr(dt, "_build_child_agent", clobbering_build_child)
    monkeypatch.setattr(dt, "_run_single_child", fast_child)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: creds)
    # The children are in-process doubles: pin the in-gateway path (detached runs a real process).
    monkeypatch.setattr(dt, "_get_detached_background", lambda: False)
    return dt


def test_apiserver_session_with_id_dispatches_background(monkeypatch):
    """async_delivery=False + a raw session id (HERMES_SESSION_ID) →
    background dispatch (the completion wakes the session via the
    api_server self-post), NOT the forced-sync fallback."""
    dt = _patch_delegate(monkeypatch)
    monkeypatch.setenv("HERMES_SESSION_ID", "raw-sid-7")
    set_session_vars(
        platform="api_server",
        chat_id="raw-sid-7",
        session_key="raw-sid-7",
        session_id="raw-sid-7",
        session_history_delivery="1",
        async_delivery=False,
    )

    out = dt.delegate_task(
        goal="bg on api_server", context="ctx",
        background=True, parent_agent=_fake_parent(),
    )
    parsed = json.loads(out)
    assert parsed["status"] == "dispatched", parsed
    assert parsed["mode"] == "background"

    evt = _drain_one()
    assert evt is not None
    assert evt["type"] == "async_delegation"
    # The raw session id is stamped so the gateway drain can self-post the
    # wake to the REAL session (session_key alone is the raw id here, which
    # carries no parseable routing metadata). Crucially this is the SPAWNER's
    # id, not the subagent-internal id the child build clobbered
    # HERMES_SESSION_ID with (see clobbering_build_child).
    assert evt["origin_session_id"] == "raw-sid-7"


@pytest.mark.parametrize("history", ["", "1"])
def test_apiserver_background_detaches_only_with_the_history_declaration(monkeypatch, history):
    """Operator ruling 2b (t_02b39be4): an api_server request that did not declare session-history delivery has
    no surface for a later result, so background=true runs INLINE even though a session id is bound. With the
    declaration ("1") it detaches. Binds the turn the way the adapter does."""
    from gateway.platforms.api_server import APIServerAdapter

    dt = _patch_delegate(monkeypatch)
    dispatched = []
    monkeypatch.setattr(
        "agent.subagents.background.dispatch_async_delegation_batch",
        lambda *a, **k: dispatched.append(k) or {"status": "dispatched", "delegation_id": "d1"},
    )
    APIServerAdapter._bind_api_server_session(
        chat_id="a", session_id="a", session_key="a", session_history_delivery=history,
    )
    parsed = json.loads(dt.delegate_task(goal="work", background=True, parent_agent=_fake_parent()))
    if history == "1":
        assert len(dispatched) == 1, parsed
        return
    assert dispatched == [], "a headerless api_server background call was detached"
    assert parsed["results"][0]["status"] == "completed"
    assert parsed["results"][0]["summary"] == "done: work"
    assert "SYNCHRONOUSLY" in parsed["note"]


# ---------------------------------------------------------------------------
# _current_origin_session_id — the clobber-proof origin capture helper
# ---------------------------------------------------------------------------


def test_apiserver_session_without_id_stays_synchronous(monkeypatch):
    """No session id to wake → keep the sync fallback (a detached result
    would never re-enter any conversation)."""
    dt = _patch_delegate(monkeypatch)
    set_session_vars(
        platform="api_server",
        chat_id="",
        session_key="",
        session_id="",
        async_delivery=False,
    )

    out = dt.delegate_task(
        goal="one-shot", context="ctx",
        background=True, parent_agent=_fake_parent(),
    )
    parsed = json.loads(out)
    assert parsed.get("status") != "dispatched", parsed
    assert "SYNCHRONOUSLY" in parsed.get("note", "")
    assert process_registry.completion_queue.empty()
