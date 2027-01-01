"""t_443be00d: what a card-event helper's request carries, built by the real child builder. Lean: ten tools and the skills
such helpers load. Not lean: the tools and prompt of any other child."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.subagents import card_event
from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from agent.subagents.spawn import _build_child_agent
from agent.system_prompt import build_system_prompt
from agent.skills_index_delta import index_entries
from terminal_backends.delegated_child_qos import CARD_EVENT_HELPER
from hermes_constants import get_hermes_home

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


@pytest.fixture
def parent():
    from run_agent import AIAgent

    for name in ("worker-test-gate", "prism-review-ops", "some-other-skill"):
        skill = get_hermes_home() / "skills" / "ops" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: about {name}\n---\nbody\n", encoding="utf-8")
    agent = AIAgent(model="claude-opus-5-6", provider="anthropic", api_key="synthetic", base_url="http://localhost:1",  # literal-model-ok: a fixture
                    api_mode="anthropic_messages", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=["terminal", "file", "skills", "code_execution", "web", "todo", "context_engine", "mcp-someserver"])
    yield agent
    agent.close()


def _request(parent, *, lean, helper=True, cap=None, config=None):
    """``(child, its system prompt)``."""
    tokens = [(v, v.set(x)) for v, x in ((CARD_EVENT_HELPER, helper), (card_event.LEAN, lean), (DETACHED_FROM_PARENT_TURN, parent))]
    try:
        with patch("agent.subagents.config._load_config", return_value=config or {}):
            child = _build_child_agent(task_index=0, goal="read", context="brief", toolsets=None, model=None, max_iterations=5,
                                       task_count=1, parent_agent=parent, inherit_parent_route=True, route_toolsets=cap)
            prompt = build_system_prompt(child)
    finally:
        for var, token in tokens:
            var.reset(token)
    return child, prompt


def _names(child):
    return {tool["function"]["name"] for tool in child.tools}


def test_a_lean_helper_is_built_with_the_short_tool_list_and_skills_index(parent):
    child, prompt = _request(parent, lean=True)
    try:
        assert not {"tool_search", "tool_call"} & _names(child)   # every tool is called by its name
        assert {"terminal", "process_manage", "read_file", "write_file", "search_files", "execute_code", "skill_view"} <= _names(child)
        assert _names(child) <= card_event.LEAN_TOOLS and child.valid_tool_names == _names(child)
        assert set(child.enabled_toolsets) <= set(card_event.LEAN_TOOLSETS)   # no MCP server of the chat's either
        assert set(index_entries(prompt)) == {"worker-test-gate", "prism-review-ops"}
        assert "about worker-test-gate" in prompt
    finally:
        child.close()


def test_a_tools_refresh_gives_a_lean_helper_nothing_back(parent):
    from agent.tool_snapshot import refresh_agent_mcp_tools

    child, _prompt = _request(parent, lean=True)
    try:
        before = _names(child)
        refresh_agent_mcp_tools(child, content_aware=True)
        assert _names(child) == before
    finally:
        child.close()


def test_a_refresh_does_not_bring_back_a_tool_the_search_bridge_deferred(parent):
    from agent.tool_snapshot import refresh_agent_mcp_tools
    from hermes_cli.config import load_config, save_config

    config = load_config()
    config.setdefault("tools", {})["tool_search"] = {"enabled": "on", "defer": ["skills_list"]}
    save_config(config)
    child, _prompt = _request(parent, lean=True)
    try:
        before = _names(child)
        refresh_agent_mcp_tools(child, content_aware=True)
        assert _names(child) == before and "skills_list" not in before
    finally:
        child.close()


@pytest.mark.parametrize("cap", [["file"], ["file_read"], ["file", "web", "delegation"], ["web"], ["delegation"]])
def test_a_lean_helper_never_gets_a_tool_its_route_does_not_allow(parent, cap):
    """The cap comes first and lean narrows what it leaves; a cap without one lean tool keeps its
    tools. No cap makes a lean helper one that can start subagents."""
    plain, _ = _request(parent, lean=False, cap=cap, config={"max_spawn_depth": 2})
    child, _ = _request(parent, lean=True, cap=cap, config={"max_spawn_depth": 2})
    try:
        allowed = _names(plain)
        assert allowed and "terminal" not in allowed
        assert _names(child) == (allowed & card_event.LEAN_TOOLS or allowed - {"delegate_task"})
        assert child._delegate_role == "leaf" and "mcp-someserver" not in child.enabled_toolsets
    finally:
        plain.close()
        child.close()


def test_a_route_that_allows_only_delegation_is_refused_for_a_lean_helper(parent):
    """It would start with no tool at all, which every other cap is refused for."""
    from agent.subagents.toolsets import route_cap_error

    tokens = [(v, v.set(x)) for v, x in ((CARD_EVENT_HELPER, True), (DETACHED_FROM_PARENT_TURN, parent))]
    try:
        with patch("agent.subagents.config._load_config", return_value={"max_spawn_depth": 2}):
            assert route_cap_error(parent, ["delegation"]) is None
            tokens.append((card_event.LEAN, card_event.LEAN.set(True)))
            assert "none of this route's toolsets (delegation)" in (route_cap_error(parent, ["delegation"]) or "")
            assert route_cap_error(parent, ["delegation", "file"]) is None
    finally:
        for var, token in tokens:
            var.reset(token)


def test_a_lean_helper_that_keeps_its_routes_tools_still_gets_the_short_skills_index(parent, monkeypatch):
    from tools.toolsets import TOOLSETS

    monkeypatch.setitem(TOOLSETS, "skills_listing", {"description": "", "tools": ["skills_list"], "includes": []})
    child, prompt = _request(parent, lean=True, cap=["skills_listing"])
    try:
        assert _names(child) == {"skills_list"}   # no lean tool in the cap
        assert set(index_entries(prompt)) == {"worker-test-gate", "prism-review-ops"}
    finally:
        child.close()


@pytest.mark.parametrize("lean, helper", [(False, True), (True, False)])
def test_every_other_child_is_built_as_before(parent, lean, helper):
    """A helper with the key off, and a child that is no helper while the mark is set (a helper's own subagent)."""
    plain, plain_prompt = _request(parent, lean=False, helper=False)
    child, prompt = _request(parent, lean=lean, helper=helper)
    try:
        assert child.tools == plain.tools and "skill_manage" in _names(child) and "mcp-someserver" in child.enabled_toolsets
        assert prompt == plain_prompt and "some-other-skill" in prompt
    finally:
        plain.close()
        child.close()
