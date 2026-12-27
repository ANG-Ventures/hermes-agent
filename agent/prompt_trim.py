"""``agent.prompt_trim``: run one profile without its skills index and the standing text it can do without.

While the trim is on, a session's system prompt carries :data:`SKILLS_POINTER` in place of the ``<available_skills>``
index, omits the "Finishing the job" and "Parallel tool calls" texts, and drops the SOUL.md sections the profile lists.

Two switches turn it off for every session started afterwards: ``agent.prompt_trim.enabled: false``, or a file named
:data:`OFF_FILE` in the profile home (no config edit). Each agent resolves the trim once, at its first prompt build, so a
flipped switch never changes the prompt of a conversation that is already running. A loop on a pool host runs from a
copied home without the file: ``hermes_cli.kanban_loop_stub.home_tar`` turns the trim off in the config it sends.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from hermes_cli.config import cfg_get
from hermes_cli.config_store import ConfigStore
from utils import is_truthy_value

logger = logging.getLogger(__name__)

OFF_FILE = "prompt-trim.off"
SKILLS_POINTER = ("## Skills\nSkills are not listed here. Find one with skill_search(query) and load it with "
                  "skill_view(name) only when it carries domain knowledge you lack for this task.")

_HEADING_RE = re.compile(r"#{1,2} (.+)")
_FENCE_RE = re.compile(r"\s*`{3,}[^`]*$")  # "```make test```" on one line is inline code, not a fence


@dataclass(frozen=True)
class PromptTrim:
    """An active trim. ``drop_soul_sections`` holds level-2 SOUL.md headings, without the ``## ``."""

    drop_soul_sections: tuple[str, ...] = ()


def profile_prompt_trim(home: Path) -> Optional[PromptTrim]:
    """The trim a session started now under profile ``home`` runs with, or None when it is off."""
    raw = cfg_get(ConfigStore.for_home(home).read(readonly=True), "agent", "prompt_trim")
    if not isinstance(raw, Mapping) or not is_truthy_value(raw.get("enabled")) or (home / OFF_FILE).exists():
        return None
    sections = raw.get("drop_soul_sections")
    return PromptTrim(tuple(str(s).strip() for s in sections) if isinstance(sections, (list, tuple)) else ())


def agent_prompt_trim(agent: Any, home: Path) -> Optional[PromptTrim]:
    """``agent``'s trim, resolved on the first call and kept. Subagents have their own compact index
    (``delegation.compact_skill_index``) and are never trimmed."""
    if "_prompt_trim" not in vars(agent):
        subagent = (getattr(agent, "platform", None) or "").lower() == "subagent"
        agent._prompt_trim = None if subagent else profile_prompt_trim(home)
    return agent._prompt_trim


def drop_soul_sections(soul: str, headings: tuple[str, ...]) -> str:
    """``soul`` without the level-2 sections named in ``headings`` (exact heading text, code fences ignored). A heading
    SOUL.md does not have is logged and removes nothing, so a renamed section stays in the prompt."""
    kept: list[str] = []
    missing = set(headings)
    fenced = dropping = False
    for line in soul.splitlines(keepends=True):
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced and (match := _HEADING_RE.match(line)):
            title = match.group(1).strip()
            dropping = line.startswith("## ") and title in headings
            if dropping:
                missing.discard(title)
        if not dropping:
            kept.append(line)
    if missing:
        logger.warning("agent.prompt_trim: SOUL.md has no section %s; nothing dropped for it", sorted(missing))
    return "".join(kept)
