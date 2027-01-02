"""Goal check-ins in the restart follow-up spool: a chat gets at most one of them after a restart (t_4854ad91).

Each one is a model turn of its own, and a check-in says nothing that a later one does not say better. Every other
record (a person's message, a card or job event, a goal's own continuation) replays as it was stored.
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from typing import Any

from agent.runtime_scope import bind_state, scope_for_profile
from gateway.fork_ext.restart_followups import acknowledge_followup
from gateway.session import SessionSource
from gateway.wake import GATEWAY_WAKE_META
from gateway.wake_kind import GOAL, WAKE_SUB_KEY
from hermes_cli.goals import load_goal

logger = logging.getLogger(__name__)

STATUS_DUE = "status due"


def _checkin_sub(record: dict) -> str:
    """The sub-kind of a goal idle wake (``run_goals._goal_idle_wake_sub``), "" for any other record. One that took
    in another message is that message's only copy, and one held by /stop does not replay as a turn. A wake from
    ``deliver_wake`` is never one: a control-socket caller may label its job result "goal" and "check-in"."""
    event = record.get("event")
    if not isinstance(event, dict):
        return ""
    meta = event.get("metadata")
    if not isinstance(meta, dict) or meta.get(GATEWAY_WAKE_META):
        return ""
    if (record.get("reason") == "queue_held" or not event.get("internal") or event.get("wake_kind") != GOAL
            or event.get("_absorbed_person_input") or event.get("inbound_merged")):
        return ""
    sub = str(meta.get(WAKE_SUB_KEY) or "")
    return sub if sub in (STATUS_DUE, "park expired") or sub.startswith("check-in") else ""


def _last_status_at(runner: Any, record: dict) -> float:
    """When the chat's goal last sent a status; 0 when that cannot be read, so the check-in stays."""
    try:
        home = runner._profile_scope_key_for_source(SessionSource.from_dict(record["source"]))
        with bind_state(scope_for_profile(home), secrets={}, terminal=False) if home is not None else nullcontext():
            goal = load_goal(runner.session_store.peek_session_id(record["session_key"]) or "")
    except Exception:  # health: allow BLE001 -- whatever failed, one check-in too many is the safe side
        logger.warning("goal of %s not readable for a restart follow-up", record["session_key"], exc_info=True)
        return 0.0
    return goal.last_status_at if goal is not None else 0.0


def one_checkin_per_chat(runner: Any, records: list[dict]) -> list[dict]:
    """*records* (oldest first) with only the newest goal check-in of each chat, and no "status due" whose status
    went out after it was made. The files of the dropped ones are deleted. Blocking."""
    checkins: dict[str, list[dict]] = {}
    for record in records:
        if _checkin_sub(record):
            checkins.setdefault(record["session_key"], []).append(record)
    dropped: list[dict] = []
    for waiting in checkins.values():
        due = [r for r in waiting if _checkin_sub(r) == STATUS_DUE]
        told_at = _last_status_at(runner, due[0]) if due else 0.0
        sent = [r for r in due if told_at > (r["event"].get("_received_at") or r["ts"])]
        left = [r for r in waiting if not any(r is s for s in sent)]
        dropped += sent + left[:-1]
    for record in dropped:
        acknowledge_followup(record["_spool_path"])
    if dropped:
        logger.warning("PHASE=restart_goal_checkins_dropped count=%d chats=%d", len(dropped), len(checkins))
    return [r for r in records if not any(r is d for d in dropped)]
