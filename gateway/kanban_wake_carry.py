"""Lines a chat reads with its next message, whatever starts that turn (t_c9994094).

An event that a wake helper finished by itself starts no turn, and its ``boomerang handled`` line goes to the agent log,
which no chat reads. For a chat with ``wide_actions`` on, the line is also kept here, by session key, until the chat's
next turn: :func:`peek` gives the note that rides on that turn's message. A line is forgotten when a later turn finds it
in the chat's transcript, so a turn that died or failed before it was saved does not lose it. A runtime that saves no
notes, or a compaction, would repeat it: after ``RIDES_MAX`` turns it is forgotten anyway. The full text is a comment on
the card.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

FILENAME = "kanban_wake_carry.json"
#: Lines kept for one chat. An older one goes first: its text is on its card.
LINES_MAX = 30
LINE_MAX = 400
RIDES_MAX = 3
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


def _load(path: Path) -> dict:
    """``{chat: {line id: [text, turns it rode on]}}``. Only a missing file is empty: an unreadable one raises, because
    a write over it would lose every chat's lines."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def _change(key: str, change: Any) -> None:
    from utils.files import atomic_json_write

    path = _path()
    with _LOCK:
        chats = _load(path)
        lines = change(dict(chats.get(key) or {}))
        chats.pop(key, None)
        if lines:
            chats[key] = lines
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, chats)


def add(key: str, line_id: str, text: str) -> None:
    """Keep one line for the chat ``key`` (blocking). The same id again replaces its line."""
    text = " ".join(text.split()).translate(_NO_BRACKETS)[:LINE_MAX]
    _change(key, lambda lines: dict([*((i, t) for i, t in lines.items() if i != line_id), (line_id, [text, 0])][-LINES_MAX:]))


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


def _shown(line_id: str, text: str) -> str:
    """One line of the note. Its id tells it from an earlier event of the card with the same words."""
    return f"- {text} ({line_id})"


def _read(key: str, history: Any = ()) -> Carry:
    """The chat's kept lines, without those its transcript has and those that rode often enough (both are forgotten)."""
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin

    lines = _load(_path()).get(key)
    if not lines:
        return Carry()
    rows = [row for row in history or () if isinstance(row, dict) and row.get("role") == "user"]
    over = {i for i, (text, rides) in lines.items() if rides >= RIDES_MAX or any(
        GatewayTurnPersistenceMixin._row_carries_note(row, _shown(i, text)) for row in rows)}  # noqa: SLF001
    if over:
        _change(key, lambda now: {i: line for i, line in now.items() if i not in over})
    left = {i: text for i, (text, _rides) in lines.items() if i not in over}
    if not left:
        return Carry()
    return Carry("[Card events a helper finished since your last message. Nothing to do; the full text is on each card.\n"
                 + "\n".join(_shown(i, text) for i, text in left.items()) + "]", key, tuple(left))


async def peek(session_key: str | None, history: Any) -> Carry:
    """What the chat's next turn has to carry; ``history``: its transcript so far. Never raises: the turn runs without it."""
    if not session_key:
        return Carry()
    try:
        return await asyncio.to_thread(_read, session_key, history)
    except Exception as exc:  # health: allow BLE001 -- the lines stay for a later turn
        logger.warning("kanban wake carry: not read: %s", exc)
        return Carry()


def rides(carry: Carry) -> str:
    """The note, for the turn that starts now. Counted off the event loop; its lines stay until the transcript has them."""
    def count() -> None:
        try:
            _change(carry.key, lambda lines: {i: [t, n + (i in carry.ids)] for i, (t, n) in lines.items()})
        except Exception as exc:  # health: allow BLE001 -- uncounted, it may ride once more
            logger.warning("kanban wake carry: turn not counted: %s", exc)

    if carry.ids:
        asyncio.get_running_loop().run_in_executor(None, count)
    return carry.note
