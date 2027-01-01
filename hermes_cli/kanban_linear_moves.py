"""A person's status move in Linear, applied as the same move on the dashboard or answered with a reason (t_4ddd96ba).

Only on a board whose owner lists people in ``kanban.linear.boards.<slug>.person_moves``. ``linear-sync`` calls
:func:`settle` between its poll and its flush, for the cards the poll (or an earlier run) holds as ``status_request``.

* **Applied**: the mover is listed and no integration, the card still has the status Linear was last sent, and
  ``kanban_workflow.DEFAULT_WORKFLOW`` allows the move. The dashboard's own verb runs (:mod:`kanban_status_move`) as
  ``linear:<user id>``. Starting work stays with the dispatcher: no move to or from ``running`` is applied.
* **Answered**: anything else. One transaction adds one comment (fixed sentences, status names and card ids: nothing a
  person or an exception wrote), records the history entry, drops the hold and marks the card to send with leave to
  write the local status over that state once (``kanban_linear_out.write_back``). ``Duplicate`` also carries a relation
  in Linear, so there the hold stays and nothing is written.
* **Not seen yet**: Linear may show the history entry late. The hold stays; after :data:`LOOKS` runs the move is answered.

A run killed after the verb finds both sides equal and only drops the hold; one killed after the answer finds no hold,
and the flush writes back, unless the issue was moved to the same state again since (:func:`_moved_again`).
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any, Iterable, NamedTuple, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_person as person
from hermes_cli import kanban_status_move as status_move
from hermes_cli.kanban_comment_archive import CommentsNotMoved
from hermes_cli.kanban_workflow import ARCHIVED, DEFAULT_STATUSES, DEFAULT_WORKFLOW

LOOKS = 5
AUTHOR = lo.COMMENT_WORKER
DUPLICATE = "Duplicate"
_NAMED = {s.capitalize() for s in DEFAULT_STATUSES} | {"Backlog", DUPLICATE}   # any other state's name is not repeated

UNSEEN = "Kanban could not see who moved it."
NOT_LISTED = "Only a listed person's own move counts on this board, not another person's or an automation's."
RUNNING = "Work is started and stopped by the dispatcher, not from Linear."
MOVED_MEANWHILE = "The card had changed its status on the board in the meantime."
NOT_A_MOVE = "The board has no such move."
RULES = "The board's rules refused the move."


def settle(conn: sqlite3.Connection, tr: Any, movers: Iterable[str], *, dry_run: bool = False) -> list[str]:
    """Decide every held status move once; the lines to print. ``dry_run``: say what would happen and do nothing (a verb
    on the scratch copy could still stop a real worker or remove a real workspace)."""
    from hermes_cli.kanban_linear_transport import linear_id
    with lo.board_sync_lock(conn):
        # ``comment_handle``: a Duplicate already answered; it is cleared when the person moves the issue again
        held = {card: (linear_id(rid), reason) for card, rid, reason in conn.execute(
            "SELECT c.key, s.remote_id, c.reason FROM kanban_linear_out_conflict c "
            "JOIN kanban_linear_out_sent s ON s.kind = c.kind AND s.key = c.key "
            "WHERE c.kind = 'card' AND instr(c.reason, 'status_request ') = 1 AND c.comment_handle IS NULL")
            if lo.included(conn, card)}
        # answered by an earlier run that did not get to send: the leave to write is for that one entry
        unsent = {card: linear_id(rid) for card, rid in conn.execute(
            "SELECT m.card, s.remote_id FROM kanban_linear_out_move m "
            "JOIN kanban_linear_out_sent s ON s.kind = 'card' AND s.key = m.card "
            "WHERE m.write_back IS NOT NULL AND m.entry IS NOT NULL") if card not in held and lo.included(conn, card)}
        asked = unsent | {card: iid for card, (iid, _) in held.items()}
        found = tr.status_moves(asked) if asked else {}
        for card, iid in unsent.items():
            hold = _moved_again(conn, card, found.get(card), dry_run)
            if hold:
                held[card] = (iid, hold)
            else:
                found.pop(card, None)
    lines = []
    for card, move in sorted(found.items()):   # not under the lock: a verb may take minutes, and a claim waits for it
        lines += _settle_card(conn, card, *held[card], move, frozenset(movers), dry_run)
    return lines


def reconcile_status_requests(conn: sqlite3.Connection, transport: Any) -> None:
    """The cursor cannot signal local convergence. Recheck just the held cards under the sync lock."""
    from hermes_cli.kanban_linear_transport import TransportRefused, linear_id
    with lo.board_sync_lock(conn):
        rows = conn.execute(
            "SELECT c.key, s.remote_id FROM kanban_linear_out_conflict c "
            "JOIN kanban_linear_out_sent s ON s.kind=c.kind AND s.key=c.key "
            "WHERE c.kind='card' AND instr(c.reason, 'status_request ') = 1"
        ).fetchall()
        for card, rid in rows:
            try:
                live = transport.workflow_state(card, linear_id(rid))
            except TransportRefused:   # in another team by now: its state there says nothing about this board
                if transport.drift is None:
                    raise
                continue
            if not live:
                continue
            with lo._txn(conn):
                state = cap._state(conn, "card", card)
                if state and state["status"].capitalize() == live:
                    if lo.status_hold(conn, card).endswith(lo.LOST):   # this one is said in Linear, so its end is too
                        person._end_hold(conn, card, "the status here in Linear and on the kanban board is the same now")
                    lo.drop_status_hold(conn, card)


def bare(card: dict) -> bool:
    """``card``, the entry of our record, names neither status nor priority: written after the record before it was lost."""
    return bool(card) and not {"status", "priority"} & card.keys()


def release(conn: sqlite3.Connection, card: str, reason: str, first: dict, stands: str) -> dict:
    """``linear-release`` on a status hold. Refused, but for ``agent`` beside a lost record (``lo.LOST``): nothing there says
    which side moved, so no sync ends the hold when only the board did. The next send may then write the board's status over
    the state the hold names, once, and its record is whole. A state seen only now is put in the hold and asked about, also
    in place of a hold for a field: the next flush judges the field again. Returns the status that was found."""
    from hermes_cli.kanban_linear_transport import linear_id
    live, task = str(first.get("status_request")), kb.get_task(conn, card)
    field = not reason.startswith("status_request ")
    if task is None or not first.get("record_lost") or stands != "agent" and not field:
        raise lo.LinearOutRefused("linear_status_request", "Resolve the workflow state, not the text")
    if live != lo.write_back(conn, card) and reason.partition(" linear=")[2] != f"{live}{lo.LOST}":
        with lo._txn(conn):
            if field:
                conn.execute("DELETE FROM kanban_linear_out_conflict WHERE kind = 'card' AND key = ?", (card,))
            now = lo.status_request(conn, card, task.status, live, True)
        raise lo.LinearOutRefused("linear_status_request", f"refused: {card} is held for something else by now ({now}). Look at "
                                  "it, then release again")
    (rid,) = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    with lo._txn(conn):
        _save(conn, card, linear_id(rid), None, live, write_back=live)   # no entry: an answer is not what lets it be written
        person._end_hold(conn, card, "it was released with `--stands agent`, which keeps the board's status")
        lo.mark_card(conn, card)
    return {"status": live}


def _moved_again(conn: sqlite3.Connection, card: str, move: Any, dry_run: bool) -> str:
    """The new hold of a card whose issue was moved again to the state the next send may write over; '' = it was not."""
    entry, state = _row(conn, card)[:2]
    task = kb.get_task(conn, card)
    if task is None or move is None or move.request != state or move.entry in (None, entry):
        return ""
    if dry_run:
        return f"status_request local={task.status} linear={state}"
    with kb.write_txn(conn):
        lo.spend_write_back(conn, card)
    return lo.status_request(conn, card, task.status, state)


def _settle_card(conn: sqlite3.Connection, card: str, iid: str, hold: str, move: Any, movers: frozenset,
                 dry_run: bool) -> list[str]:
    task = kb.get_task(conn, card)
    if task is None or move.request == "unknown":
        return []
    local, state, prior = task.status, move.state, _row(conn, card)
    if move.request is None:   # nothing asked any more: moved back, or a run died after its verb
        if not dry_run:
            with kb.write_txn(conn):
                lo.drop_status_hold(conn, card)
                if move.entry:
                    _save(conn, card, iid, move.entry, state)
        return []
    name = state if state in _NAMED else "another state"
    what = f"move: {card} {local.capitalize()} -> {name}"
    answered = move.entry is not None and (move.entry, state) == prior[:2]
    if answered and state == DUPLICATE:   # the local status changed under it; the comment is there already
        if not dry_run:
            with kb.write_txn(conn):
                _keep_answered(conn, card, hold)
        return []
    if move.entry is None or answered:   # an answered entry says nothing about a move made after it
        looks = prior.runs + 1 if prior.waiting == state else 1
        if looks < LOOKS:
            if not dry_run:
                with kb.write_txn(conn):
                    conn.execute(
                        "INSERT INTO kanban_linear_out_move (card, waiting, runs) VALUES (?, ?, ?) ON CONFLICT (card) "
                        "DO UPDATE SET waiting = excluded.waiting, runs = excluded.runs", (card, state, looks))
            return [f"{what}: who moved it is not visible yet (run {looks} of {LOOKS}); held"]
        why = UNSEEN
    else:
        why = _refusal(move, local, movers)
    if dry_run:
        return [f"{what}: would {'be refused: ' + why if why else f'be applied as linear:{move.actor}'}; not applied"]
    detail, went = "", False
    if not why:
        landed, went, why, detail = _apply(conn, card, state, move.actor)
        if landed == state.lower():
            with kb.write_txn(conn):
                _save(conn, card, iid, move.entry, state)   # reconcile_status_requests drops the hold
            return [f"{what}: applied as linear:{move.actor}"]
        local = landed
    if not _answer(conn, card, iid, hold, move.entry, state, local, name, why, went):
        return [f"{what}: the card changed while it was judged; held"]
    if went:
        return [f"{what}: applied as linear:{move.actor}; the board's rules put the card in {local.capitalize()}"]
    return [f"{what}: refused: {why}{detail}"]


def _refusal(move: Any, local: str, movers: frozenset) -> str:
    """Why the seen move is not applied; '' = it may be."""
    target = move.state.lower()
    if move.automated or move.actor not in movers:
        return NOT_LISTED
    if "running" in (local, target, move.sent, move.was):
        return RUNNING
    if local != move.sent:
        return MOVED_MEANWHILE
    if (move.state != target.capitalize() or target not in DEFAULT_STATUSES or local not in DEFAULT_STATUSES
            or not DEFAULT_WORKFLOW.can_move(local, target)):
        return NOT_A_MOVE
    return ""


def _apply(conn: sqlite3.Connection, card: str, state: str, actor: str) -> tuple[str, bool, str, str]:
    """The dashboard's verb for the move: ``(the status the card has now, the verb ran, why it is not ``state``, for the
    operator)``. An unblock may run and land elsewhere: back in review, or in todo behind an open parent."""
    target, detail, ran = state.lower(), "", False
    evidence = SimpleNamespace(result=None, summary=f"Moved to {state} in Linear by linear:{actor}", metadata=None,
                               assignee=None, block_reason=None, wake_at=None)
    with kb.event_actor(f"linear:{actor}"):
        try:
            if target == ARCHIVED:
                ran = kb.archive_task(conn, card)
            else:
                ran = status_move._apply_status(conn, card, target, evidence, NOT_A_MOVE)
        except (sqlite3.Error, CommentsNotMoved):
            raise   # the board itself failed, or the archive of its moved comments: the hold stays and the next run decides again
        except Exception as exc:  # health: allow BLE001 -- any refusal of a verb is an answer; the class is printed
            detail = f" ({type(exc).__name__})"
    task = kb.get_task(conn, card)
    parents = [pid for pid, _ in kb.unsatisfied_parents(conn, card)] if target in ("ready", "review", "done") else []
    why = f"It waits on {', '.join(parents)}." if parents else RULES
    return task.status if task else target, bool(ran), why, detail


def _answer(conn: sqlite3.Connection, card: str, iid: str, hold: str, entry: Optional[str], state: str, local: str,
            name: str, why: str, went: bool) -> bool:
    """The refusal (``went``: the move ran and the card landed in another status), in one transaction; False, nothing
    written, when the hold or the card changed since it was judged."""
    shown = local.capitalize()
    after = (f"The issue is left in {name}. Nothing more is sent for this card until the issue has another state."
             if state == DUPLICATE else f"Linear is set back to {shown}.")
    with kb.write_txn(conn):
        task = kb.get_task(conn, card)
        if task is None or task.status != local or lo.status_hold(conn, card) != hold:
            return False
        kb.add_comment(conn, card, AUTHOR, (
            f"The move to {name} in Linear was applied, and the board's rules put the card in {shown}. "
            f"Linear is set to {shown}." if went else
            f"The move to {name} in Linear was not applied. {why} The card is {shown} on the board. {after}"))
        if state == DUPLICATE:
            _save(conn, card, iid, entry, state)
            _keep_answered(conn, card, hold)
        else:
            _save(conn, card, iid, entry, state, write_back=state)
            lo.drop_status_hold(conn, card)
            lo.mark_card(conn, card)
    return True


def _keep_answered(conn: sqlite3.Connection, card: str, hold: str) -> None:
    conn.execute("UPDATE kanban_linear_out_conflict SET comment_handle = 'person_move' WHERE kind = 'card' AND key = ? "
                 "AND reason = ?", (card, hold))


class _Row(NamedTuple):
    entry: Optional[str]
    state: Optional[str]
    waiting: Optional[str]
    runs: int


def _row(conn: sqlite3.Connection, card: str) -> _Row:
    return _Row(*(conn.execute("SELECT entry, state, waiting, runs FROM kanban_linear_out_move WHERE card = ?",
                               (card,)).fetchone() or (None, None, None, 0)))


def _save(conn: sqlite3.Connection, card: str, iid: str, entry: Optional[str], state: str,
          write_back: Optional[str] = None) -> None:
    """The entry is settled. A split write's receipt takes the state as seen, or the next send refuses the issue as
    changed since (``acknowledged_issue_changed``); not for Duplicate, which would then read as our own write."""
    conn.execute("INSERT OR REPLACE INTO kanban_linear_out_move (card, entry, state, write_back) VALUES (?, ?, ?, ?)",
                 (card, entry, state, write_back))
    if state != DUPLICATE and lo.issue_ack(conn, iid) is not None:
        conn.execute("UPDATE kanban_linear_out_issue_ack SET status = ? WHERE linear_id = ?", (state, iid))
