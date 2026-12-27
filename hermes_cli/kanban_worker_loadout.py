"""What a kanban worker is started with: its standing worker skill and its toolsets.

The normal start preloads the ``kanban-worker`` skill and gives the worker every CLI toolset of its profile. A card
with the body line ``loadout: closed`` asks for a cut-down start, for a closed job: everything the work needs is in the
card and one repository (a PR review, a fix with a failing test). That start preloads :data:`CLOSED_SKILL`, the short
handback contract, in place of ``kanban-worker``, and keeps only :data:`CLOSED_TOOLSETS`. The skills index, the memory
block and their tools leave the prompt with their toolsets. Everything else is the normal start: SOUL.md, the task
protocol, the board tools, the skills the card itself lists, model, hooks and command gates.

``kanban.closed_loadout: false`` in the ROOT config.yaml turns the line off, read at every spawn. The line is also
ignored, with a warning in the dispatcher's log, when the profile cannot load :data:`CLOSED_SKILL` or has none of the
toolsets: a worker never starts without its handback contract.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from utils import is_truthy_value
from hermes_cli.kanban_skill_resolve import profile_skill_dirs, skill_resolves

_log = logging.getLogger(__name__)

WORKER_SKILL = "kanban-worker"
CLOSED_SKILL = "kanban-worker-closed"
CLOSED_TOOLSETS = ("code_execution", "file", "terminal")    # the kanban toolset is added to every worker
_LINE = re.compile(r"^loadout: closed[ \t\r]*$", re.MULTILINE)


def closed_asked(body: Optional[str], kanban_cfg: Mapping[str, Any]) -> bool:
    """Whether the card carries the line and the switch is on."""
    return bool(_LINE.search(body or "")) and is_truthy_value(kanban_cfg.get("closed_loadout"), default=True)


def standing_loadout(task: Any, home: Optional[str], kanban_cfg: Mapping[str, Any], toolsets: Optional[list[str]],
                     worker_skill: bool) -> tuple[Optional[str], Optional[list[str]]]:
    """``(standing skill, toolsets)`` for ``task``'s worker under profile ``home``. ``toolsets`` is what the profile
    has and ``worker_skill`` whether it can load :data:`WORKER_SKILL`: the closed start only ever takes away."""
    normal = (WORKER_SKILL if worker_skill else None), toolsets
    if not closed_asked(task.body, kanban_cfg):
        return normal
    kept = [t for t in toolsets or () if t in CLOSED_TOOLSETS]
    if not kept or not home or not skill_resolves(CLOSED_SKILL, profile_skill_dirs(Path(home))):
        _log.warning("kanban spawn task=%s: `loadout: closed` ignored, %s has no %s", task.id, task.assignee,
                     f"skill {CLOSED_SKILL}" if kept else "closed toolset")
        return normal
    _log.info("kanban spawn task=%s loadout=closed", task.id)
    return CLOSED_SKILL, kept
