"""What the creator of a card is told about its body, in the CLI and in ``kanban_create``."""
from __future__ import annotations

from typing import Dict, Optional

from hermes_cli import kanban_db as kb
from tools.delegation_output_check import missing_output_location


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


def card_warnings(task: Optional[kb.Task]) -> Dict[str, str]:
    """``{result key: warning}`` for a card just created."""
    if task is None:
        return {}
    found = {"scope_warning": kb.inferred_scope_warning(task.body),
             "output_warning": card_output_warning(task.workspace_kind, task.title, task.body)}
    return {key: text for key, text in found.items() if text}
