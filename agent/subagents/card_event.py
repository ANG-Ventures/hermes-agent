"""What the route of a card-event helper may do on its own (t_c5b7a0f1).

The gateway moves a helper (``gateway/kanban_boomerang_wake.py``) along ``delegation.boomerang.wake_child.fallback``,
one child per route. Inside one child the ordinary turn has a fallback list and a recovery ladder too, and those are
sized for a chat. For a helper: no flagship model on the list (owner, Discord 1588147975824351354), no other route
after a safety refusal (1555798701384007701), and one recovery cycle when its chain has more routes to try.

A LEAN helper (``delegation.boomerang.wake_child.lean``, t_443be00d) also carries fewer tools and a short skills index.
Both lists are what 1,700 fresh helpers used in the 24 h to 2027-01-01: every tool 2% or more of them called, and every
skill two or more of them loaded, without ``boomerang``, whose rules its brief carries.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from terminal_backends.delegated_child_qos import CARD_EVENT_HELPER

#: The helper has a fallback chain: set by the gateway around its start, and by a helper on a pool host for itself.
HAS_CHAIN: ContextVar[bool] = ContextVar("card_event_helper_has_chain", default=False)
#: Set by the gateway around a helper's start: build it lean. Never set for a fork.
LEAN: ContextVar[bool] = ContextVar("card_event_helper_lean", default=False)

LEAN_TOOLSETS = ("terminal", "file", "code_execution", "skills_read", "context_engine")
#: ``patch`` is under 2% too, but the texts of ``terminal`` and ``execute_code`` name it beside the other file tools.
LEAN_TOOLS = frozenset({"terminal", "process_manage", "read_file", "write_file", "patch", "search_files", "execute_code",
                        "skill_view", "skill_search", "lcm_status"})
LEAN_SKILLS = frozenset({
    "ci-runner-host-lifecycle", "claude-duet", "fork-delegate", "ha-headless-admin-ops", "handle-alerts-and-logs",
    "kanban-operator-sweeps", "kanban-review-handback-operator", "leaked-secret-containment",
    "ppp-affiliation-public-data-screen", "prism-review-ops", "prism-router-standby-ops", "stale-blocked-task-triage",
    "voice-stack-live-seams", "worker-test-gate", "worker-verdict-review"})


def is_helper_of(parent: Any) -> bool:
    """The child being built for ``parent`` is a card-event helper: not a session ask, nor a helper's own subagent."""
    return CARD_EVENT_HELPER.get() and DETACHED_FROM_PARENT_TURN.get() is parent


def without_flagships(rungs: Optional[list]) -> Optional[list]:
    """A fallback list without the entries that name a flagship model."""
    from hermes_cli.model_policy import flagship_model_match

    return [r for r in rungs if not flagship_model_match(r.get("model"), {})] if rungs else rungs


def is_lean(parent: Any) -> bool:
    return LEAN.get() and is_helper_of(parent)


def toolset_cap(parent: Any, cap: Optional[list[str]]) -> Optional[list[str]]:
    """The toolsets a child of ``parent`` is built from. Lean: its route's cap when it has one (``_make_lean`` narrows that
    by tool name), without the delegation toolset, because a lean helper starts no subagents."""
    if not is_lean(parent):
        return cap
    return [name for name in cap if name != "delegation"] or cap if cap else list(LEAN_TOOLSETS)


def without_parent_mcp(parent: Any, resolved: list[str], cap: Optional[list[str]]) -> list[str]:
    """``resolved``, and for a lean helper without the parent's MCP toolsets, which a narrowed child gets by default."""
    return [name for name in resolved if name in cap] if cap and is_lean(parent) else resolved


def limit(child: Any) -> None:
    child._card_event_helper = True   # read by try_activate_fallback
    if LEAN.get():
        _make_lean(child)
    if HAS_CHAIN.get():
        child._auto_recovery_cycles = min(child._auto_recovery_cycles, 1)


def _make_lean(child: Any) -> None:
    """Narrow what the child was built with to LEAN_TOOLS and LEAN_SKILLS. Its toolsets are already its route's cap, so a
    capped helper never gains a tool here; one whose cap holds no lean tool keeps the tools of its cap."""
    from tools.toolsets import agent_tool_surface

    engine = [t for t in child.tools if t["function"]["name"] in child._context_engine_tool_names]
    # Read by agent_tool_drops and agent_tool_surface, so a later tools[] refresh gives the same list. Set empty first:
    # the names to drop come from the full surface, which also holds the tools the search bridge defers.
    child._lean_tool_drops = frozenset()
    surface = [*agent_tool_surface(child, []), *engine]
    tools = [t for t in surface if t["function"]["name"] in LEAN_TOOLS]
    if not tools:
        del child._lean_tool_drops
        return
    child._lean_tool_drops = (frozenset(child.valid_tool_names) | {t["function"]["name"] for t in surface}) - LEAN_TOOLS
    child.tools = tools
    child.valid_tool_names = {t["function"]["name"] for t in tools}
    child._skills_index_only = LEAN_SKILLS   # read at the first prompt build
