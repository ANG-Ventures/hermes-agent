"""What a card-event helper on a pool host needs of the board (``hermes_cli.kanban_helper_stub``), on the board's home.

Every caller goes through :func:`ask`, which follows the board-home pointer (``kanban_coordinator``), so nothing here
assumes which computer that is.

The one write is one ``task_events`` row of kind :data:`KIND` on the card, at most one per wake event
(``kanban_db_notify.write_helper_answer``). It holds the helper's whole final message, or why there is none. It is a
record, not an action: the gateway reads it and its own executor decides (``gateway.kanban_wake_pool``), so a restarted
gateway finds the answer of a helper that outlived it.

:data:`MATTERS` is the list of what moves a card for a helper's answer: a status change, a comment by a person or a
worker, a send-back. A new PR head is no board event, so :func:`moved` compares the heads. Everything else, heartbeats
and placement lines above all, leaves the answer valid.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from hermes_cli.kanban_coordinator import READ_TOOLS
from hermes_cli.kanban_event_status import STATUS_CHANGING_KINDS

KIND = "boomerang_helper_answer"
#: The board tools a helper has. Not ``kanban_list``: it promotes cards whose parents are done before it lists.
TOOLS = READ_TOOLS - {"kanban_list"}
FINAL_MAX = 60_000          # characters of a final message kept, from its end: the verdict block is last
#: Status-event kinds that say where or when a card runs, not what it is: the card stays in the status it had.
_PLACEMENT = frozenset({"placement_reroute", "door_held", "door_fault", "workspace_refused", "assigned"})
MATTERS = (STATUS_CHANGING_KINDS - _PLACEMENT) | {"commented"}


def matters(kind: str, payload: Any) -> bool:
    """Whether an event moves the card for a helper's answer. A comment whose author cannot be read counts."""
    if kind != "commented":
        return kind in MATTERS
    from hermes_cli.kanban_identity import MOVED_NOISE_CHILDREN, is_machine_author
    author = str((payload if isinstance(payload, dict) else {}).get("author") or "").strip().lower()
    return not (author.startswith("unverified:") or is_machine_author(author, children=MOVED_NOISE_CHILDREN))


def newest(events: Iterable[Any]) -> int:
    """Id of the newest of a card's events that matters; 0 when none does."""
    from hermes_cli.kanban_identity import actor_evaluation
    with actor_evaluation():
        return max((int(e.id) for e in events if matters(e.kind, e.payload)), default=0)


def _events(board: Optional[str], task_id: str) -> list:
    from hermes_cli.kanban_db_notify import read_wake_card
    return read_wake_card(task_id, 0, board=board).events


def _state(board: Optional[str], task_id: str) -> dict:
    """The state of the card now. Its number is read first: what lands after that is newer, so an answer about a card
    that changed in between is refused, never applied to a state nobody read."""
    from gateway.kanban_boomerang_wake import card_snapshot
    as_of = newest(_events(board, task_id))
    snap = card_snapshot(board, task_id)
    return {"as_of": as_of, "status": snap["status"], "pr": snap["pr"], "head": snap["head"]}


def home_op(op: str, board: Optional[str] = None, *, task_id: str, event_id: int = 0, record: Optional[dict] = None) -> Any:
    """``kanban_coordinator.READERS["helper"]``: one of the four calls, on the computer that holds the board."""
    if op == "state":
        return _state(board, task_id)
    if op == "write":
        from hermes_cli.kanban_db import redact_review_value
        from hermes_cli.kanban_db_notify import write_helper_answer
        value = {**redact_review_value(record or {}), "claim_event_id": int(event_id)}      # it stays on the card
        if isinstance(value.get("final"), str):
            value["final"] = value["final"][-FINAL_MAX:]
        return write_helper_answer(task_id, int(event_id), KIND, value, board=board)
    if op == "read":
        return next((e.payload for e in _events(board, task_id)
                     if e.kind == KIND and (e.payload or {}).get("claim_event_id") == int(event_id)), None)
    if op == "event":
        return next(([e.kind, e.payload] for e in _events(board, task_id) if e.id == int(event_id)), None)
    raise ValueError(f"no helper call {op!r}")


def ask(op: str, board: Optional[str] = None, **args: Any) -> Any:
    """:func:`home_op` here, or on the board's home when the board is on another computer."""
    from hermes_cli import kanban_coordinator as coordinator
    pointer = coordinator.away()
    if pointer is not None:
        return coordinator.at_home("helper", pointer, op=op, board=board, **args)
    return home_op(op, board, **args)


def moved(seen: dict, board: Optional[str], task_id: str) -> Optional[str]:
    """Why an answer about the card as ``seen`` is not applied now: something that matters happened since, or GitHub did
    not name its PR's head, then or now, so nobody can say. None: nothing moved."""
    now = ask("state", board, task_id=task_id)
    if now["as_of"] > int(seen["as_of"]) or any(now[k] != seen.get(k) for k in ("status", "pr")):
        return "card moved since"
    if now["pr"] and not (now["head"] and seen.get("head")):
        return "PR head could not be read"
    return "card moved since" if now["head"] != seen.get("head") else None
