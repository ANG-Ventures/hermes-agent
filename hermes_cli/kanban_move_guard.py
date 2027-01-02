"""Who may move the kanban board, and when a home that closed for a move opens again by itself (t_305dfc48).

Any computer with an ssh login on the board's home can type a move there or send its steps. Two rules keep a board
from leaving, and a first home from being taken over, by such a call alone:

- the board's home gives it away (:func:`consent`) only to a caller with the operator's token
  (``<root>/kanban/operator-token``, the file ``kanban admit`` and the ``--operator`` flags are checked against),
  wherever the move is typed. A home without such a file gives it to nobody until it has one;
- a computer that follows the board on one home (pointer ``away``) takes a board from, and is pointed elsewhere by, that
  home only (:func:`stranger`), whatever epoch another computer names. The operator's token, given to ``point``
  on that computer, overrides it there; a move sends the token to nobody but the home that gives the board.

The token comes from the caller only (:func:`take_token_from`): a step gets it on stdin, ``move`` from the environment
it was started with. Never from the ``.env`` of the home it runs on.

Both stop a mistake or a program, not a person. A login that may run these verbs may also read the token file and write
the pointer file, so the giver a step names is not proved here. Where that matters the key of that login is the boundary.
"""
from __future__ import annotations

import contextlib
import os
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Sequence

from hermes_cli import kanban_move_steps as steps
from hermes_cli.kanban_move_steps import OPERATOR_TOKEN, MoveRefused

if TYPE_CHECKING:
    from hermes_cli.kanban_coordinator import Pointer


def _token_state() -> str:
    from hermes_cli import kanban_db as kb
    return kb._operator_token_state()


def consent(root: Path, *, to: str = "") -> dict:
    """The board's home agrees to give the board to the computer ``to``, or MoveRefused. A move typed on this computer
    is no exception: an ssh login can type one here."""
    path, state, here = Path(root) / "kanban" / "operator-token", _token_state(), socket.gethostname()
    if state == "ok":
        return {"agreed": "operator token"}
    try:
        held = bool(path.read_text(encoding="utf-8-sig").strip())
    except FileNotFoundError:
        held = False
    raise MoveRefused(f"{here} has the board and does not give it to {to or 'another computer'} on this call; nothing was changed. " + (
        f"Set {OPERATOR_TOKEN} to what {path} holds on {here} ({state.replace('_', ' ')}) where you type the move; a .env does not count"
        if held else f"{here} has no operator token: write one to {path} (`openssl rand -hex 32`, mode 600), then set "
                     f"{OPERATOR_TOKEN} to it where you type the move"))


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
        steps.drop_on_disk(root / "kanban" / kco.STAGING / kco.RECORD)
        kco._release(root, str(record.get("token") or ""))
        return kco._pointer_file(root)


def still_closed(root: Path, token: str) -> None:
    """Raise when this home is no longer closed for the move ``token``: it opened again while its final pack ran."""
    from hermes_cli import kanban_coordinator as kco
    if kco._record(root).get("token") != token or kco._pointer_file(root).state != kco.MOVING:
        raise MoveRefused(f"this home opened again during the final pack of move {token}; that move is over")


def closed(db_path: Path) -> bool:
    """Whether the board of ``db_path`` is not this computer's to write; a pointer that cannot be read counts as that."""
    from hermes_cli.kanban_coordinator import KanbanBoardAway, refuse_if_away
    try:
        refuse_if_away(db_path)
    except (KanbanBoardAway, OSError, ValueError):
        return True
    return False


@contextlib.contextmanager
def no_dispatch(dbs: Sequence[Path]) -> Iterator[None]:
    """Hold the dispatch lock of every board in ``dbs``, for a last pack. A tick (or an admit, or a unit started at once)
    that was under way opened its board before this home closed, and a card it claimed after the copy would start here
    and again on the new home. It claims under this lock only, and when it takes the lock again after the pack it finds
    the board closed and ends (``TickLockWindow.hold``). Waited for before the home closes: a tick that does not end
    costs the move, not the board."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_cli.kanban_dispatch_turn import tick_lock
    until = time.monotonic() + steps.left(steps.TICK_S)
    with contextlib.ExitStack() as held:
        own = kco._own_move.set(True)       # this move's own second try, on a home it closed already
        try:
            for db in dbs:
                lock = held.enter_context(tick_lock(db, max(0.0, until - time.monotonic())))
                if not lock.held:
                    raise MoveRefused(f"a dispatcher tick or a start still holds {db} after {lock.waited_s:.0f} s (pid "
                                      f"{lock.holder.get('pid') or 'unknown'}); the board stays open here. Run `hermes kanban "
                                      "dispatch-pause`, wait for the tick to end, and move again")
        finally:
            kco._own_move.reset(own)
        yield


# -- the new home starts no card until somebody looked -------------------------------------------------------------

def _arrival(token: str) -> str:
    return f"board move {token}"


def arrive_paused(root: Path, token: str, giver: str) -> None:
    """Pause this home's dispatcher before it has the board. A pause that is set already stays as it is."""
    from hermes_cli import kanban_dispatch_pause as pause
    if not pause.is_paused():
        path = pause.engage(f"the board arrived from {giver}; look at it, then resume", by=_arrival(token))
        steps._to_disk(path)
        steps._to_disk(path.parent)


def not_arrived(token: str) -> None:
    """Lift the pause of a move that did not bring the board after all."""
    from hermes_cli import kanban_dispatch_pause as pause
    if (pause.get_state() or {}).get("by") == _arrival(token):
        pause.disengage()


# -- an old home that waits for an answer nobody brings ------------------------------------------------------------

def _paged(root: Path) -> Path:
    from hermes_cli.kanban_coordinator import STAGING
    return root / "kanban" / STAGING / "stuck-paged"


def stuck(root: Path, pointer: Pointer) -> str:
    """What to page when this home closed for a move, was told that the new home is about to be asked, and heard nothing
    for :data:`kanban_move_steps.STUCK_S`; "" when that is not so or was paged (:func:`said_stuck`). Such a home
    never opens by itself: the new one may have the board."""
    from hermes_cli import kanban_coordinator as kco
    record = kco._record(root) if pointer.state == kco.MOVING else {}
    if not record.get("asked") or record.get("taken") or time.time() < float(record.get("asked_at") or 0) + steps.STUCK_S:
        return ""
    with contextlib.suppress(FileNotFoundError):
        if _paged(root).read_text(encoding="utf-8-sig").strip() == record["token"]:
            return ""
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(record.get("asked_at") or 0)))
    typed = (record.get("mover") or {}).get("host") or "another computer"
    return (f"The board is closed on {socket.gethostname()} since the move {record['token']} to {record.get('to') or 'another computer'}: "
            f"at {at} that computer was about to be asked to take it, and no answer came back. No card starts and nothing is "
            f"written here until the move is ended. Run `{kco.RECOVER}` on {socket.gethostname()}, or on {typed}, where the move "
            "was typed: it asks the new home and opens the board where it is.")


def said_stuck(root: Path) -> None:
    from hermes_cli.kanban_coordinator import _record
    steps.write_on_disk(_paged(root), str(_record(root).get("token") or "") + "\n")


def take_token_from(sent: dict) -> None:
    """The caller's operator token, as this process's own (``kanban_db._operator_token_state``)."""
    token = sent.get("operator_token")
    os.environ[OPERATOR_TOKEN] = token if isinstance(token, str) else ""
