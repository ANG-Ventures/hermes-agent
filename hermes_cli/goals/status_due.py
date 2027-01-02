"""The goal status an owner is owed: what the goal's prompts ask for, and how a sent one is recognised.

``GoalState.report_minutes`` is a floor, not a second report: a status is asked for only when none reached the
owner for that long, and a check-in or an expired park that finds nothing new posts nothing.

Two things stretch it (t_4a94f8cc), both off while ``OFF_SWITCH`` exists under the Hermes root. A goal that waits
on its owner (``GoalState.waiting_on_owner``) gets one status per list of items, then no wake before a real event or the
next dated step. While work is out, each status read that found no change doubles the interval, up to ``MAX_REPORT_MINUTES``.
"""
from __future__ import annotations

import re
from typing import Any

from hermes_constants import get_default_hermes_root

OFF_SWITCH = "state/goal-adaptive-wakes.off"
MAX_REPORT_MINUTES = 480
SAME_READ_S = 600  # two status reads closer than this are one
IDLE_WAKE_HORIZON_S = 6 * 3600
HOLD_NOTE_S = 3600  # how often a held wake is noted on the goal; well inside the horizon

GOAL_CHECKIN_PREFIX = "[Goal check-in"
GOAL_CHECKIN_PROMPT_TEMPLATE = (
    GOAL_CHECKIN_PREFIX + " {n}/{max}: the session has been idle {idle_min} min with this goal still active]\n"
    "Goal: {goal}\n\n"
    "Check everything in flight (workers, background processes, PRs, CI, deploys): read its latest "
    "output or state. Act on anything that finished; fix or stop anything stuck. Then take the next "
    "concrete step toward the goal. If you are only waiting and nothing changed since your last status to "
    "the user, reply with only NO_REPLY; else name exactly what you are waiting on and stop. After check-in "
    "{max}, check-ins pause until a new event arrives."
)

GOAL_STUCK_CHECKIN_PROMPT_TEMPLATE = (
    GOAL_CHECKIN_PREFIX + " {n}/{max}: parked {age_min} min on {target} and it has not finished]\n"
    "Goal: {goal}\n\n"
    "Waiting on: {reason}\n"
    "Read its latest output or state now. If it is progressing and nothing changed since your last status to the "
    "user, reply with only NO_REPLY; if there is news, say it and name the wait again so the loop re-parks. If it is "
    "stuck, hung, or failed, fix it, restart it, or stop it, then take the next concrete step toward the goal. After check-in {max}, check-ins pause until a new event arrives."
)

# Rides on a queued continuation; an idle session gets the wake below, a turn of its own that the goal judge
# does not read. GOAL_CHECKIN_PREFIX keeps it a goal-synthetic turn.
GOAL_REPORT_LINE = (
    "A goal status is due: none reached the user for a full interval. Your final message this turn is exactly one "
    "goal status block (heading \"⊙ goal status\"), with its slowest line when something has waited long enough "
    "(skill self-directed-goal). Text written before a later tool call is not delivered."
)
GOAL_REPORT_PREFIX = GOAL_CHECKIN_PREFIX + ": status due]"
GOAL_REPORT_PROMPT_TEMPLATE = (
    GOAL_REPORT_PREFIX + "\nGoal: {goal}\n\n" + GOAL_REPORT_LINE + " This turn is for "
    "the status: it is your whole reply. Whatever you were waiting on still wakes you on its own."
)
GOAL_PARK_EXPIRED_LINE = (
    "The wait you parked on has run out: read what you were waiting on. If nothing changed since your last status "
    "to the user and there is nothing to do yet, reply with only NO_REPLY; the same wait then starts again."
)

GOAL_OWNER_STATUS_LINE = (
    "\n\nThis goal now waits on the owner. List what waits on him: {items}. It is the only status until something "
    "happens: his message, a card or job event, or the next dated step."
)
GOAL_OWNER_DATED_LINE = (
    "The next dated step of this goal is due. Do it now, then run `selfgoal.py park` again (skill self-directed-goal): "
    "this goal no longer waits on its owner alone."
)

_STATUS_HEADING = re.compile(r"^[\W_]*goal status\b", re.IGNORECASE | re.MULTILINE)


def has_goal_status(reply: Any) -> bool:
    """Whether a reply carries a goal status block (a line that opens with its heading)."""
    return isinstance(reply, str) and _STATUS_HEADING.search(reply) is not None


def note_status(state: Any, reply: Any, turn_completed: bool, now: float) -> bool:
    """The one rule for the floor: a goal status in the final response of a completed turn starts the interval again.
    Delivery is not checked: one whose send was muted or failed costs the owner at most one extra interval."""
    noted = turn_completed and has_goal_status(reply)
    if noted:
        state.last_status_at = now
        if state.waiting_on_owner is not None:
            state.owner_told = state.waiting_on_owner
    return noted


def adaptive() -> bool:
    return not (get_default_hermes_root() / OFF_SWITCH).exists()


def waits_on_owner(state: Any) -> bool:
    return state.waiting_on_owner is not None and adaptive()


def lift_if_off(state: Any, now: float) -> bool:
    """The switch also ends a wait on the owner that is already set; the check-ins count from here."""
    if state.waiting_on_owner is None or adaptive():
        return False
    state.clear_wait()
    state.last_idle_wake_at = now
    return True


