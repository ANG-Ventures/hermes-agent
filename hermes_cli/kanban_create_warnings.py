"""Advisory warnings about a card just created. They never refuse a create.

``scope_warning``: prose paths silently became the handback scope (``kanban_db.inferred_scope_warning``).
``skill_warning``: the assignee runs without the skills index (``agent.prompt_trim``, agent/prompt_trim.py), so the card
is where its worker learns which skill it needs, and this one names none.
``operator_read_warning``: the body says ``operator-read: required``, which holds only a PR that changes a kept path.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional

from agent.prompt_trim import profile_prompt_trim
from agent.skill_utils import iter_skill_index_files
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_operator_read import REQUIRED_RE
from hermes_cli.kanban_skill_resolve import profile_skill_dirs
from hermes_cli.profiles import get_profile_dir, profile_exists

_log = logging.getLogger(__name__)

_SKILLS_LINE_RE = re.compile(r"(?im)^[ \t>*-]*skills?\**:[ \t*]*[^\s*]")
_BACKTICKED_RE = re.compile(r"`([\w./-]+)`")
# Every worker loads it already, so naming it says nothing about the task.
_ALWAYS_LOADED = "kanban-worker"
# hermes-home rule t_83e7abaf: the PR's changed paths decide, not the card's line.
OPERATOR_READ_WARNING = ("`operator-read: required` holds only a PR that changes a kept-class path (hermes-home "
                         "config/kept-classes.json); any other PR lands without your read. To hold one PR, put the "
                         "`hold` label on it")


def _names_a_skill(body: str, skills: Iterable[str], home) -> bool:
    if set(skills) - {_ALWAYS_LOADED} or _SKILLS_LINE_RE.search(body):
        return True
    ticked = {t.rsplit("/", 1)[-1] for t in _BACKTICKED_RE.findall(body)} - {_ALWAYS_LOADED}
    return bool(ticked) and any(md.parent.name in ticked for d in profile_skill_dirs(home)
                                for md in iter_skill_index_files(d, "SKILL.md"))


def missing_skill_note(assignee: Optional[str], body: Optional[str], skills: Optional[Iterable[str]]) -> Optional[str]:
    """The skill warning for a card, or None when its assignee has the index or the card names a skill."""
    try:
        if not assignee or not profile_exists(assignee):
            return None
        home = get_profile_dir(assignee)
        if profile_prompt_trim(home) is None or _names_a_skill(body or "", skills or (), home):
            return None
    except Exception:  # health: allow BLE001 -- the card exists already; an unreadable profile must not fail its create
        _log.warning("kanban create: skill warning not checked for %s", assignee, exc_info=True)
        return None
    return (f"{assignee} runs without the skills index and this card names no skill; add a line "
            "`skills: <name>` to the body (`skills: none` if it needs none)")


def create_warnings(task: Any) -> dict[str, str]:
    """``{key: warning}`` for ``task``, only the ones that apply."""
    found = {"scope_warning": kb.inferred_scope_warning(task.body),
             "skill_warning": missing_skill_note(task.assignee, task.body, task.skills),
             "operator_read_warning": OPERATOR_READ_WARNING if REQUIRED_RE.search(task.body or "") else None}
    return {key: text for key, text in found.items() if text}
