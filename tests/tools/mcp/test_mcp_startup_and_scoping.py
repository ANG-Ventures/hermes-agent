"""MCP tools across the two boot events that hid them from a gateway's first sessions (t_e6258634)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent import secret_scope
from agent.tool_snapshot import _def_name
from agent.turn_context import _refresh_mcp_tools_between_turns
from tests.tools.mcp.fixtures import RunningFakeHttpMcpServer, reset_mcp_state
from tools.mcp.manager import await_startup_servers, discover_mcp_tools, mcp_servers_ready, startup_discovery_pass
from tools.schemas import get_tool_definitions
from tui_gateway import launch_profile_policy

TOOL = "mcp__house__write_item"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with reset_mcp_state():
        yield tmp_path
    secret_scope.set_multiplex_active(False)


def _configure(home, url: str) -> None:
    (home / "config.yaml").write_text(
        f"mcp_servers:\n  house:\n    url: {url}\n    trust: full\nmcp_discovery_timeout: 0.3\n"
        "tools:\n  tool_search:\n    enabled: 'off'\n",
        encoding="utf-8")


def _offered() -> set[str]:
    return {_def_name(t) for t in get_tool_definitions(["house"], quiet_mode=True)}


def _agent():
    return SimpleNamespace(enabled_toolsets=["house"], disabled_toolsets=None, tools=[], valid_tool_names=set(),
                           session_id="s1", _tool_snapshot_generation=-1)


def test_turning_on_profile_scoping_keeps_the_launch_profiles_connected_tools(home, monkeypatch) -> None:
    monkeypatch.setattr(launch_profile_policy, "capture_launch_env", dict)
    with RunningFakeHttpMcpServer() as server:
        _configure(home, server.url)
        discover_mcp_tools()
        assert TOOL in _offered()
        launch_profile_policy.activate_multi_profile_hosting()
        launch_profile_policy.activate_multi_profile_hosting()  # every routed request calls it again
        assert mcp_servers_ready() == ["house"]
        assert TOOL in _offered()


def test_a_first_turn_during_startup_discovery_waits_for_the_server(home) -> None:
    with RunningFakeHttpMcpServer() as server:
        _configure(home, server.url)
        with startup_discovery_pass():
            late = threading.Timer(0.3, discover_mcp_tools)
            late.start()
            assert await_startup_servers(["house"], 30) == []
            assert TOOL in _offered()
            late.join()


def test_a_server_that_is_not_selected_is_not_waited_for(home) -> None:
    _configure(home, "http://127.0.0.1:9/mcp")
    with startup_discovery_pass():
        assert await_startup_servers(["web"], 30) == []


def test_a_missing_server_is_named_once_and_joins_a_later_turn(home, caplog) -> None:
    with RunningFakeHttpMcpServer() as server:
        _configure(home, server.url)
        agent = _agent()
        with startup_discovery_pass():  # still connecting when the 0.3 s bound ends
            _refresh_mcp_tools_between_turns(agent)
            _refresh_mcp_tools_between_turns(agent)
        assert TOOL not in agent.valid_tool_names
        named = [m for m in caplog.messages if "starts without the tools of MCP server(s) house" in m]
        assert len(named) == 1, caplog.messages
        discover_mcp_tools()
        _refresh_mcp_tools_between_turns(agent)
        assert TOOL in agent.valid_tool_names
