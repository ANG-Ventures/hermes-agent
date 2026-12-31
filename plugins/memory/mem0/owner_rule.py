"""A memory that says something is the owner's rule names the message that proves it (README "Owner rules").

The matcher (``ruling_citation.py``) is the one that checks kanban cards.
"""

from __future__ import annotations

import re
from typing import Any

from . import ruling_citation as lint
from . import source_message
from .config_schema import _truthy

LABEL = "no source message, not proof of a rule"
# Metadata of a cited save: the facts Hindsight extracts from the text can lack the id.
SOURCE_KEY = "owner_rule_source"
_LEARNED_RE = re.compile(r"^\s*(?:- )?\(learned \d{4}-\d\d-\d\d\) ")  # ``show_learned_date``
_SUFFIX_RE = re.compile(rf" \[(?:{re.escape(LABEL)}|source: [^\[\]]+)\]\s*$")


def _root() -> str:
    """The fleet home, whose config/owner-rules.jsonl holds the ``sr_`` rule ids."""
    from hermes_constants import get_default_hermes_root
    return str(get_default_hermes_root())


def refusal(text: str) -> str:
    """Why this save is refused, "" when it is not. RULING_CITATION_LINT=0 turns the refusal off, as on the board."""
    if lint.disabled() or not (bad := lint.unsourced(text, _root())):
        return ""
    return (f'Refused: "{bad[0][1]}" says this is the owner\'s rule or decision, and no message proves it. Nothing was '
            "stored. Put the source in the same sentence: the Discord message id (17-20 digits), \"Telegram msg <n>\", a "
            "message link or an owner-rule id (sr_...). Never guess an id. Without a source, save only what you know "
            "yourself and say whose choice it is.")


def metadata(text: str) -> dict[str, str]:
    """What a save of ``text`` carries: the citations of its owner-rule claims, comma-separated; {} without any.

    Every id is kept, in text order: one may be what the rule is about, and only the reader can tell it from the source."""
    root, found = _root(), {}
    for _, _, window in lint.claims(text):
        window = lint.CHANNEL_LINK_RE.sub(" ", window)  # its ids name no message
        ids = [(m.start(), m.group(0)) for m in lint.REGISTER_ID_RE.finditer(window) if lint.registered(m.group(0), root)]
        for rx in (lint.LINK_RE, lint.TELEGRAM_MSG_RE, lint.MSG_ID_RE):
            ids += [(m.start(), m.group(0).rstrip(".,;)")) for m in rx.finditer(window)]
            window = rx.sub(lambda m: " " * len(m.group(0)), window)  # an id inside a link is not a second citation
        found.update(dict.fromkeys(i for _, i in sorted(ids)))
    return {SOURCE_KEY: ", ".join(found)} if found else {}


def note(row: Any, config: Any) -> str:
    """What recall says beside a row that states an owner rule and does not name its source, else ""."""
    if not _truthy((config or {}).get("owner_rule_label", True)):
        return ""
    text, root = row.get("memory") or "", _root()
    # The kept source shows even when the extraction reworded the claim ("Ace requires ...") past the matcher, or when
    # the text names another message (what the rule is about).
    if source := (row.get("metadata") or {}).get(SOURCE_KEY):
        shown = all(re.search(rf"(?<!\w){re.escape(i)}(?!\w)", text) for i in source.split(", "))
        return "" if shown else f"source: {source}"
    # An id anywhere in the row counts: Hindsight's extraction moves it to the end ("... | Where: Discord <id>").
    if lint.direct_citation(text, root):
        return ""
    return LABEL if lint.unsourced(text, root) else ""


def noted(shown: dict, metadata: Any, config: Any) -> dict:
    """One fact as memory_search shows it: judged by its own text; a kept source is its whole document's."""
    label = note({"memory": shown["memory"], "metadata": metadata}, config)
    return {**shown, "owner_rule": label} if label else shown


def line(row: Any, config: Any) -> str:
    """The row's text as the profile and the automatic recall show it."""
    label = note(row, config)
    return f"{row['memory']} [{label}]" if label else row["memory"]


def unlabelled(text: str) -> str:
    """A line copied from the profile or the automatic recall, back to the stored text that ``supersedes`` names."""
    return _SUFFIX_RE.sub("", source_message.without(_LEARNED_RE.sub("", text)))
