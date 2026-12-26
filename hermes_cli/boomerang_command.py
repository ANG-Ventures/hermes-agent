"""Shared ``/boomerang`` argument parsing and seed building (CLI + gateway).

Entry-point contract (docs/boomerang-v2/README.md §1): ``/boomerang <task>`` requests
``inherit_mode="fork"`` (D-1); ``--fork`` and ``--branch`` are explicit aliases of the default
(D-16). Eligibility still decides at dispatch time. ``--summary`` (the history fold) was removed
and is refused with one line naming the replacement (t_cbd87e59).
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

logger = logging.getLogger("gateway.run")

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


def parse_boomerang_args(raw: str) -> tuple[str, str]:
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


def build_boomerang_seed(mode: str, task: str) -> str:
    """The user-turn text that drives the boomerang: this inline instruction is the only seed.

    The boomerang skill is never loaded here: its name collides with this built-in command, so it is
    not a slash command (agent/skill_commands.py), and a 68 KB skill load per boomerang is ruled out
    (t_c0d70ff1). The runtime enforces the fork rules (delegate_tool refuses an ineligible fork).
    """
    return (
        f"Boomerang this task: {task}\n\n"
        f'Use delegate_task with inherit_context=true and inherit_mode="{mode}" so the subagent '
        "inherits this conversation's context. "
        "Pass the task as the goal word for word, with anything you worked out this turn; the fork "
        "cannot see this turn. Instruct it to execute autonomously (make "
        "reasonable assumptions, do NOT stop to ask; if blocked, complete what you can and report "
        "the blocker), and to end with a structured summary (Outcome / Changed / "
        "Commands+validation / Blockers). Its summary will re-enter this session when it "
        "finishes — acknowledge the dispatch and continue. "
        "If delegate_task returns a 'fork refused:' line, report that line and do not dispatch "
        "this task again without inherit_context; still do anything else this turn asks."
    )


def boomerang_seed(event: Any) -> tuple[Optional[str], Optional[str]]:
    """``(reply, None)`` for usage, a removed flag or a prepare failure; else ``(None, seed text)``.
    Shared by the gateway's idle /boomerang and the mid-turn one (which queues the text); never mutates ``event``."""
    try:
        mode, task = parse_boomerang_args(event.get_command_args())
    except ValueError as exc:
        return str(exc), None
    if not task:
        return USAGE, None
    try:
        return None, build_boomerang_seed(mode, task)
    except Exception as exc:
        logger.warning("boomerang command rewrite failed: %s", exc, exc_info=True)
        return "Failed to prepare the boomerang turn.", None