def owner_status_line(state: Any) -> str:
    """What the status wake of a goal that waits on its owner adds. Asking is not telling: only a sent status
    (``note_status``) settles the list."""
    if not state.waiting_on_owner:
        return ""
    state.owner_asked = state.waiting_on_owner
    return GOAL_OWNER_STATUS_LINE.format(items=state.waiting_on_owner)


def within_idle_horizon(at: float, since: float) -> bool:
    """The idle scan's stale gate: a goal quiet since ``since`` may still be woken at ``at``. One
    predicate for ``idle_wake_prompt`` (the gate) and ``_idle_checkin_can_follow`` (the prediction)."""
    return at - since <= IDLE_WAKE_HORIZON_S


def hold_wake(state: Any, now: float) -> bool:
    """Note that the emergency stop holds this goal's wakes, so that the time held does not make it stale. True when
    the note is new. A goal that was stale before the hold stays stale."""
    since = max(state.last_turn_at, state.last_idle_wake_at, state.waiting_since, state.waiting_until,
                state.last_report_at, state.last_status_at, state.created_at, state.wake_held_at)
    if (state.status != "active" or now - state.wake_held_at < HOLD_NOTE_S
            or not within_idle_horizon(now, since + extra_report_s(state))):
        return False
    state.wake_held_at = now
    return True


def extra_report_s(state: Any) -> float:
    """How much longer than ``report_minutes`` this goal's interval is after status reads that found no change."""
    if not state.report_unchanged or not adaptive():
        return 0.0
    minutes = min(state.report_minutes * 2 ** min(state.report_unchanged, 10), max(MAX_REPORT_MINUTES, state.report_minutes))
    return (minutes - state.report_minutes) * 60


def report_due(state: Any, now: float) -> bool:
    if state is None or state.status != "active":
        return False
    if waits_on_owner(state):  # owed also with periodic reports off; asked again only an interval after an unanswered ask
        items, gap = state.waiting_on_owner, (state.report_minutes or 60) * 60 + extra_report_s(state)
        return items not in ("", state.owner_told) and (items != state.owner_asked or now - state.last_report_at >= gap)
    if state.report_minutes <= 0:
        return False
    since = max(state.last_report_at, state.last_status_at, state.created_at)
    return not state.report_quiet and now - since >= state.report_minutes * 60 + extra_report_s(state)


def note_read(state: Any, changed: bool, now: float) -> None:
    """A recorded status read: one that found no change doubles the interval, any change sets it back."""
    if changed:
        state.report_unchanged, state.report_unchanged_at = 0, now
    elif now - state.report_unchanged_at >= SAME_READ_S:
        state.report_unchanged, state.report_unchanged_at = state.report_unchanged + 1, now


def note_real_event(state: Any, turn_started_at: float, now: float) -> bool:
    """A real event re-arms the check-ins, and ends the quiet, the longer interval and the wait on the owner, unless
    the turn set them after its newest event (``turn_started_at``; 0 = unknown, end them). True when anything moved."""
    def older(at: float) -> bool:
        return not 0 < turn_started_at <= at

    moved, rearmed = bool(state.idle_wakes), False
    state.idle_wakes = 0
    if state.report_quiet and older(state.report_quiet_at):
        state.report_quiet, rearmed = False, True
    if state.report_unchanged and older(state.report_unchanged_at):
        state.report_unchanged, rearmed = 0, True
    if state.waiting_on_owner is not None and older(state.waiting_since):
        state.clear_wait()
        state.last_idle_wake_at, rearmed = now, True  # a long wait is not an abandoned goal: check-ins count from here
    if rearmed:  # work may be out again: the first status is asked for one interval from now
        state.last_report_at = now
    return moved or rearmed


_WAIT_FIELDS = ("waiting_on_pid", "waiting_on_session", "waiting_until", "waiting_on_delegations", "waiting_reason",
                "waiting_since", "waiting_on_events")


def wait_of(state: Any) -> dict[str, Any]:
    """The wait barrier a wake is about to take off the goal, for ``wait_again``. ``scheduled``: it was the pre-turn
    probe's park, whose next length comes from the quiet schedule instead."""
    return {**{name: getattr(state, name) for name in _WAIT_FIELDS}, "scheduled": state.probe.parked}


def wait_again(state: Any, wait: dict[str, Any], now: float) -> None:
    """Put the same barrier back, counted from now: the turn just read what it waits on, so a timed wait gets its full
    length again and a process wait its full time before ``is_waiting`` gives up on it."""
    state.clear_wait()
    for name in _WAIT_FIELDS:
        if name in wait:  # a wait stored by an older version lacks the newer fields
            setattr(state, name, wait[name])
    state.waiting_since = now
    if wait["waiting_until"]:
        state.waiting_until = now + wait["waiting_until"] - wait["waiting_since"]


def park_key(state: Any) -> str:
    """The park's identity: the reason with digits folded (a re-park that only moved a duration or
    a count is the same park; a different reason is a new park), plus the exact pid/session it
    waits on, so a new process to wait on is a new park."""
    what = state.waiting_reason or "timer"
    target = state.waiting_on_session or (str(state.waiting_on_pid) if state.waiting_on_pid else "")
    return " ".join(re.sub(r"\d+", "N", what).lower().split()) + (f" @{target}" if target else "")
