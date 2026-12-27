"""What a kanban worker is started with: its standing worker skill and its toolsets.

The normal start preloads the ``kanban-worker`` skill and gives the worker every CLI toolset of its profile. A card
with the body line ``loadout: closed`` asks for a cut-down start, for a closed job: everything the work needs is in the
card and one repository (a PR review, a fix with a failing test). That start preloads :data:`CLOSED_SKILL`, the short
handback contract, in place of ``kanban-worker``, and keeps only :data:`CLOSED_TOOLSETS`. The skills index and the tools
leave the prompt with their toolsets; :data:`~agent.delegation_context.KANBAN_LOADOUT_ENV` tells the worker to leave out
memory (MEMORY.md, USER.md, the provider) and ``skills.auto_load``. Everything else is the normal start: SOUL.md, the
task protocol, the board tools, the skills the card itself lists, model, hooks and command gates.

``kanban.closed_loadout: false`` in the ROOT config.yaml turns the line off, read at every spawn. The line is also
ignored, with a warning in the dispatcher's log, when the worker could not load :data:`CLOSED_SKILL` (disabled, or missing
where its loop runs) or the profile has none of the toolsets: a worker never starts without its handback contract.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from utils import is_truthy_value
from hermes_cli.kanban_skill_resolve import host_loop_skill_dirs, profile_skill_dirs, skill_resolves

_log = logging.getLogger(__name__)

WORKER_SKILL = "kanban-worker"
CLOSED_SKILL = "kanban-worker-closed"
CLOSED_TOOLSETS = ("code_execution", "file", "terminal")    # the kanban toolset is added to every worker
_LINE = re.compile(r"^loadout: closed[ \t\r]*$", re.MULTILINE)


def closed_asked(body: Optional[str], kanban_cfg: Mapping[str, Any]) -> bool:
    """Whether the card carries the line and the switch is on."""
    return bool(_LINE.search(body or "")) and is_truthy_value(kanban_cfg.get("closed_loadout"), default=True)


def _closed_skill_loads(home: str, on_host: bool) -> bool:
    """Whether the worker's own ``--skills`` loader would take :data:`CLOSED_SKILL`: a preload it refuses ends the run."""
    from agent.skill_utils import get_disabled_skill_names
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    if not skill_resolves(CLOSED_SKILL, (host_loop_skill_dirs if on_host else profile_skill_dirs)(Path(home))):
        return False
    with _worker_profile_scope(home):
        return CLOSED_SKILL not in get_disabled_skill_names(platform="cli")


def standing_loadout(task: Any, home: Optional[str], kanban_cfg: Mapping[str, Any], toolsets: Optional[list[str]],
                     worker_skill: bool, on_host: bool = False) -> tuple[Optional[str], Optional[list[str]]]:
    """``(standing skill, toolsets)`` for ``task``'s worker under profile ``home``. ``toolsets`` is what the profile
    has and ``worker_skill`` whether it can load :data:`WORKER_SKILL`: the closed start only ever takes away.
    ``on_host``: its loop may run on its pool host. That is settled later and can still fall back to this host, which
    has every skill dir the pool hosts mirror."""
    normal = (WORKER_SKILL if worker_skill else None), toolsets
    if not closed_asked(task.body, kanban_cfg):
        return normal
    kept = [t for t in toolsets or () if t in CLOSED_TOOLSETS]
    if not kept or not home or not _closed_skill_loads(home, on_host):
        _log.warning("kanban spawn task=%s: `loadout: closed` ignored, %s %s", task.id, task.assignee,
                     f"cannot load skill {CLOSED_SKILL}{' on a pool host' * on_host}" if kept else "has no closed toolset")
        return normal
    _log.info("kanban spawn task=%s loadout=closed", task.id)
    return CLOSED_SKILL, kept
