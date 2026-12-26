"""A memory that says something is the owner's rule names the message that proves it (README "Owner rules").

The matcher is hermes-home's ruling-citation lint, the one that checks kanban cards. ``ruling_citation_lint.py`` is a byte
copy pinned in ``.github/router-core/PIN.json``: change it there, copy it, re-pin.
"""

from __future__ import annotations

from typing import Any

from . import ruling_citation_lint as lint
from .config_schema import _truthy

LABEL = "no source message, not proof of a rule"
# Metadata of a cited save: Hindsight rewrites the text, and an exact id can be lost from it.
SOURCE_KEY = "owner_rule_source"


def _root() -> str:
    """The fleet home, whose config/owner-rules.jsonl holds the ``sr_`` rule ids."""
    from hermes_constants import get_default_hermes_root
    return str(get_default_hermes_root())


def refusal(text: str) -> str:
    """Why this save is refused, "" when it is not. RULING_CITATION_LINT=0 turns the refusal off, as on the board."""
    if lint.disabled() or not (bad := lint.unsourced(text, root=_root())):
        return ""
    return (f'Refused: "{bad[0][1]}" says this is the owner\'s rule or decision, and no message proves it. Nothing was '
            "stored. Put the source in the same sentence: the Discord message id (17-20 digits), \"Telegram msg <n>\", a "
            "message link or an owner-rule id (sr_...). Never guess an id. Without a source, save only what you know "
            "yourself and say whose choice it is.")


def metadata(text: str) -> dict[str, str]:
    """What a save of ``text`` carries: the citations of its owner-rule claims, comma-separated; {} without any."""
    root, found = _root(), {}
    for _, _, window in lint.claims(text):
        ids = [i for i in lint.REGISTER_ID_RE.findall(window) if lint.registered(i, root)]
        for rx in (lint.LINK_RE, lint.TELEGRAM_MSG_RE, lint.MSG_ID_RE):
            ids += [m.group(0).rstrip(".,;)") for m in rx.finditer(window)]
        found.update(dict.fromkeys(ids[:1]))
    return {SOURCE_KEY: ", ".join(found)} if found else {}


def note(row: Any, config: Any) -> str:
    """What recall says beside a row that states an owner rule and names no message, else ""."""
    if not _truthy((config or {}).get("owner_rule_label", True)):
        return ""
    text, root = row.get("memory") or "", _root()
    # An id anywhere in the row counts: Hindsight's extraction moves it to the end ("... | Where: Discord <id>").
    if not lint.unsourced(text, root=root) or lint.direct_citation(text, root):
        return ""
    source = (row.get("metadata") or {}).get(SOURCE_KEY)
    return f"source: {source}" if source else LABEL


def line(row: Any, config: Any) -> str:
    """The row's text as the profile and the automatic recall show it."""
    label = note(row, config)
    return f"{row['memory']} [{label}]" if label else row["memory"]
