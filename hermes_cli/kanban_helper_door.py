"""What a card-event helper's own shell may do on a board that is on another computer (t_bef1b677).

``kanban_coordinator`` forwards no call of a delegate child: the home cannot see that it is one. A card-event helper is a
delegate child whose brief tells it to read its card, and ``comment`` is the one board write such a child has with the
board here (``kanban._DELEGATED_CHILD_DENIED_ACTIONS``). Everything else a helper asks for is its verdict, which the
gateway's executor writes. So the helper gets a door of that size: :data:`VERBS`, on the card of its event.

The gateway has a grant minted on the home right before it starts the helper (:func:`opened`; the record is the one of
``kanban_helper_record``: the card keeps the digest, the event and the end of its time). It goes into the environment of
the helper's commands (``agent.delegation_context``) and with each forwarded call; the home checks it and runs the call
as a delegate child's (:func:`admit`), so a comment is signed ``(subagent)`` and every other write is refused there too.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
from typing import Iterator, Optional

from agent.delegation_context import KANBAN_HELPER_DOOR, KANBAN_HELPER_DOOR_ENV
from hermes_cli.kanban_board_home import on_board_home

READS = frozenset({"show", "runs", "attachments"})
VERBS = READS | {"comment"}


@on_board_home()
def _mint(board: Optional[str], task_id: str, event_id: int, seconds: float) -> str:
    from hermes_cli.kanban_helper_record import GRANT, KIND, _digest
    from hermes_cli.kanban_wakes import mint_helper_grant
    token = secrets.token_urlsafe(32)
    mint_helper_grant(task_id, event_id, GRANT, KIND, _digest(token), seconds, board=board)
    return token


@contextlib.contextmanager
def opened(entry: Optional[dict], seconds: float) -> Iterator[None]:
    """Around the start of the helper of the claim ``entry``. Nothing with the board here, or for a child of no event."""
    from hermes_cli.kanban_coordinator import away
    if entry is None or away() is None:
        yield
        return
    at = {"board": entry.get("board") or "default", "task_id": entry["task_id"], "event_id": int(entry["event_id"])}
    token = KANBAN_HELPER_DOOR.set(json.dumps({**at, "grant": _mint(*at.values(), seconds)}))
    try:
        yield
    finally:
        KANBAN_HELPER_DOOR.reset(token)


def carried() -> Optional[dict]:
    """The door of the helper this call is made by, or None."""
    try:
        door = json.loads(KANBAN_HELPER_DOOR.get() or os.environ.get(KANBAN_HELPER_DOOR_ENV) or "null")
    except ValueError:
        return None
    return door if isinstance(door, dict) else None


def refusal(door: dict, args: argparse.Namespace) -> str:
    """Why the helper may not make this call, or ""."""
    verb = args.kanban_action
    if verb not in VERBS:
        return f"a card-event helper has no `kanban {verb}` there, only {', '.join(sorted(VERBS))}"
    named = [b for b in (getattr(args, "board", None), getattr(args, "verb_board", None)) if b is not None]
    if args.task_id != door["task_id"] or any(b != door["board"] for b in named):
        return f"this helper's grant is for {door['task_id']} on board {door['board']} only"
    if getattr(args, "grant", None):
        return "a card-event helper comments under its own name, without --grant"
    return ""


def admit(door: dict, argv: list) -> list:
    """On the board's home: the helper's call ``argv`` with its board named, once its grant is good. Raises
    ``PermissionError``. From here on this process is a delegate child's."""
    from hermes_cli import kanban
    from hermes_cli.kanban_helper_record import GRANT, KIND, _digest
    from hermes_cli.kanban_wakes import helper_grant_refusal
    from hermes_constants import DELEGATED_CHILD_ENV_MARKER
    try:
        args = kanban._slash_parser()[0].parse_args(argv)
    except (SystemExit, argparse.ArgumentError) as exc:
        raise PermissionError(f"the call cannot be read: {exc}") from None
    why = refusal(door, args) or helper_grant_refusal(door["task_id"], int(door["event_id"]), GRANT, KIND,
                                                      _digest(door["grant"]), board=door["board"])
    if why:
        raise PermissionError(why)
    os.environ[DELEGATED_CHILD_ENV_MARKER] = "1"        # every board of this home
    return ["--board", door["board"], *argv]
