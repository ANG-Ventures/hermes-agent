"""What a queued /goal turn and the turns drained behind it carry, for the queue and for the goal judge."""
from __future__ import annotations

from typing import Any

from gateway import queue_mgmt


def droppable_goal_turn(runner: Any, event: Any) -> bool:
    """A synthetic /goal turn that may be dropped once its goal is stale: never one that a person's
    message was merged into, which is that message's only copy."""
    return runner._is_goal_continuation_event(event) and not getattr(event, "_absorbed_person_input", False)


def shed_goal_prompt(event: Any) -> None:
    """Cut the ended goal's prompt from a turn kept for the person's message merged into it."""
    prompt = getattr(event, "_goal_prompt", None)
    if prompt and event.text.startswith(prompt):  # a /queue edit may have replaced the whole text
        event.text = event.text[len(prompt):].lstrip("\n")
        event._goal_prompt = event._goal_round = None


def mark_goal_chain(runner: Any, merged: Any, result: Any, pending_event: Any, started_at: float) -> Any:
    """``merged`` (the result of the turn drained behind ``result``'s) with what the judge reads of the chain."""
    if not isinstance(merged, dict):
        return merged
    absorbed = getattr(pending_event, "_absorbed_person_input", False)
    # The goal judge sees this chain's last reply under the opener: a drained turn the goal loop
    # did not queue itself makes the chain not the loop's own (t_1e82dd00).
    if absorbed or not getattr(pending_event, "_goal_self_continuation", False):
        merged = {**merged, "goal_chain_not_self": True}
    # When the chain's newest real event began (a goal turn or check-in is none): a deeper one is newer and wins.
    if absorbed or not runner._is_goal_continuation_event(pending_event):
        merged = {"goal_event_started_at": started_at, **merged}
    # A message steered or redirected into the turn this one drained behind: the chain's newest join is kept.
    if joined_at := isinstance(result, dict) and result.get("input_joined_at"):
        merged = {**merged, "input_joined_at": max(joined_at, merged.get("input_joined_at") or 0.0)}
    # ...and whether a person's input was among the drained turns: a wake drained behind the
    # loop's own continuation is judged as a wake, not as the person the chain never had.
    if pending_event is None or queue_mgmt.is_person_item(runner, pending_event):
        merged = {**merged, "goal_chain_person": True}
    return merged
