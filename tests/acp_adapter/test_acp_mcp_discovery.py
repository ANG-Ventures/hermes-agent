"""Background MCP discovery does not block startup when a server hangs."""

from __future__ import annotations

import sys
import threading
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace

import pytest

from hermes_cli import mcp_startup


def _mod(name: str, **attrs) -> ModuleType:
    module = ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


@pytest.fixture(autouse=True)
def _reset_mcp_startup_state():
    """Ensure each test starts with a clean discovery thread state."""
    saved_started = mcp_startup._mcp_discovery_started
    saved_thread = mcp_startup._mcp_discovery_thread
    mcp_startup._mcp_discovery_started = set()
    mcp_startup._mcp_discovery_thread = {}
    yield
    thread = mcp_startup._current_home_thread()
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    mcp_startup._mcp_discovery_started = saved_started
    mcp_startup._mcp_discovery_thread = saved_thread


def test_acp_background_discovery_does_not_block_startup(monkeypatch):
    """start_background_mcp_discovery must return immediately even if discovery hangs."""
    block = threading.Event()
    # ORDERING WITNESSES — replace `assert elapsed < 0.2`, which made the OS
    # scheduler part of the assertion (a loaded box can miss a 200ms budget
    # with nothing wrong in the code under test). The fact the bound stood in
    # for is: discovery is still *inside* its blocking call at the moment
    # start_background_mcp_discovery() returns. If discovery ran inline, it
    # would have returned before the caller did.
    entered = threading.Event()
    discover_returned = threading.Event()

    def _blocking_discover():
        entered.set()
        try:
            block.wait(timeout=10.0)
        finally:
            # EVERY exit path, so an inline call is always witnessed.
            discover_returned.set()

    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.config",
        _mod(
            "hermes_cli.config",
            read_raw_config=lambda: {"mcp_servers": {"slow": {"url": "https://mcp.example.test"}}},
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.mcp.auth",
        _mod("tools.mcp.auth", suppress_interactive_oauth=lambda: nullcontext()),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.mcp.manager",
        _mod("tools.mcp.manager", discover_mcp_tools=_blocking_discover),
    )

    mcp_startup.start_background_mcp_discovery(
        logger=SimpleNamespace(debug=lambda *_a, **_k: None),
        thread_name="test-acp-discovery",
    )

    assert not discover_returned.is_set(), (
        "start_background_mcp_discovery blocked on discovery — it ran inline "
        "instead of on a background thread"
    )
    thread = mcp_startup._current_home_thread()
    assert thread is not None
    assert thread.is_alive()
    # The witness above is only meaningful if discovery actually started; this
    # keeps the test honest about *where* it ran rather than merely that it
    # hadn't finished.
    assert entered.wait(timeout=10.0), "discovery never ran on the background thread"
    assert not discover_returned.is_set()
    block.set()
    thread.join(timeout=10.0)
    assert discover_returned.wait(timeout=10.0)
