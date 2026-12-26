"""What two profiles sharing one MCP connection must hold after any list change, reconnect or park.

``V(S)`` is profile S's filter applied to the server's current list: registry name -> exact MCP name, a name two
listed tools normalize onto left out. After every settled change:

* owner registry == ``V(owner)``;
* borrower registry == what it held before, minus every tool whose exact MCP name the server no longer lists.
  A park empties it until the borrower's next call or discovery re-checks its grant; then it is ``V(borrower)``;
* a running conversation's ``tools[]`` == its profile's registry, each entry carrying the schema of the exact MCP
  tool a call reaches. While its profile is unregistered it keeps the tools that will come back, and only those.
"""

from __future__ import annotations

import json
from itertools import pairwise
from types import SimpleNamespace

import pytest

from agent.tool_snapshot import _def_name, persist_agent_tool_names, restore_agent_tool_prefix
from agent.turn_context import _refresh_mcp_tools_between_turns
from tests.tools.mcp.fixtures import (
    RunningFakeHttpMcpServer,
    connect_shared_http_server,
    multiplex_profiles,
    reset_mcp_state,
    scoped_home,
)
from tests.waiting import wait_until
from tools.mcp import models as mcp_models
from tools.mcp.manager import discover_mcp_tools, try_revive_parked_tool
from tools.mcp.runtime import (
    reconcile_mcp_servers_with_config,
    reconnect_mcp_server,
    refresh_live_mcp_server_tools,
)
from tools.registry import registry

DASH, UNDER = "read-file", "read_file"  # one registry name
ALL = None
STEPS = (
    [DASH, UNDER, "item"],
    [UNDER, "item"],  # one of the two same-named tools goes
    [DASH, "item"],  # replaced under the same registry name
    [DASH],
    [DASH, "item", "extra"],
    [DASH, UNDER, "extra"],
    [],
    ["item"],
)
# (owner's include, borrower's include). Profiles share a connection only while these lists are equal, and an empty
# list counts as an absent one. Any other pair is an owner that edited its list after the borrower joined; a park
# ends that pair (the borrower's grant check fails), so it is not in the park table.
SHARED = {"same": (ALL, ALL), "same-list": ([DASH, "item"], [DASH, "item"]), "owner-none": ([], ALL)}
EDITED = {"owner-dash": ([DASH, "item"], [UNDER, "item"]), "owner-under": ([UNDER], ALL)}
CASES = [(name, event) for event in ("list_changed", "reconnect", "park")
         for name in (SHARED if event == "park" else SHARED | EDITED)]


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def _registry_name(raw: str) -> str:
    return f"mcp__shared__{raw.replace('-', '_')}"


def _view(include: list | None, listed: list) -> dict[str, str]:
    allowed = [raw for raw in listed if include is None or raw in include]
    names = [_registry_name(raw) for raw in allowed]
    return {name: raw for name, raw in zip(names, allowed) if names.count(name) == 1}


def _config(url: str, include: list | None) -> str:
    include_line = "" if include is None else f"include: {json.dumps(include)}, "
    return (f"mcp_servers:\n  shared:\n    url: {url}\n    trust: full\n"
            f"    tools: {{{include_line}resources: false, prompts: false}}\ntools:\n  tool_search:\n    enabled: 'off'\n")


def _serve(srv, listed: list) -> None:
    srv._mcp._tool_manager._tools.clear()
    for raw in listed:
        srv._mcp.tool(name=raw, description=f"exactly {raw}")(lambda raw=raw: f"ran {raw}")


class _Profile:
    """One profile: its registry and one running conversation, against the model's expectation of both."""

    def __init__(self, home, include):
        self.home, self.include = home, include
        self.agent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=["mcp-shared"],
                                     disabled_toolsets=None, _tool_snapshot_generation=-1)

    def check(self, step: str, *, registered: dict, offered: dict | None = None) -> None:
        offered = registered if offered is None else offered
        with scoped_home(self.home):
            called = {name: json.loads(registry.get_entry(name).handler({}))["result"]
                      for name in registry.get_tool_names_for_toolset("mcp-shared")}
            assert called == {name: f"ran {raw}" for name, raw in registered.items()}, step
            _refresh_mcp_tools_between_turns(self.agent)
        sent = {_def_name(tool): tool["function"]["description"] for tool in self.agent.tools}
        assert sent == {name: f"exactly {raw}" for name, raw in offered.items()}, step
        assert self.agent.valid_tool_names == set(offered), step


