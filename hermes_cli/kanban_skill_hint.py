"""Create-time warning: a card for a profile that runs without the skills index should name its skill.

A worker under ``agent.prompt_trim`` (agent/prompt_trim.py) sees no skill list, so the card is where it learns which
skill it needs. Advisory only: :func:`missing_skill_note` never refuses a create, and any error means no warning.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from agent.prompt_trim import resolve_prompt_trim

_log = logging.getLogger(__name__)

_SKILLS_LINE_RE = re.compile(r"(?im)^[ \t>*-]*skills?:[ \t*]*\S")
_BACKTICKED_RE = re.compile(r"`([\w./-]+)`")
# Every worker loads it already, so naming it says nothing about the task.
_ALWAYS_LOADED = "kanban-worker"


def _names_a_skill(task: Any, home) -> bool:
    from agent.skill_utils import iter_skill_index_files
    from hermes_cli.kanban_skill_resolve import profile_skill_dirs

    body = task.body or ""
    if set(task.skills or ()) - {_ALWAYS_LOADED} or _SKILLS_LINE_RE.search(body):
        return True
    ticked = {t.rsplit("/", 1)[-1] for t in _BACKTICKED_RE.findall(body)} - {_ALWAYS_LOADED}
    return bool(ticked) and any(md.parent.name in ticked for d in profile_skill_dirs(home)
                                for md in iter_skill_index_files(d, "SKILL.md"))


def missing_skill_note(task: Any) -> Optional[str]:
    """The warning for ``task``, or None when its assignee has the index or the card names a skill."""
    from hermes_cli.config import read_user_config_raw
    from hermes_cli.profiles import get_profile_dir, profile_exists

    try:
        if not task.assignee or not profile_exists(task.assignee):
            return None
        home = get_profile_dir(task.assignee)
        config = home / "config.yaml"
        if not config.is_file() or resolve_prompt_trim(read_user_config_raw(config).get("agent"), home) is None:
            return None
        if _names_a_skill(task, home):
            return None
    except Exception:
        _log.debug("kanban skill hint: not checked", exc_info=True)
        return None
    return (f"{task.assignee} runs without the skills index and this card names no skill; add a line "
            "`skills: <name>` to the body (`skills: none` if it needs none)")
