"""What the route of a card-event helper may do on its own (t_c5b7a0f1).

The gateway moves a helper (``gateway/kanban_boomerang_wake.py``) along ``delegation.boomerang.wake_child.fallback``,
one child per route. Inside one child the ordinary turn has a fallback list and a recovery ladder too, and those are
sized for a chat. For a helper: no flagship model on the list (owner, Discord 1588147975824351354), no other route
after a safety refusal (1555798701384007701), and one recovery cycle when its chain has more routes to try.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from terminal_backends.delegated_child_qos import CARD_EVENT_HELPER

#: The helper has a fallback chain: set by the gateway around its start, and by a helper on a pool host for itself.
HAS_CHAIN: ContextVar[bool] = ContextVar("card_event_helper_has_chain", default=False)


def is_helper_of(parent: Any) -> bool:
    """The child being built for ``parent`` is a card-event helper: not a session ask, nor a helper's own subagent."""
    return CARD_EVENT_HELPER.get() and DETACHED_FROM_PARENT_TURN.get() is parent


def without_flagships(rungs: Optional[list]) -> Optional[list]:
    """A fallback list without the entries that name a flagship model."""
    from hermes_cli.model_policy import flagship_model_match

    return [r for r in rungs if not flagship_model_match(r.get("model"), {})] if rungs else rungs


def limit(child: Any) -> None:
    child._card_event_helper = True   # read by try_activate_fallback
    if HAS_CHAIN.get():
        child._auto_recovery_cycles = min(child._auto_recovery_cycles, 1)
