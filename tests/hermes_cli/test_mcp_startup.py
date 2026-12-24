"""Regression tests for bounded/lazy CLI MCP startup."""

from __future__ import annotations

from argparse import Namespace
from contextlib import nullcontext
import sys
import threading
import types

import pytest

from hermes_cli import main as main_mod
from hermes_cli import mcp_startup


@pytest.fixture(autouse=True)
def _reset_mcp_startup_state():
    saved_started = mcp_startup._mcp_discovery_started
    saved_thread = mcp_startup._mcp_discovery_thread
    try:
        mcp_startup._mcp_discovery_started = set()
        mcp_startup._mcp_discovery_thread = {}
        yield
    finally:
        thread = mcp_startup._current_home_thread()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        mcp_startup._mcp_discovery_started = saved_started
        mcp_startup._mcp_discovery_thread = saved_thread


def _agent_args(**overrides) -> Namespace:
    base = {
        "accept_hooks": False,
        "command": "chat",
        "cron_command": None,
        "gateway_command": None,
        "mcp_action": None,
        "tui": False,
    }
    base.update(overrides)
    return Namespace(**base)


def test_prepare_agent_startup_backgrounds_blocking_mcp_for_rl(monkeypatch):
    """``hermes rl`` builds its agent in this process: discovery runs off-thread, never blocking.
    (Chat turns run in the gateway.)"""
    stop = threading.Event()
    calls = {"mcp": 0}
    # ORDERING WITNESSES — replace `assert elapsed < 0.2`. The bound made the
    # OS scheduler part of the assertion; the fact it stood in for is that
    # discovery is still *inside* its blocking call when
    # _prepare_agent_startup() returns (i.e. it did not run inline).
    entered = threading.Event()
    discover_returned = threading.Event()

    def _blocking_discover():
        calls["mcp"] += 1
        entered.set()
        try:
            # Finite: if discovery ever runs INLINE, the caller unblocks here
            # and the `discover_returned` witness below fails fast instead of
            # wedging the suite forever.
            stop.wait(timeout=10.0)
        finally:
            discover_returned.set()

    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.config",
        types.SimpleNamespace(
            read_raw_config=lambda: {"mcp_servers": {"demo": {"transport": "stdio"}}},
            load_config=dict,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "agent.shell_hooks",
        types.SimpleNamespace(register_from_config=lambda *_a, **_k: None),
    )
    # Stub mcp_oauth so the background thread doesn't pay the real (cold,
    # ~0.75s) ``tools.mcp.auth`` import before calling discovery. This test
    # asserts the *backgrounding contract* (main thread returns fast, discovery
    # runs off-thread), not OAuth suppression — the unrelated import latency
    # would otherwise blow the polling deadline on a loaded CI runner.
    monkeypatch.setitem(
        sys.modules,
        "tools.mcp.auth",
        types.SimpleNamespace(suppress_interactive_oauth=lambda: nullcontext()),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.mcp.manager",
        types.SimpleNamespace(discover_mcp_tools=_blocking_discover),
    )

    try:
        main_mod._prepare_agent_startup(_agent_args(command="rl"))
        assert not discover_returned.is_set(), (
            "_prepare_agent_startup blocked on MCP discovery — it ran inline "
            "instead of on the background thread"
        )
        assert entered.wait(timeout=10.0), "discovery never ran off-thread"
        assert calls["mcp"] == 1
        assert not discover_returned.is_set()
        thread = mcp_startup._current_home_thread()
        assert thread is not None
        assert thread.is_alive()
    finally:
        stop.set()


@pytest.mark.parametrize("command", [None, "chat"])
def test_kanban_worker_discovers_its_own_mcp_servers_and_plugins(monkeypatch, command):
    """A kanban worker runs its turn in its own process (operator ruling 2026-12-22), so nothing else
    loads the plugins and MCP servers its agent needs."""
    calls = []
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_00000000")
    monkeypatch.setattr(main_mod, "_resolve_use_tui", lambda _args: False)
    monkeypatch.setattr(mcp_startup, "start_background_mcp_discovery", lambda **_kwargs: calls.append("mcp"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins", types.SimpleNamespace(
        discover_plugins=lambda: None, start_background_plugin_discovery=lambda: calls.append("plugins")))
    monkeypatch.setattr("agent.shell_hooks.register_from_config", lambda *_a, **_k: calls.append("hooks"))
    monkeypatch.setattr("agent.outbound_webhooks.register_from_config", lambda *_a, **_k: None)
    main_mod._prepare_agent_startup(_agent_args(command=command))
    assert calls == ["plugins", "mcp", "hooks"]
