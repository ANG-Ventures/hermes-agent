"""What a card-event helper on a pool host reads of the board and writes to it (``hermes_cli.kanban_helper_stub``).

One read (:func:`card`) and one write (:func:`write`), both on the board's home: every caller goes through :func:`ask`,
which follows the board-home pointer (``kanban_coordinator``), so nothing here assumes which computer that is.

The write is one ``task_events`` row of kind :data:`KIND` on the card, at most one per wake event. It holds the
helper's whole final message, or why there is none. It is a record, not an action: the gateway reads it and its own
executor decides (``gateway.kanban_wake_pool``), so a restarted gateway finds the answer of a helper that outlived it.

:data:`MATTERS` is the list of what moves a card for a helper's answer: a status change, a comment by a person or a
worker, a send-back. A new PR head is no board event; the executor compares the heads. Everything else, heartbeats and
placement lines above all, leaves the answer valid.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from hermes_cli.kanban_event_status import STATUS_CHANGING_KINDS

KIND = "boomerang_helper_answer"
FINAL_MAX = 60_000          # characters of a final message kept, from its end: the verdict block is last
#: Status-event kinds that say where or when a card runs, not what it is: the card stays in the status it had.
_PLACEMENT = frozenset({"placement_reroute", "door_held", "door_fault", "workspace_refused", "assigned"})
MATTERS = (STATUS_CHANGING_KINDS - _PLACEMENT) | {"commented"}


def _payload(raw: Any) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def matters(kind: str, payload: Any) -> bool:
    """Whether an event moves the card for a helper's answer. A comment whose author cannot be read counts."""
    if kind != "commented":
        return kind in MATTERS
    from hermes_cli.kanban_identity import MOVED_NOISE_CHILDREN, is_machine_author
    author = str(_payload(payload).get("author") or "").strip().lower()
    return not (author.startswith("unverified:") or is_machine_author(author, children=MOVED_NOISE_CHILDREN))


def newest(conn: Any, task_id: str, after: int = 0) -> int:
    """Id of the card's newest event that matters and is newer than ``after``; ``after`` itself when there is none."""
    from hermes_cli.kanban_identity import actor_evaluation
    marks = ",".join("?" * len(MATTERS))
    with actor_evaluation():
        for row in conn.execute(f"SELECT id, kind, payload FROM task_events WHERE task_id = ? AND id > ? "
                                f"AND kind IN ({marks}) ORDER BY id DESC", (task_id, after, *sorted(MATTERS))):
            if matters(row[1], row[2]):
                return int(row[0])
    return after


def _card(board: Optional[str], task_id: str) -> dict:
    """The card as its worker context shows it, and the state that text is of. The number is read first: what lands
    between the two reads is newer than it, so the answer is refused, never applied to a state nobody read."""
    from gateway.kanban_boomerang_wake import card_snapshot
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    with kbc.connect_closing(board=board, readonly=True) as conn:
        as_of = newest(conn, task_id)
        task = kb.get_task(conn, task_id)
        if task is None:
            return {"gone": True}
        text = kb.build_worker_context(conn, task_id)
    snap = card_snapshot(board, task_id)
    return {"text": text, "as_of": as_of, "status": snap["status"], "pr": snap["pr"], "head": snap["head"]}


def _read(conn: Any, task_id: str, event_id: int) -> Optional[dict]:
    for row in conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
                            (task_id, KIND)):
        payload = _payload(row[0])
        if payload.get("claim_event_id") == event_id:
            return payload
    return None


def _write(board: Optional[str], task_id: str, event_id: int, record: dict) -> bool:
    """False when the event has its record already: the first one stands."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    record = {**record, "claim_event_id": int(event_id)}
    if isinstance(record.get("final"), str):
        record["final"] = record["final"][-FINAL_MAX:]
    with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
        if _read(conn, task_id, int(event_id)) is not None:
            return False
        kb._append_event(conn, task_id, KIND, record)  # noqa: SLF001 -- the one event writer
    return True


def home_op(op: str, board: Optional[str] = None, **args: Any) -> Any:
    """``kanban_coordinator.READERS["helper"]``: one of the four calls, on the computer that holds the board."""
    if op == "card":
        return _card(board, args["task_id"])
    if op == "write":
        return _write(board, args["task_id"], int(args["event_id"]), args["record"])
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing(board=board, readonly=True) as conn:
        if op == "read":
            return _read(conn, args["task_id"], int(args["event_id"]))
        if op == "event":
            row = conn.execute("SELECT kind, payload FROM task_events WHERE id = ? AND task_id = ?",
                               (int(args["event_id"]), args["task_id"])).fetchone()
            return None if row is None else [row[0], _payload(row[1])]
    raise ValueError(f"no helper call {op!r}")


def ask(op: str, board: Optional[str] = None, **args: Any) -> Any:
    """:func:`home_op` here, or on the board's home when the board is on another computer."""
    from hermes_cli import kanban_coordinator as coordinator
    pointer = coordinator.away()
    if pointer is not None:
        return coordinator.at_home("helper", pointer, op=op, board=board, **args)
    return home_op(op, board, **args)
