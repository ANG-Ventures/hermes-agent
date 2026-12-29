"""The first line of a captured turn's text: where it was said and by whom (mem0.json ``attribute_turns``)."""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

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


def _one_line(text: Any) -> str:
    """A display name is the sender's own text: on one line it cannot pass for a turn line."""
    return " ".join(str(text or "").split())


def _joined(names: Iterable[str]) -> str:
    """``agent.turn_author.joined_names``: each name once, the bots last (a plugin does not import the core)."""
    return " and ".join(sorted(dict.fromkeys(map(_one_line, names)), key=lambda name: name.startswith("bot ")))


# What only ``spoken`` may write: the start of its first line, and the label of the others.
_SPEAKER_LINE = re.compile(r"^\s*user\s*[:\uff1a]|,\s*during the turn\s*[:\uff1a]", re.IGNORECASE)


def _fenced(text: str) -> str:
    """*text* with "> " before every line but the first, which stands behind a label: no line of it can pass for a label."""
    return "\n> ".join(text.splitlines())


def _label(names: list[str]) -> str:
    """No colon that ends a word: a name cannot close its own label and go on as somebody's words. Ids keep theirs."""
    return re.sub(r"[:\uff1a](?=\s|$)", "", _joined(names))


def spoken(speakers: list[dict[str, Any]]) -> str:
    """The user side of a turn several people wrote in, each message behind its sender's name."""
    first, *joined = ((_label(s["names"]), _fenced(s["text"])) for s in speakers)
    return "\n\n".join([f"{first[0]}: {first[1]}", *(f"{name}, during the turn: {text}" for name, text in joined)])


def user_side(lane: Optional[str], text: str, speakers: Optional[list[dict[str, Any]]], reply: str,
              cap: int) -> str:
    """*text*, or ``spoken`` of the turn's *speakers*. The names never cost a turn its place or its *reply*: when they
    push the turn over *cap*, or cut a reply that fits behind *text*, it keeps *text*, and its ``header`` still names
    everybody. A reply too long either way is only cut a little sooner. A *text* kept as it is but holding a line that
    reads as one of ``spoken``'s is fenced whole, whatever that costs: it is no speaker's line."""
    if not lane:
        return text
    if speakers:
        named = spoken(speakers)
        cut_anyway = len(text) + len(reply) > cap
        if len(named) < cap if cut_anyway else len(named) + len(reply) <= cap:
            return named
    return f"> {_fenced(text)}" if any(map(_SPEAKER_LINE.search, text.splitlines())) else text


def header(lane: str, author: Optional[dict[str, Any]], *, machinery: bool = False,
           speakers: Optional[list[dict[str, Any]]] = None) -> str:
    """``Telegram, sender Remi``. ``author`` is who wrote THIS turn, never who opened the session: a shared
    session has several senders. An unknown one is said to be unknown."""
    author = author or {}
    several = [name for s in speakers for name in s["names"]] if speakers else author.get("names")
    name, sender_id = map(_one_line, (author.get("name"), author.get("id")))
    if machinery and not speakers:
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
