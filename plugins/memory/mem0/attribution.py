"""The first line of a captured turn's text: where it was said and by whom (mem0.json ``attribute_turns``)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Optional

# The surfaces of the machine itself: a turn there without a named author is the owner's.
_LOCAL_LANES = frozenset({"cli", "tui", "desktop", "oneshot", "local", "acp"})

_NAME_MARKS = "'\u2019.-_()@&/#+*\u00b7\u30fb"
_COLON_LETTERS = "\u02d0\ua4fd\u0903\u0a83"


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


def _one_line(text: Any) -> str:
    """A display name is the sender's own text: on one line it cannot pass for a turn line."""
    return " ".join(str(text or "").split())


def _joined(names: Iterable[str]) -> str:
    """``agent.turn_author.joined_names``: each name once, the bots last (a plugin does not import the core)."""
    return " and ".join(sorted(dict.fromkeys(map(_one_line, names)), key=lambda name: name.startswith("bot ")))


def _block(text: str) -> str:
    """*text* with "> " before every line: whatever it says, no line of it can pass for a label."""
    return "\n".join(f"> {line}" for line in text.splitlines())


def _plain(name: str) -> str:
    """The letters, digits, emoji and usual name marks of *name*. A colon stays inside an id (``@lee:example.org``); what
    only looks like one goes, also the four letters that do."""
    kept = "".join(c for c in _one_line(name) if c in " :" + _NAME_MARKS
                   or c not in _COLON_LETTERS and (unicodedata.category(c)[0] in "LMN" or unicodedata.category(c) == "So"))
    return _one_line(re.sub(r"(?<![A-Za-z0-9]):|:(?![A-Za-z0-9])", "", kept)) or "an unknown sender"


def _label(speaker: dict[str, Any]) -> str:
    """Plain names: one cannot open its own block and go on as somebody's words."""
    names = _joined(map(_plain, speaker["names"]))
    return f"{names}, during the turn" if speaker.get("during") else names


def user_side(text: str, speakers: Optional[list[dict[str, Any]]], *, shared: bool) -> str:
    """The user side as it is stored. In a *shared* chat every message is a block, behind its writer's name when several
    wrote (*speakers*; a single record is the turn's one message as its writer sent it). Elsewhere there is one person,
    and it is *text*."""
    if speakers and len(speakers) == 1:
        return _block(speakers[0]["text"])
    if speakers:
        return "\n\n".join(f"{_label(s)}: {_block(s['text'])}" for s in speakers)
    return _block(text) if shared else text


def header(lane: str, author: Optional[dict[str, Any]], *, machinery: bool = False,
           speakers: Optional[list[dict[str, Any]]] = None) -> str:
    """``Telegram, sender Remi``. ``author`` is who wrote THIS turn, never who opened the session: a shared
    session has several senders. An unknown one is said to be unknown."""
    author = author or {}
    merged = speakers is not None and len(speakers) > 1
    several = [name for s in speakers or () for name in s["names"]] if merged else author.get("names")
    name, sender_id = map(_one_line, (author.get("name"), author.get("id")))
    if machinery and not merged:
        who = "automatic notice, not a person's words"
    elif several:
        who = f"sender {_joined(several)}"
    elif author.get("is_bot"):
        who = f"bot {name or sender_id}"
    elif name:
        who = f"sender {name}"
    elif lane in _LOCAL_LANES:
        who = "the owner"
    else:
        who = f"sender {sender_id}" if sender_id else "sender not known"
    return f"{_surface(lane)}, {who}"
