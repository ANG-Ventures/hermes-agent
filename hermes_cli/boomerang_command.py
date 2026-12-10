"""Shared ``/boomerang`` argument parsing and seed building (CLI + gateway).

Entry-point contract (docs/boomerang-v2/README.md §1): ``/boomerang <task>`` requests
``inherit_mode="fork"`` (D-1); ``--fork`` and ``--branch`` are explicit aliases of the default
(D-16). Eligibility still decides at dispatch time. ``--summary`` (the history fold) was removed
and is refused with one line naming the replacement (t_cbd87e59).
"""
from __future__ import annotations

from typing import Callable, Optional, Tuple

USAGE = (
    "Usage: /boomerang [--fork|--branch] <task>\n"
    "Runs the task autonomously in a subagent forked from this session (warm cache); its result "
    "returns here when it finishes. When a fork is not possible it is refused with one line and no "
    "subagent runs; to run it anyway, use delegate_task without inherit_context or inherit_mode and write the whole brief."
)

_MODE_FLAGS = {"--fork": "fork", "--branch": "fork"}
#: t_cbd87e59: the history-fold flag is gone; one line names the replacement.
_REMOVED_FLAGS = {"--summary": ("/boomerang: --summary was removed (the history fold is deleted); use "
                                "/boomerang <task> (a fork of this session), or delegate_task without "
                                "inherit_context or inherit_mode and write the whole brief in the task.")}


def parse_boomerang_args(raw: str) -> Tuple[str, str]:
    """Return ``("fork", task)``. Leading mode flags are consumed; ``task`` may be empty.

    Raises ``ValueError`` (one line naming the replacement) on a removed flag.
    """
    rest = (raw or "").strip()
    while rest:
        head, tail = (rest.split(None, 1) + [""])[:2]   # any whitespace ends the flag, like the space form
        if head.lower() in _REMOVED_FLAGS:
            raise ValueError(_REMOVED_FLAGS[head.lower()])
        if head.lower() not in _MODE_FLAGS:
            break
        rest = tail.strip()
    return "fork", rest


def build_boomerang_seed(
    mode: str, task: str, skill_message: Callable[[str], Optional[str]],
) -> str:
    """The user-turn text that drives the boomerang. ``skill_message(instruction)`` renders the
    boomerang skill invocation (None when the skill is not installed)."""
    directive = (
        f'Dispatch with delegate_task(inherit_context=true, inherit_mode="{mode}").'
    )
    msg = skill_message(f"{task}\n\n{directive}")
    if msg:
        return msg
    return (
        f"Boomerang this task: {task}\n\n"
        f'Use delegate_task with inherit_context=true and inherit_mode="{mode}" so the subagent '
        "inherits this conversation's context. Instruct it to execute autonomously (make "
        "reasonable assumptions, do NOT stop to ask; if blocked, complete what you can and report "
        "the blocker), and to end with a structured summary (Outcome / Changed / "
        "Commands+validation / Blockers). Its summary will re-enter this session when it "
        "finishes — acknowledge the dispatch and continue."
    )
