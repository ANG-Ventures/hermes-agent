"""The ``delegate_task`` dispatch shim answers inline when the session declared itself stateless for delegation.

The three cases that drove ``HermesACPAgent`` in process went with ``acp_adapter.server``: ACP turns now run in the
gateway (tests/acp_adapter/test_gateway_new_cold.py).
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _not_a_kanban_worker(monkeypatch):
    # A kanban worker env forces inline delegation on its own; the fault is about a plain ACP session.
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)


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
