"""What every profile on one MCP connection must hold after any list change, reconnect or park.

``V(S)`` is profile S's filter applied to the server's current list: registry name -> exact MCP name, a name two
listed tools normalize onto left out (``_resolve_name_collisions``). A registry name belongs to one exact MCP tool:
``read_file`` taking over from ``read-file`` is one tool removed and another added. After every change:

* every profile's registry == ``V(profile)``, and every handler calls the exact tool its name stands for;
* a parked profile has nothing registered; what it gets back is only what the server still lists. A borrower's
  return waits for its next call or discovery, which re-checks its grant;
* a running conversation's ``tools[]`` == ``V(profile)`` with that tool's schema; while its profile is unregistered,
  the tools it already had that will come back;
* a call the conversation wrote for one tool never runs another, whenever it is made.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.background_review import _inherit_parent_tool_surface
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
from tools.calls import handle_function_call
from tools.mcp import models as mcp_models
from tools.mcp.manager import discover_mcp_tools
from tools.mcp.runtime import (
    reconcile_mcp_servers_with_config,
    reconnect_mcp_server,
    refresh_live_mcp_server_tools,
)
from tools.registry import registry

DASH, UNDER = "read-file", "read_file"  # one registry name
ALL = None
NO_SERVER = "no server"  # the profile does not configure the server at all
# (owner's include, borrower's include). An empty include counts as an absent one when connections are matched, so
# "owner-none" shares as it stands. "disjoint" is an owner that edited its list after the borrower joined.
FILTERS = {
    "owner-only": (ALL, NO_SERVER),
    "same": (ALL, ALL),
    "disjoint": ([DASH, "item"], [UNDER, "other"]),
    "owner-none": ([], ALL),
}
EVENTS = (
    "list-changed",  # the server announces its new list
    "reconnect",  # it restarts; the reconnect's list is the only notice
    "park",  # it is down for long, changes, and comes back by itself
    "park-owner-call",  # ... and comes back because the owner's conversation calls a tool
    "park-borrower-call",
    "list-changed-then-park",  # announced, but no conversation refreshes before the outage
)
CHANGES = {
    "unchanged": ([DASH, "item", "other"], [DASH, "item", "other"]),
    "removed": ([DASH, "item", "other"], ["item"]),
    "added": (["item"], [DASH, "item", "other"]),
    "replaced": ([DASH, "item", "other"], [UNDER, "item", "other"]),
    "second-tool-takes-the-name": ([DASH, "item", "other"], [DASH, UNDER, "item", "other"]),
    "one-of-two-goes": ([DASH, UNDER, "item", "other"], [UNDER, "item", "other"]),
    "all-gone": ([DASH, "item"], []),
}


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def _registry_name(raw: str) -> str:
    return f"mcp__shared__{raw.replace('-', '_')}"


def _view(include: list | str | None, listed: list) -> dict[str, str]:
    allowed = [raw for raw in listed if include is None or raw in include]
    names = [_registry_name(raw) for raw in allowed]
    return {name: raw for name, raw in zip(names, allowed) if names.count(name) == 1}


def _origins(view: dict[str, str]) -> dict[str, str]:
    return {name: f"tool {raw!r}" for name, raw in view.items()}


def _config(url: str, include: list | str | None, *, tool_search: str = "off") -> str:
    tail = f"tools:\n  tool_search:\n    enabled: '{tool_search}'\n"
    if include == NO_SERVER:
        return tail
    include_line = "" if include is None else f"include: {json.dumps(include)}, "
    return (f"mcp_servers:\n  shared:\n    url: {url}\n    trust: full\n"
            f"    tools: {{{include_line}resources: false, prompts: false}}\n{tail}")


def _serve(srv, listed: list) -> None:
    srv._mcp._tool_manager._tools.clear()
    for raw in listed:
        srv._mcp.tool(name=raw, description=f"exactly {raw}")(lambda raw=raw: f"ran {raw}")


class _Profile:
    """One profile and one running conversation in it."""

    def __init__(self, home, include):
        self.home, self.include = home, include
        self.known: dict[str, str] = {}  # the tools its conversation has: registry name -> exact MCP name
        self.agent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=["mcp-shared"],
                                     disabled_toolsets=None, _tool_snapshot_generation=-1)

    def call(self, name: str, *, bridge: bool = False) -> dict:
        target, args = ("tool_call", {"calls": [{"name": name, "arguments": {}}]}) if bridge else (name, {})
        with scoped_home(self.home):
            return json.loads(handle_function_call(
                target, args, enabled_tools=sorted(self.agent.valid_tool_names), enabled_toolsets=["mcp-shared"],
                tool_origins=self.agent._tool_origins))

    def registered_names(self) -> list[str]:
        with scoped_home(self.home):
            return registry.get_tool_names_for_toolset("mcp-shared")

    def still_known(self, listed: list) -> dict[str, str]:
        """What its conversation keeps while nothing is registered: the same exact tools, if they will come back."""
        returning = _view(self.include, listed)
        return {name: raw for name, raw in self.known.items() if returning.get(name) == raw}

    def call_everything_it_knows(self, step: str) -> None:
        """Before its next refresh: each call runs the tool it was written for, or none."""
        for name, raw in self.known.items():
            result = self.call(name)
            assert result.get("result") == f"ran {raw}" or "error" in result, (step, name, result)

    def check(self, step: str, *, registered: dict, known: dict | None = None) -> None:
        self.known = registered if known is None else known
        with scoped_home(self.home):
            entries = [registry.get_entry(name) for name in registry.get_tool_names_for_toolset("mcp-shared")]
            assert {entry.name: entry.origin for entry in entries} == _origins(registered), step
            _refresh_mcp_tools_between_turns(self.agent)
        sent = {_def_name(tool): tool["function"]["description"] for tool in self.agent.tools}
        assert sent == {name: f"exactly {raw}" for name, raw in self.known.items()}, step
        assert self.agent.valid_tool_names == set(self.known), step
        for name, raw in registered.items():
            assert self.call(name).get("result") == f"ran {raw}", step


def _reconnect(srv, task, owner_home) -> None:
    lists = srv.faults.methods_seen.count("tools/list")
    with scoped_home(owner_home):
        assert reconnect_mcp_server("shared")
    wait_until(lambda: srv.faults.methods_seen.count("tools/list") > lists and task._ready.is_set(),
               timeout=10.0, what="reconnected and listed tools")


def _park(task, owner_home) -> None:
    task._session_proven = task._was_parked = False
    task._reconnect_retries = mcp_models._MAX_RECONNECT_RETRIES
    with scoped_home(owner_home):
        assert reconnect_mcp_server("shared")
    wait_until(lambda: task._was_parked and task.session is None and not task._registered_tool_names,
               timeout=5.0, what="parked")


def _announce(owner_home) -> None:
    with scoped_home(owner_home):
        refresh_live_mcp_server_tools()


class _Shared:
    """Two profiles on one connection, each with a running conversation."""

    def __init__(self, srv, home, filters: str):
        self.srv, self.filters = srv, filters
        owner_filter, borrower_filter = FILTERS[filters]
        first_filter = borrower_filter if filters == "disjoint" else owner_filter
        home.mkdir()
        self.owner_home, self.borrower_home, self.borrower_scope, key, self.task = connect_shared_http_server(
            home, _config(srv.url, first_filter), _config(srv.url, borrower_filter), prefix="table")
        assert mcp_models.get_runtime_store().servers == {key: self.task}  # one connection
        if first_filter != owner_filter:
            (self.owner_home / "config.yaml").write_text(_config(srv.url, owner_filter), encoding="utf-8")
            with scoped_home(self.owner_home):
                reconcile_mcp_servers_with_config()
        self.owner = _Profile(self.owner_home, owner_filter)
        self.borrower = _Profile(self.borrower_home, borrower_filter)

    def check_records(self, *, parked: dict, listed: list) -> None:
        """What the connection remembers per profile holds only tools the server offers."""
        assert self.task._parked_tool_names == _origins(parked)
        for borrower in self.task._borrowers.values():
            assert borrower.tools == _origins(_view(self.borrower.include, listed))

    def change(self, event: str, before: list, after: list, step: str) -> None:
        srv, task, owner, borrower = self.srv, self.task, self.owner, self.borrower
        if "park" in event:
            if event == "list-changed-then-park":
                _serve(srv, after)
                _announce(self.owner_home)
            _park(task, self.owner_home)
            listed = after if event == "list-changed-then-park" else before
            self.check_records(parked=_view(owner.include, listed), listed=listed)
            for profile in (owner, borrower):
                profile.check(f"{step}: parked", registered={}, known=profile.still_known(listed))
        _serve(srv, after)
        if event == "list-changed":
            _announce(self.owner_home)
        elif not event.endswith("-call"):
            _reconnect(srv, task, self.owner_home)
        for profile in (borrower, owner) if event == "park-borrower-call" else (owner, borrower):
            profile.call_everything_it_knows(step)
        if task.session is None:  # nobody had a tool to wake it with
            _reconnect(srv, task, self.owner_home)

        owner.check(f"{step}: after", registered=_view(owner.include, after))
        if "park" in event:
            if self.filters != "disjoint" and not borrower.registered_names():
                borrower.check(f"{step}: back, grant not checked yet", registered={}, known=borrower.still_known(after))
            with scoped_home(self.borrower_home):
                discover_mcp_tools()  # "disjoint": the configs differ now, so this ends the sharing
        borrower.check(f"{step}: after", registered=_view(borrower.include, after))
        self.check_records(parked={}, listed=after)


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("filters", FILTERS)
def test_every_profile_matches_the_servers_list(tmp_path, filters: str, event: str) -> None:
    with multiplex_profiles(), RunningFakeHttpMcpServer() as srv:
        shared = None
        for number, (change, (before, after)) in enumerate(CHANGES.items()):
            step = f"{filters}/{event}/{change}"
            _serve(srv, before)
            if shared is None or (filters == "disjoint" and "park" in event):  # a park ended that sharing
                with reset_mcp_state():
                    pass
                shared = _Shared(srv, tmp_path / str(number), filters)
            else:  # the same two conversations go on
                _announce(shared.owner_home)
            assert bool(shared.task._borrowers) is (filters != "owner-only")
            for profile in (shared.owner, shared.borrower):
                profile.check(f"{step}: before", registered=_view(profile.include, before))
            shared.change(event, before, after, step)


@pytest.mark.parametrize("event", ["list-changed", "park-borrower-call"])
def test_a_deferred_tool_must_be_described_again_after_it_was_replaced(tmp_path, event: str) -> None:
    """Behind Tool Search the schema the model used is in its history, not in ``tools[]``."""
    name = _registry_name(DASH)
    with multiplex_profiles(), RunningFakeHttpMcpServer() as srv:
        _serve(srv, [DASH])
        config = _config(srv.url, ALL, tool_search="on")
        owner_home, borrower_home, _, _, task = connect_shared_http_server(tmp_path, config, config, prefix="deferred")
        borrower = _Profile(borrower_home, ALL)
        with scoped_home(borrower_home):
            _refresh_mcp_tools_between_turns(borrower.agent)
        assert name not in borrower.agent.valid_tool_names
        assert borrower.call(name, bridge=True)["result"] == f"ran {DASH}"

        if event == "park-borrower-call":
            _park(task, owner_home)
        _serve(srv, [UNDER])
        if event == "list-changed":
            _announce(owner_home)
        assert "different one" in borrower.call(name, bridge=True)["error"]
        with scoped_home(borrower_home):
            _refresh_mcp_tools_between_turns(borrower.agent)  # a new turn alone shows the model nothing
            assert "different one" in borrower.call(name, bridge=True)["error"]
            described = json.loads(handle_function_call(
                "tool_describe", {"names": [name]}, enabled_toolsets=["mcp-shared"],
                enabled_tools=sorted(borrower.agent.valid_tool_names), tool_origins=borrower.agent._tool_origins))
        assert described["tools"][name]["description"] == f"exactly {UNDER}"
        assert borrower.call(name, bridge=True)["result"] == f"ran {UNDER}"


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
        sent = {_def_name(tool): tool["function"]["description"] for tool in rebuilt.agent.tools}
        assert sent[_registry_name(UNDER)] == f"exactly {UNDER}"  # already on the first request, before any refresh
        rebuilt.check("restored", registered=_view(ALL, [UNDER, "item"]))


def test_a_fork_knows_which_tools_its_copied_schemas_were_written_for() -> None:
    """A same-model fork sends its parent's ``tools[]``, which may be older than the registry it was built from."""
    name = _registry_name(DASH)
    parent = SimpleNamespace(tools=[], _tool_origins=_origins({name: DASH}))
    fork = SimpleNamespace(tools=[], _tool_origins=_origins({name: UNDER}))
    _inherit_parent_tool_surface(fork, parent)
    assert fork._tool_origins == parent._tool_origins
    fork._tool_origins[name] = "changed in the fork"
    assert parent._tool_origins == _origins({name: DASH})