def _reconnect(srv, task, owner_home) -> None:
    lists = srv.faults.methods_seen.count("tools/list")
    with scoped_home(owner_home):
        assert reconnect_mcp_server("shared")
    wait_until(lambda: srv.faults.methods_seen.count("tools/list") > lists and task._ready.is_set(),
               timeout=10.0, what="reconnected and listed tools")


def _park(task, owner_home) -> None:
    task._session_proven = task._was_parked = False  # a revived session is unproven until its first call
    task._reconnect_retries = mcp_models._MAX_RECONNECT_RETRIES
    with scoped_home(owner_home):
        assert reconnect_mcp_server("shared")
    wait_until(lambda: task._was_parked and task.session is None and not task._registered_tool_names,
               timeout=5.0, what="parked")


@pytest.mark.parametrize(("filters", "event"), CASES)
def test_every_scope_matches_the_servers_list_after_each_change(tmp_path, filters: str, event: str) -> None:
    owner_filter, borrower_filter = (SHARED | EDITED)[filters]
    with multiplex_profiles(), RunningFakeHttpMcpServer() as srv:
        _serve(srv, STEPS[0])
        owner_home, borrower_home, _, key, task = connect_shared_http_server(
            tmp_path, _config(srv.url, borrower_filter if filters in EDITED else owner_filter),
            _config(srv.url, borrower_filter), prefix=event)
        assert mcp_models.get_runtime_store().servers == {key: task}  # one connection, two views
        if filters in EDITED:
            (owner_home / "config.yaml").write_text(_config(srv.url, owner_filter), encoding="utf-8")
            with scoped_home(owner_home):
                reconcile_mcp_servers_with_config()
        owner, borrower = _Profile(owner_home, owner_filter), _Profile(borrower_home, borrower_filter)
        held = _view(borrower_filter, STEPS[0])
        owner.check("start", registered=_view(owner_filter, STEPS[0]))
        borrower.check("start", registered=held)

        for before, listed in pairwise(STEPS):
            step = f"{filters}/{event}: {before} -> {listed}"
            if event == "park":
                _park(task, owner_home)
                # An outage is not a removal: tools[] is untouched, so the cached prefix survives.
                owner.check(f"{step} (parked)", registered={}, offered=_view(owner_filter, before))
                borrower.check(f"{step} (parked)", registered={}, offered=held)
            _serve(srv, listed)
            if event == "list_changed":
                with scoped_home(owner_home):
                    refresh_live_mcp_server_tools()
            else:
                _reconnect(srv, task, owner_home)
            held = {name: raw for name, raw in held.items() if raw in listed}
            owner.check(step, registered=_view(owner_filter, listed))
            if event != "park":
                borrower.check(step, registered=held)
                continue
            borrower.check(step, registered={}, offered=held)
            with scoped_home(borrower_home):  # its next call, or discovery, re-checks the grant
                for name in sorted(held)[:1]:
                    try_revive_parked_tool(name)
                discover_mcp_tools()
            held = _view(borrower_filter, listed)
            borrower.check(f"{step} (restored)", registered=held)


def test_a_rebuilt_agent_takes_the_replaced_tools_schema(tmp_path) -> None:
    """The session's pin keeps a tool's bytes, not the bytes of another tool that took its registry name."""
    pins: list[dict] = []
    store = SimpleNamespace(update_session_tool_names=lambda _sid, pin: pins.append(json.loads(json.dumps(pin))))
    with multiplex_profiles(), RunningFakeHttpMcpServer() as srv:
        _serve(srv, [DASH, "item"])
        config = _config(srv.url, ALL)
        owner_home, _, _, _, task = connect_shared_http_server(tmp_path, config, config, prefix="pin")
        owner = _Profile(owner_home, ALL)
        owner.agent._session_db, owner.agent.session_id = store, "s1"
        owner.check("start", registered=_view(ALL, [DASH, "item"]))
        with scoped_home(owner_home):
            persist_agent_tool_names(owner.agent)

        _serve(srv, [UNDER, "item"])
        _reconnect(srv, task, owner_home)
        rebuilt = _Profile(owner_home, ALL)
        rebuilt.check("rebuilt", registered=_view(ALL, [UNDER, "item"]))
        with scoped_home(owner_home):
            restore_agent_tool_prefix(rebuilt.agent, pins[-1])
        rebuilt.check("restored", registered=_view(ALL, [UNDER, "item"]))
