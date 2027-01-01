"""Who may move the kanban board, and when a home that closed for a move opens again by itself (t_305dfc48).

Any computer with an ssh login on the board's home can type a move there or send its steps. Two rules keep a board
from leaving, and a first home from being taken over, by such a call alone:

- the board's home gives it away (:func:`consent`) only to a caller with the operator's token
  (``<root>/kanban/operator-token``, the file ``kanban admit`` and the ``--operator`` flags are checked against). A
  home without such a file agrees to a move typed on itself, and to its first home bringing the board back;
- a computer that follows the board on one home (pointer ``away``) takes a board from, and is pointed elsewhere by, that
  home only (:func:`stranger`), whatever epoch another computer names. The operator's token, given to ``point``
  on that computer, overrides it there; a move sends the token to nobody but the home that gives the board.

A step takes the token from its caller only (:func:`take_token_from`), never from the ``.env`` of the home it runs on.

Both stop a mistake or a program, not a person. A login that may run these verbs may also read the token file and write
the pointer file, so the giver a step names is not proved here. Where that matters the key of that login is the boundary.
"""
from __future__ import annotations

import os
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING

from hermes_cli.kanban_move_steps import OPERATOR_TOKEN, MoveRefused

if TYPE_CHECKING:
    from hermes_cli.kanban_coordinator import Pointer


def _token_state() -> str:
    from hermes_cli import kanban_db as kb
    return kb._operator_token_state()


def consent(root: Path, *, over_ssh: bool, to: str = "") -> dict:
    """The board's home agrees to give the board to the computer ``to``, or MoveRefused. ``over_ssh``: asked by a
    command of its own (a move typed on another computer), not by a move typed on this one."""
    from hermes_cli.kanban_coordinator import _pointer_file, same_host
    path, state = Path(root) / "kanban" / "operator-token", _token_state()
    if state == "ok":
        return {"agreed": "operator token"}
    try:
        held = bool(path.read_text(encoding="utf-8-sig").strip())
    except FileNotFoundError:
        held = False
    if not held and not over_ssh:
        return {"agreed": "typed here"}
    origin = _pointer_file(root).origin
    if not held and to and origin and same_host(to, origin, root):
        return {"agreed": "its first home"}
    here = socket.gethostname()
    raise MoveRefused(f"{here} has the board and does not give it to {to or 'another computer'} on this call; nothing was changed. " + (
        f"Set {OPERATOR_TOKEN} to what {path} holds on {here} ({state.replace('_', ' ')})" if held else
        f"{here} has no {path}, so run the move on {here}"))


def stranger(root: Path, pointer: Pointer, giver: str, origin: str = "") -> str:
    """Why the home ``root`` with ``pointer`` does not take a board from ``giver``, or its word where the board is;
    "" when it does. ``origin``: the first home of the board it offers."""
    from hermes_cli.kanban_coordinator import AWAY, MOVING, same_host
    if pointer.state == AWAY and not same_host(pointer.home, giver, root):
        why = f"the board it follows is on {pointer.home}, not on {giver or 'the caller'}"
    elif pointer.state == MOVING and pointer.move and origin and pointer.origin and not same_host(pointer.origin, origin, root):
        why = f"half of {pointer.origin}'s board is in place there, and this one was first on {origin}"
    else:
        return ""
    state = _token_state()
    return "" if state == "ok" else (
        f"{socket.gethostname()} refuses the board of {giver or 'the caller'}: {why}; nothing was changed. Run the move on the "
        f"computer that has the board. To make this one follow another home (operator token: {state.replace('_', ' ')}): here, "
        "`hermes kanban coordinator point --state away --home <it> --ssh <how to reach it> --remote-cmd hermes --epoch <its epoch> "
        "--operator-token-on-stdin`, its first stdin line {\"operator_token\": \"<what kanban/operator-token holds>\"}")


def _closed_in_vain(pointer: Pointer, record: dict) -> bool:
    from hermes_cli.kanban_coordinator import MOVING
    return bool(pointer.state == MOVING and not pointer.move and record.get("reopens_at") and not record.get("asked")
                and not record.get("taken") and time.time() >= float(record["reopens_at"]))


def reopen(root: Path, pointer: Pointer) -> Pointer:
    """``pointer``, or the one written now when this home closed for a move that did not come to its question within
    the time it had (its process died, a connection hangs). No other home has the board: the new one is asked only
    after :func:`kanban_coordinator.asking` was answered here, and the lock makes that one or the other."""
    from hermes_cli import kanban_coordinator as kco
    if not _closed_in_vain(pointer, kco._record(root)):
        return pointer
    with kco._taking(root, "closed.lock"):
        now, record = kco._pointer_file(root), kco._record(root)
        if not _closed_in_vain(now, record):
            return now
        kco._write_record(root, {**record, "final": False})      # before the pointer, as `point` does
        kco.write_pointer(root, kco.Pointer(kco.HERE, socket.gethostname(), "", "", int(record.get("back") or 0),
                                            int(time.time()), origin=now.origin))
        (root / "kanban" / kco.STAGING / kco.RECORD).unlink(missing_ok=True)
        kco._release(root, str(record.get("token") or ""))
        return kco._pointer_file(root)


def still_closed(root: Path, token: str) -> None:
    """Raise when this home is no longer closed for the move ``token``: it opened again while its final pack ran."""
    from hermes_cli import kanban_coordinator as kco
    if kco._record(root).get("token") != token or kco._pointer_file(root).state != kco.MOVING:
        raise MoveRefused(f"this home opened again during the final pack of move {token}; that move is over")


def take_token_from(sent: dict) -> None:
    """The caller's operator token, sent on stdin, as this process's own (``kanban_db._operator_token_state``)."""
    token = sent.get("operator_token")
    os.environ[OPERATOR_TOKEN] = token if isinstance(token, str) else ""
