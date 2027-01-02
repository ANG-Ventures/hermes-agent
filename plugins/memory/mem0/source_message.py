"""The chat message, or messages, a captured fact came from (README "Which message a fact came from").

Metadata from end to end: never part of a recalled line, so it cannot be taken for the fact's own words.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .config_schema import _truthy

# The platforms whose message ids name a message. An id of another shape (a Desktop client's request typed into the chat)
# names none there.
_SHAPE = {"discord": re.compile(r"\d{17,20}"), "telegram": re.compile(r"\d{1,12}"), "matrix": re.compile(r"\$\S{1,254}")}
_KEYS = ("platform", "chat_id", "message_id")


def _named(message: Any) -> dict[str, str]:
    """*message* as strings, {} unless it names one. The chat belongs to it: Telegram counts messages per chat."""
    platform, chat_id, message_id = (str(message.get(key) or "") for key in _KEYS)
    shape = _SHAPE.get(platform)
    return dict(zip(_KEYS, (platform, chat_id, message_id))) if shape and chat_id and shape.fullmatch(message_id) else {}


def _others(message: dict[str, str], ids: Any) -> Optional[list[str]]:
    """*ids* but for *message*'s own, None unless each has the shape of its platform's."""
    others = [i for i in ids if i != message.get("message_id")]
    return others if message and all(_SHAPE[message["platform"]].fullmatch(i) for i in others) else None


def metadata(turn: Optional[dict[str, Any]]) -> dict[str, str]:
    """The ``source_*`` keys of a turn's facts (``gateway.inbound_record.turn_message``), {} when it names no message. A
    turn of several messages adds ``source_message_ids``: all of them, the opener first, with a space between (the store
    keeps text alone, and no id holds one)."""
    message, ids = _named(turn or {}), (turn or {}).get("message_ids") or ()
    if (others := _others(message, ids)) is None:
        return {}   # one of them is no message there
    return {**{f"source_{key}": value for key, value in message.items()}, **({"source_message_ids": " ".join(ids)} if others else {})}


def added(provenance: Optional[dict[str, Any]], turn: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """*provenance* with the turn's message, unchanged without one. Hindsight gets a date with ``capture_provenance`` off
    too; the message only with it on."""
    return {**(provenance or {}), **named} if (named := metadata(turn)) else provenance


def field(row: Any, config: Any) -> dict[str, dict[str, Any]]:
    """What a memory_search result adds: {} when switched off, or when the row names no message."""
    if not _truthy((config or {}).get("show_source_message", False)):
        return {}
    meta = row.get("metadata") or {}
    message: dict[str, Any] = _named({key: meta.get(f"source_{key}") for key in _KEYS})
    if more := _others(message, str(meta.get("source_message_ids") or "").split()):
        message = {**message, "more_messages": len(more), "more_message_ids": more}
    return {"captured_from": message} if message else {}
