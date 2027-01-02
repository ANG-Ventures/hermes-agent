"""What ``hermes pause`` holds of a goal: the continuation that reached its turn meanwhile, and the idle wakes.

A continuation is queued once, by the turn that was judged. One that meets the pause is kept on the goal's row
(``GoalState.held_continuation``), so it also survives a restart, and the idle scan starts it after the resume.
"""
from __future__ import annotations

import time
from typing import Any, Optional
from uuid import uuid4

from hermes_cli.goals import status_due
from session_rules.automation import goal_round_key


def note_hold(mgr: Any) -> None:
    """The pause holds this goal's idle wakes: see ``status_due.hold_wake``."""
    if mgr.state and status_due.hold_wake(mgr.state, time.time()):
        mgr._claim_wake()


def hold(mgr: Any, prompt: str, *, round_key: Optional[str], from_loop: bool) -> bool:
    """Keep a continuation the pause stopped, for the round it was queued for (None: a wake from before rounds were
    recorded, the goal's round now). ``from_loop``: the loop queued it itself, so its turn queues no successor.
    A lost compare-and-set reloads the row, so it is tried again on that."""
    held = None
    for _ in range(3):
        if mgr.state is None or mgr.state.status != "active":
            return False
        round_key = round_key or goal_round_key(mgr.state)
        if goal_round_key(mgr.state) != round_key:
            return False  # the goal was replaced or resumed meanwhile: the prompt is not this one's
        held = held or {"id": uuid4().hex, "prompt": prompt, "round": round_key, "from_loop": from_loop}
        mgr.state.held_continuation = held
        mgr._claim_wake()
        if mgr.state is not None and mgr.state.held_continuation == held:
            return True
    return False


def drop(mgr: Any, held: dict[str, Any]) -> None:
    """*held* is on a queue now, or a newer continuation is. One held since stays."""
    for _ in range(3):
        if mgr.state is None or mgr.state.held_continuation != held:
            return
        mgr.state.held_continuation = None
        mgr._claim_wake()


def owed(mgr: Any) -> Optional[dict[str, Any]]:
    """The held continuation that may start now, else None. A wait set since goes first, a goal replaced or
    resumed since has its own continuation, and work still out reports by itself."""
    from hermes_cli.goals.manager import count_active_delegations
    state = mgr.state
    held = state.held_continuation if state is not None and state.status == "active" else None
    if (not held or held["round"] != goal_round_key(state) or state.incomplete_retry_wait
            or state.waiting_until or state.waiting_on_pid is not None or state.waiting_on_session is not None
            or state.waiting_on_owner is not None or (state.idle_wake_attempt or "").startswith("retry:")
            or count_active_delegations(mgr.session_id)):
        return None
    return held


def take(mgr: Any, now: float) -> Optional[str]:
    """The owed continuation's prompt, claimed for a turn that starts now; None when none is owed."""
    held, state = owed(mgr), mgr.state
    if held is None:
        return None
    prompt = held["prompt"]
    if state.edited_round_key:  # the kept text may predate the edit
        prompt = mgr.next_continuation_prompt(queued=prompt) or prompt
    state.held_continuation, state.last_idle_wake_at = None, now
    state.idle_wake_attempt, state.woken_from = "idle:" + uuid4().hex, None
    return prompt if mgr._claim_wake() else None
