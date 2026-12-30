"""The instruction paragraph above the skills list in the system prompt, and the key that picks it.

``skills.prompt_wording`` is ``default`` or ``calm``, read from the active profile's config.yaml, so one
profile can try the calm text while the others keep today's bytes. Only this paragraph differs: the list and
the lines around it are ``agent.prompt_builder``'s. One-shot sessions have their own text
(``agent.oneshot_footprint``), whatever the key says.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from agent.skill_utils import _skills_cfg_get

SkillsPromptWording = Literal["default", "calm"]

_CALM = (
    "Before replying, scan the skills below. Load a skill with skill_view(name), and follow its instructions, "
    "when its description matches the task or names the tool or system you are about to touch. When two could "
    "apply, load the more specific one. Do not load a skill for work you have already done correctly in this "
    "conversation.\n"
)


def skills_prompt_wording(skills_dir: Path | None = None) -> SkillsPromptWording:
    """``skills.prompt_wording`` of the profile that owns *skills_dir* (default: the active one); anything but
    ``calm`` is ``default``."""
    value = _skills_cfg_get("prompt_wording", skills_dir.parent / "config.yaml" if skills_dir is not None else None)
    return "calm" if isinstance(value, str) and value.strip().lower() == "calm" else "default"


def skills_load_guidance(wording: SkillsPromptWording, available_tools: set[str] | None) -> str:
    """The paragraph that says when to load a skill."""
    if wording == "calm":
        return _CALM
    # Don't name web_search when the session has no web tools (dangling reference).
    basic_tools = "terminal" if available_tools is not None and "web_search" not in available_tools else "web_search or terminal"
    return (
        "Before replying, scan the skills below. If a skill matches or is even partially relevant to your "
        "task, you MUST load it with skill_view(name) and follow its instructions. Err on the side of "
        "loading — it is always better to have context you don't need than to miss critical steps, pitfalls, "
        "or established workflows. Skills contain specialized knowledge — API endpoints, tool-specific "
        "commands, and proven workflows that outperform general-purpose approaches. Load the skill "
        f"even if you think you could handle the task with basic tools like {basic_tools}. "
        "Skills also encode the user's preferred approach, conventions, and quality standards for tasks like "
        "code review, planning, and testing — load them even for tasks you already know how to do, because "
        "the skill defines how it should be done here.\n"
    )
