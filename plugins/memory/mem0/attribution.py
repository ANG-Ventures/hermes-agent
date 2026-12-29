"""The first line of a captured turn's text: where it was said and by whom (mem0.json ``attribute_turns``)."""

from __future__ import annotations

from typing import Any, Optional

# The surfaces of the machine itself: a turn there without a named author is the owner's.
_LOCAL_LANES = frozenset({"cli", "tui", "desktop", "oneshot", "local", "acp"})


def lane_of(kwargs: dict[str, Any]) -> str:
    """Best-effort lane/source label for pin-window provenance.

    Gateway sessions pass platform (discord/telegram/etc.). CLI/cron/subagent
    paths may not have a raw sender id, so lane is required for reversible
    provenance of pin-on writes where orig_sender_id is absent.
    """
    for key in ("platform", "source", "agent_context"):
        value = str(kwargs.get(key) or "").strip()
        if value:
            return value
    return "unknown"


def _surface(lane: str) -> str:
    if lane in _LOCAL_LANES:
        return "Local session at the machine"
    from gateway.platform_registry import platform_registry
    entry = platform_registry.get(lane)
    return entry.label if entry else lane.replace("_", " ").capitalize()


def header(lane: str, author: Optional[dict[str, Any]], *, machinery: bool = False) -> str:
    """``Telegram, sender Remi``. ``author`` is who wrote THIS turn, never who opened the session: a shared
    session has several senders. An unknown one is said to be unknown."""
    author = author or {}
    # A display name is the sender's own text: on one line it cannot pass for a turn line.
    name, sender_id = (" ".join(str(v or "").split())
                       for v in (" and ".join(author.get("names") or ()) or author.get("name"), author.get("id")))
    if machinery:
        who = "automatic notice, not a person's words"
    elif author.get("is_bot"):
        who = f"bot {name or sender_id}"
    elif name:
        who = f"sender {name}"
    elif lane in _LOCAL_LANES:
        who = "the owner"
    else:
        who = f"sender {sender_id}" if sender_id else "sender not known"
    return f"{_surface(lane)}, {who}"
