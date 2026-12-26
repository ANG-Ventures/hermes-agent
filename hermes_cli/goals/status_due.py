"""The goal status an owner is owed: what the goal's prompts ask for, and how a sent one is recognised.

``GoalState.report_minutes`` is a floor, not a second report: a status is asked for only when none reached the
owner for that long, and a check-in or an expired park that finds nothing new posts nothing.
"""
from __future__ import annotations

import re
from typing import Any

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

_STATUS_HEADING = re.compile(r"^[\W_]*goal status\b", re.IGNORECASE | re.MULTILINE)


def has_goal_status(reply: Any) -> bool:
    """Whether a reply carries a goal status block (a line that opens with its heading)."""
    return isinstance(reply, str) and _STATUS_HEADING.search(reply) is not None


def idle_attempt(token: str, parked_seconds: int) -> str:
    """The claim of an idle wake. An expired timed park keeps its length in it, for the same wait again."""
    return f"park:{parked_seconds}:{token}" if parked_seconds else f"idle:{token}"


def park_attempt_seconds(attempt: Any) -> int:
    """Length of the timed park whose expiry started this turn, else 0."""
    kind, _, rest = str(attempt or "").partition(":")
    return int(rest.partition(":")[0]) if kind == "park" else 0
