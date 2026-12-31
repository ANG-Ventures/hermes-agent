"""The chat message a captured fact came from (README "Which message a fact came from").

Kept with every fact of a turn; shown on recall with ``show_source_message``, default off.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .config_schema import _truthy

# The platforms whose message ids name a message, and how one is written. hermes-home's ``scripts/settled.py source`` opens the
# bare Discord id and "Telegram msg <n>" (the owner's chat with Apollo); it has no Matrix read. An id of another shape (a Desktop client's request typed into the chat) names no message there.
_SHAPE = {"discord": (re.compile(r"\d{17,20}"), "Discord {}"), "telegram": (re.compile(r"\d{1,12}"), "Telegram msg {}"),
          "matrix": (re.compile(r"\$[^\s\[\],]{1,254}"), "matrix:{}")}
_SUFFIX_RE = re.compile(r" \[captured from [^\[\]]+\]\s*$")


def metadata(turn: Optional[dict[str, Any]]) -> dict[str, str]:
    """The ``source_*`` keys of a turn's facts, {} when no chat message opened it. The store writes several facts from one
    turn and does not say which message each is from, so ``source_message_rule`` says how the id was picked:

    ``only``             the turn holds one message
    ``only_with_words``  the one message of several that has any text
    ``first``            the first of several
    ``one_of_several``   one of several; which place it had was lost in a restart
    """
    turn = turn or {}
    shape, _ = _SHAPE.get(turn.get("platform") or "", (None, ""))
    said = [(i if i and shape and shape.fullmatch(i) else None, words) for i, words in turn.get("messages") or ()]
    ids = [i for i, _ in said if i]
    if not ids:
        return {}
    worded = [i for i, words in said if words]
    if len(said) == 1:
        picked, rule = ids[0], "only"
    elif len(worded) == 1 and worded[0]:
        picked, rule = worded[0], "only_with_words"
    else:
        picked, rule = ids[0], "first" if said[0][0] else "one_of_several"
    out = {"source_platform": turn["platform"], "source_message_id": picked, "source_message_rule": rule}
    if chat := turn.get("chat_id"):
        out["source_chat_id"] = str(chat)
    if len(ids) > 1:
        out["source_message_ids"] = ", ".join(ids)
    return out


def added(provenance: Optional[dict[str, Any]], turn: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """*provenance* with the turn's message; None (capture_provenance off) stays None."""
    return provenance if provenance is None else {**provenance, **metadata(turn)}


def reference(row: Any, config: Any) -> str:
    """``Discord <id>`` of a recalled row, "" when switched off or when the row names no message."""
    if not _truthy((config or {}).get("show_source_message", False)):
        return ""
    meta = row.get("metadata") or {}
    message_id = str(meta.get("source_message_id") or "")
    shape, form = _SHAPE.get(meta.get("source_platform") or "", (None, ""))
    if not (shape and shape.fullmatch(message_id)):
        return ""
    several = "" if meta.get("source_message_rule") in ("only", "only_with_words") else ", one of several messages"
    return form.format(message_id) + several


def field(row: Any, config: Any) -> dict[str, str]:
    """What a memory_search result adds."""
    return {"captured_from": ref} if (ref := reference(row, config)) else {}


def suffix(row: Any, config: Any) -> str:
    """What the automatic recall adds behind a line. Not "source:", which there means a message that proves a rule."""
    return f" [captured from {ref}]" if (ref := reference(row, config)) else ""


def without(text: str) -> str:
    return _SUFFIX_RE.sub("", text)
