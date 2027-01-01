"""Which model a cron run left, which one it ended on, and why (t_e2018056).

``_last_fallback_event`` describes the last hop only. A job that walked claude-alr -> claude-dtlr ->
claude-btpr -> gpt-6.1-terra was reported as leaving claude-btpr, a route its owner never set. The event
now carries the walk's first hop (``fallback_cause.first_hop``); the fallback alert and the line in the
job's own output both read it here.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

from agent.fallback_notice import lane_name


class FallbackRoute(NamedTuple):
    old_label: str
    new_label: str
    new_provider: Optional[str]
    new_model: str
    reason: str  # "" when the runtime recorded none


def label(provider: Any, model: Any) -> str:
    return f"{provider}/{model or '?'}" if provider else str(model or "?")


def _event(agent: Any) -> Optional[dict]:
    ev = getattr(agent, "_last_fallback_event", None)
    return ev if isinstance(ev, dict) and ev.get("new_model") else None


def _first_hop(agent: Any, ev: dict) -> dict:
    """Where the run began: ``_cron_left_before_agent`` when the job's own route already failed
    while resolving credentials (no agent existed to record that hop), else the walk's first hop."""
    before = getattr(agent, "_cron_left_before_agent", None)
    return before if isinstance(before, dict) else ev.get("first_hop") or ev


def read(agent: Any) -> Optional[FallbackRoute]:
    """The switch the fallback alert reports, or None when the run made none."""
    ev = _event(agent)
    if ev is None:
        return None
    new_label = label(ev.get("new_provider"), ev["new_model"])
    first = _first_hop(agent, ev)
    if label(first.get("old_provider"), first.get("old_model")) == new_label:
        first = ev  # the walk came back to where it began: only the last hop is a switch
    return FallbackRoute(label(first.get("old_provider"), first.get("old_model")), new_label,
                         ev.get("new_provider"), ev["new_model"], (first.get("reason_label") or "").strip())


def output_line(agent: Any) -> Optional[str]:
    """The line for the job's own output, or None when the job's own model gave the answer (also
    when the run left it and came back)."""
    ev = _event(agent)
    if ev is None:
        return None
    first = _first_hop(agent, ev)
    expected = label(first.get("old_provider"), first.get("old_model"))
    answered = label(lane_name(agent), getattr(agent, "model", None))
    if answered == expected:
        return None
    reason = (first.get("reason_label") or "").strip() or "not recorded"
    return f"⚠️ {answered} answered instead of {expected}. Reason: {reason}."
