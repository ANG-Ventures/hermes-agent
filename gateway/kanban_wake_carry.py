"""Lines a chat reads with its next message, whatever starts that turn (t_c9994094).

An event that a wake helper finished by itself starts no turn, and its ``boomerang handled`` line goes to the agent log,
which no chat reads. For a chat with ``wide_actions`` on, the line is also kept here, by session key, until the chat's
next turn: :func:`peek` gives the note that rides on that turn's message, :func:`sent` forgets its lines. A crash between
the two repeats a line and never loses one. The full text is a comment on the card.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

FILENAME = "kanban_wake_carry.json"
#: Lines kept for one chat. An older one goes first: its text is on its card.
LINES_MAX = 30
LINE_MAX = 400
# The note stands in brackets; a helper's words must not close them early.
_NO_BRACKETS = str.maketrans("[]", "()")
_LOCK = threading.Lock()


class Carry(NamedTuple):
    note: str = ""
    key: str = ""
    ids: tuple = ()


def _path() -> Path:
    from hermes_constants import get_process_hermes_home

    return get_process_hermes_home() / "gateway" / FILENAME


def _change(key: str, change: Any) -> None:
    from utils.files import atomic_json_write, read_json_or_empty

    path = _path()
    with _LOCK:
        chats = read_json_or_empty(path)
        lines = change(dict(chats.get(key) or {}))
        chats.pop(key, None)
        if lines:
            chats[key] = lines
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, chats)


def add(key: str, line_id: str, text: str) -> None:
    """Keep one line for the chat ``key`` (blocking). The same id again replaces its line."""
    text = " ".join(text.split()).translate(_NO_BRACKETS)[:LINE_MAX]
    _change(key, lambda lines: dict([*((i, t) for i, t in lines.items() if i != line_id), (line_id, text)][-LINES_MAX:]))


async def keep(runner: Any, handback: dict) -> bool:
    """Keep a finished event's line for its card's chat. False: not kept, and the delivery is tried again."""
    from gateway import kanban_boomerang_wake as ah

    try:
        home = await asyncio.to_thread(ah._entry_home, getattr(runner, "session_store", None), handback,  # noqa: SLF001
                                       handback.get("home_sid") or "")
        if home is not None:   # a card with no live chat has no next message; the card has the comment
            await asyncio.to_thread(add, home.session_key, str(handback["delegation_id"]), str(handback["carry"]))
        return True
    except Exception as exc:  # health: allow BLE001 -- the pending handback stays and is retried
        logger.warning("kanban wake carry: line of %s not kept: %s", handback.get("task_id"), exc)
        return False


def _read(key: str) -> Carry:
    from utils.files import read_json_or_empty

    path = _path()
    lines = read_json_or_empty(path).get(key) if path.exists() else None
    if not lines:
        return Carry()
    return Carry("[Card events a helper finished since your last message. Nothing to do; the full text is on each card.\n"
                 + "\n".join(f"- {text}" for text in lines.values()) + "]", key, tuple(lines))


async def peek(session_key: str | None) -> Carry:
    """What the chat's next turn has to carry. Never raises: the turn runs without it."""
    if not session_key:
        return Carry()
    try:
        return await asyncio.to_thread(_read, session_key)
    except Exception as exc:  # health: allow BLE001 -- the lines stay for a later turn
        logger.warning("kanban wake carry: not read: %s", exc)
        return Carry()


def sent(carry: Carry) -> None:
    """The turn has the note: forget its lines, off the event loop."""
    def forget() -> None:
        try:
            _change(carry.key, lambda lines: {i: t for i, t in lines.items() if i not in carry.ids})
        except Exception as exc:  # health: allow BLE001 -- the next turn reads the lines again
            logger.warning("kanban wake carry: lines not cleared: %s", exc)

    if carry.ids:
        asyncio.get_running_loop().run_in_executor(None, forget)
