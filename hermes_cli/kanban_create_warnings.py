"""Advisory warnings about a card just created. They never refuse a create.

``scope_warning``: prose paths silently became the handback scope (``kanban_db.inferred_scope_warning``).
``skill_warning``: the assignee runs without the skills index (``agent.prompt_trim``, agent/prompt_trim.py), so the card
is where its worker learns which skill it needs, and this one names none.
``operator_read_warning``: the body says ``operator-read: required`` with no reason, which holds only a PR that changes a
kept path; with a reason, the line says that every PR of the card is held (t_768e456e).
``output_warning``: a scratch card asks for files and names no place to keep them (t_0aab7067).
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional

from agent.prompt_trim import profile_prompt_trim
from agent.skill_utils import iter_skill_index_files
from tools.delegation_output_check import missing_output_location
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_operator_read import NAMED_RE, REQUIRED_RE
from hermes_cli.kanban_skill_resolve import profile_skill_dirs
from hermes_cli.profiles import get_profile_dir, profile_exists

_log = logging.getLogger(__name__)

_SKILLS_LINE_RE = re.compile(r"(?im)^[ \t>*-]*skills?\**:[ \t*]*[^\s*]")
_BACKTICKED_RE = re.compile(r"`([\w./-]+)`")
# Every worker loads it already, so naming it says nothing about the task.
_ALWAYS_LOADED = "kanban-worker"
# hermes-home rules t_83e7abaf (a bare line leaves the PR to its changed paths) and t_79b50dbb (a reason holds it).
OPERATOR_READ_WARNING = ("`operator-read: required` without a reason holds only a PR that changes a kept-class path "
                         "(hermes-home config/kept-classes.json); any other PR lands without your read. To hold it "
                         "whatever it changes, give the reason: `operator-read: required -- <why>`")
# hermes-home#20858 (t_dba874db): the derived-approve tick holds the PR the first time it sees it open and not draft.
OPERATOR_READ_HELD = ("`operator-read: required` with a reason: every PR of this card is held at first sight, whatever it "
                      "changes, until an operator approves it")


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


def card_output_warning(workspace_kind: Optional[str], title: Optional[str], body: Optional[str]) -> Optional[str]:
    """Create-time warning for a ``scratch`` card. A warning, not a refusal: cards are also filed by scripts, where a
    refusal loses the card, and 8 of 7260 real cards matched, most of them arguable (2026-12-10..24)."""
    if workspace_kind != "scratch":
        return None
    ask = missing_output_location(f"{title or ''}\n{body or ''}")
    if ask is None:
        return None
    return (f"this card asks for files (\"{ask}\") but does not say where to keep them; its scratch workspace is deleted after "
            "the card is done. Comment the output path or branch on the card, or say to attach the files (kanban_attach)")


def brief_warnings(workspace_kind: Optional[str], title: Optional[str], body: Optional[str], assignee: Optional[str],
                   skills: Optional[Iterable[str]]) -> dict[str, str]:
    """``{key: warning}`` for what a card's text leaves out, only the ones that apply."""
    found = {"skill_warning": missing_skill_note(assignee, body, skills),
             "output_warning": card_output_warning(workspace_kind, title, body)}
    return {key: text for key, text in found.items() if text}


def create_warnings(task: Any) -> dict[str, str]:
    """``{key: warning}`` for ``task``, only the ones that apply."""
    body = task.body or ""
    operator_read = OPERATOR_READ_HELD if NAMED_RE.search(body) else OPERATOR_READ_WARNING
    found = {"scope_warning": kb.inferred_scope_warning(task.body),
             "operator_read_warning": operator_read if REQUIRED_RE.search(body) else None}
    return {**{key: text for key, text in found.items() if text},
            **brief_warnings(task.workspace_kind, task.title, task.body, task.assignee, task.skills)}
