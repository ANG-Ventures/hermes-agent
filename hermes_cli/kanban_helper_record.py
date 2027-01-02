"""What a card-event helper on a pool host needs of the board (``hermes_cli.kanban_helper_stub``), on the board's home.

Every caller goes through :func:`ask`, which follows the board-home pointer (``kanban_coordinator``), so nothing here
assumes which computer that is.

A helper is let in by its grant. The gateway has one minted for the wake event right before it starts the helper
(``mint``): a random token, of which the card keeps the digest, the event and the end of its time (:data:`GRANT`). The
token goes in the request file and over the connection's input to the helper, which shows it with every request, and
the home looks it up each time (``check``, and inside the write of the answer). It opens :data:`COMMANDS` on the one
card it was minted on, and nothing after the event has its answer, or its time is over, or a newer one was minted.

The answer is one ``task_events`` row of kind :data:`KIND` on the card, at most one per wake event
(``kanban_wakes.write_helper_answer``). It holds the helper's whole final message, or why there is none. It is a
record, not an action: the gateway reads it and its own executor decides (``gateway.kanban_wake_pool``), so a restarted
gateway finds the answer of a helper that outlived it.

:data:`MATTERS` is the list of what moves a card for a helper's answer: a status change, a comment by a person or a
worker, a send-back. A new PR head is no board event, so :func:`moved` compares the heads. Everything else, heartbeats
and placement lines above all, leaves the answer valid.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Iterable, Optional

from hermes_cli.kanban_coordinator import READ_TOOLS
from hermes_cli.kanban_event_status import STATUS_CHANGING_KINDS

KIND = "boomerang_helper_answer"
GRANT = "boomerang_helper_grant"
#: The board tools a helper has. Not ``kanban_list``: it promotes cards whose parents are done before it lists.
TOOLS = READ_TOOLS - {"kanban_list"}
COMMANDS = TOOLS | {"answer"}
FINAL_MAX = 60_000          # characters of a final message kept, from its end: the verdict block is last
REASON_MAX = 1_000          # and of the reason there is none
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


def _view(board: Optional[str], task_id: str) -> str:
    """``kanban_show`` for a helper, as JSON: the card, its own attachments, runs, send-backs, comments and newest events.
    Not what a worker reads besides: its parents' results, and its assignee's runs on other cards."""
    from tools import kanban_tools as kt
    from hermes_cli import kanban_archive_read as kar, kanban_db as kb, kanban_db_context as ctx
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing(board=board, readonly=True) as conn:
        task = kb.get_task(conn, task_id)
        if task is None:
            return json.dumps({"error": "the card is gone"})
        now, lines = int(time.time()), []
        ctx._ctx_header(lines, task)
        marks, current = {"head": (0, len(lines))}, kb._ctx_current_sendback(conn, task_id)
        ctx._ctx_attachments(lines, kb.list_attachments(conn, task_id))
        ctx._ctx_prior_attempts(lines, conn, task_id, now, current, marks)
        kb._ctx_sendbacks(lines, conn, task_id, now, current, marks)
        ctx._ctx_comments(lines, kar.comments_with_archive(conn, task_id), now)
        events = kb.list_events(conn, task_id)[-kt._SHOW_MAX_EVENTS:]
    spans = {name: (len("\n".join(lines[:a])), len("\n".join(lines[:b]))) for name, (a, b) in marks.items()}
    out = {"task": kt._fields(task, kt._TASK_FIELDS), "runs": [], "comments": [], "events": [
        {**kt._fields(e, kt._EVENT_FIELDS), "payload": kt._cap_jsonish(e.payload, kt._SHOW_EVENT_PAYLOAD_CHARS)} for e in events],
        "worker_context": "\n".join(lines).rstrip() + "\n"}
    kt._bounded_show(out, spans)
    del out["runs"], out["comments"]        # both are in the text
    return json.dumps(out, ensure_ascii=False, default=str)


def _digest(grant: Any) -> str:
    return hashlib.sha256(str(grant or "").encode()).hexdigest()


def home_op(op: str, board: Optional[str] = None, *, task_id: str, event_id: int = 0, record: Optional[dict] = None,
            grant: str = "", seconds: float = 0, command: str = "", card: str = "") -> Any:
    """``kanban_coordinator.READERS["helper"]``: one of the calls, on the computer that holds the board. ``task_id`` and
    ``event_id`` are the wake event's; ``card`` is the card a helper asks about. ``check`` answers why not, or None."""
    if op == "mint":
        from hermes_cli.kanban_wakes import mint_helper_grant
        token = secrets.token_urlsafe(32)
        mint_helper_grant(task_id, int(event_id), GRANT, KIND, _digest(token), seconds, board=board)
        return token
    if op == "check":
        from hermes_cli.kanban_wakes import helper_grant_refusal
        if command not in COMMANDS:
            return f"a card-event helper has no {command or 'such command'}"
        if card != task_id:
            return f"this helper's grant is for {task_id} only"
        return helper_grant_refusal(task_id, int(event_id), GRANT, KIND, _digest(grant), board=board)
    if op == "show":
        return _view(board, task_id)
    if op == "state":
        return _state(board, task_id)
    if op == "write":
        from hermes_cli.kanban_db import redact_review_value
        from hermes_cli.kanban_wakes import write_helper_answer
        value = {**redact_review_value(record or {}), "claim_event_id": int(event_id)}      # it stays on the card
        if isinstance(value.get("final"), str):
            value["final"] = value["final"][-FINAL_MAX:]
        if isinstance(value.get("why"), str):
            value["why"] = value["why"][:REASON_MAX]
        return write_helper_answer(task_id, int(event_id), GRANT, KIND, _digest(grant), value, board=board)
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
