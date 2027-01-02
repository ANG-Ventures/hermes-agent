"""Board steps of the card-event helpers (``gateway.kanban_boomerang_wake``) that are whole functions of their own, so that
the board's home can run them for a gateway on another computer (``hermes_cli.kanban_board_home``)."""
from __future__ import annotations

import dataclasses
import logging
from typing import Any, Optional

from gateway.kanban_wake_freshness import on_board
from hermes_cli.kanban_board_home import on_board_home

logger = logging.getLogger("gateway.kanban_boomerang_wake")


@on_board_home()
def card_now(board: str, task_id: str) -> Optional[dict]:
    from gateway import kanban_owner_wake as _ow
    from hermes_cli import kanban_db as kb

    return _ow.read_card(kb, board, task_id)


@on_board_home()
def surfaced_comment(entry: dict, summary: str) -> Optional[int]:
    """Write the ``surfaced:`` comment; its id, or None when this delegation has one."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli import kanban_db as kb

    conn = on_board(entry, kb.connect, board=entry.get("board"))
    try:
        if ah._surfaced_summary(kb, conn, entry["task_id"], entry["delegation_id"]) is not None:
            return None
        with kb.mutation_actor(session_ids=[], profile="default", surface="gateway"):
            return kb.add_comment(conn, entry["task_id"], ah.AUTHOR,
                                  f"{ah.MARKER} surfaced: {summary or 'no summary'} (delegation {entry['delegation_id']})")
    finally:
        conn.close()


@on_board_home()
def verdict_at_home(entry: dict, child_final_message: Any, handback: bool, wake_home: bool, claims: str) -> dict:
    """:func:`execute_verdict` on the board's home, where the claim is a row beside the card: the same checks, the one
    write and its receipt. An answer that is lost may have been applied; its receipt says so to who asks again.
    ``claims``: whose claim it is. The gateway asks from the profile of the card's chat, which may be another one."""
    from gateway import kanban_boomerang_wake as ah
    state: Any = ah.BoomerangWakeState()
    state.profile = claims
    return ah.execute_verdict(entry, child_final_message, state=state, handback=handback, wake_home=wake_home)


def without_the_board(entry: dict, state: Any, action: str, summary: str, finding: dict, final: Any, handback: bool,
                      wake_home: bool) -> Optional[dict]:
    """The result of a verdict the executor here writes nothing for: a ``surface``, and with the board on another computer
    every other one, which its home applies. None: the board is here and the executor goes on."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_coordinator import away
    if action == "surface":
        return ah._surface_result(entry, summary, finding)
    pointer = away()
    if pointer is None:
        return None
    if action == "approve":     # an operator's stamp, by this computer's writer: no verb of a helper goes that far
        return ah._yes_surface(entry, action, f"{pointer.line()}; an approve is not sent there", summary, finding)
    return verdict_at_home(entry, final, handback, wake_home, state.profile)


def _candidates_to_wire(cands: dict) -> dict:
    task = cands.get("task")
    return {"task": dataclasses.asdict(task) if task else None, "auto": {k: v for k, v in cands.items() if k != "task"}}


def _candidates_from_wire(got: dict) -> dict:
    from gateway.kanban_wake_disposition import Disposition

    return {"task": got["task"], **{int(k): Disposition(*v) for k, v in got["auto"].items()}}


@on_board_home(encode=_candidates_to_wire, decode=_candidates_from_wire, lost=lambda _exc, *_args: {})
def _owner_candidates(board: str, task_id: str, items: list) -> dict:
    """Owner-wake side, worker thread: ``{event_id: Disposition}`` of the AUTO items."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_records_pr_state import card_held

    conn = ah._readonly(kb, board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not ah.opted_in(task):
            return {"task": task}
        retries = ah.BoomerangWakeState().retries(task_id)
        out: dict = {"task": task}
        memo: dict = {}
        for i in items:
            payload = dict(i.get("payload") or {})
            if i.get("kind") == "review_requested":
                # queued only when its fleet PR is red/dirty, or (no pr_state: surface) on an operator-homed card
                payload.update(own_repo=True, pr_state=ah._disposition_pr_state(i.get("pr_state")),
                               human_reviewer=ah.human_reviewer(i.get("payload"), task), operator_read=ah.operator_read(task),
                               merge_hold=ah.wake_queue.merge_hold(task_id, lambda: kb.list_comments(conn, task_id),
                                                                lambda: card_held(conn, task_id)))
                if ah.row_enabled(ah.ROW_REVIEW_ALL_ANSWERED):
                    payload["prism_all_answered"] = _owner_all_answered(kb, conn, task, i, memo)
            disp = ah.classify_event(str(i.get("kind") or ""), payload, task, retries)
            if disp.row == ah.ROW_REVIEW_DEADMAN and not ah.row_enabled(ah.ROW_REVIEW_DEADMAN):
                continue   # row off: the owner-wake delivers the deadman page as today's turn
            if disp.row == ah.ROW_MECHANICAL_WAKE and not ah.row_enabled(ah.ROW_MECHANICAL_WAKE):
                continue   # row off: the owner-wake delivers the mechanical wake as today's turn
            if disp.verdict == "auto":
                out[int(i["event_id"])] = disp
        return out
    finally:
        conn.close()


def _owner_all_answered(kb: Any, conn: Any, task: Any, item: dict, memo: dict) -> Optional[bool]:
    """Owner-wake twin of review_payload's ``prism_all_answered`` (same refs, health, texts)."""
    from gateway import kanban_boomerang_wake as ah
    fn = ah._health_fn()
    if fn is None:
        return None
    try:
        row = conn.execute("SELECT run_id FROM task_events WHERE id = ?", (int(item["event_id"]),)).fetchone()
        run_id = row[0] if row else None
        run = ah._handback_run(kb, conn, run_id)
        refs = ah._handback_refs(kb, conn, ah._field(task, "result"), item.get("payload"), run_id, run=run)
        if len(refs) != 1:
            return None
        key = (refs[0].repo.lower(), int(refs[0].number))
        if key not in memo:
            memo[key] = fn(refs[0].repo, int(refs[0].number))
    except Exception as exc:
        logger.debug("kanban boomerang-wake: owner-wake prism read for %s failed (%s)", ah._field(task, "id"), exc)
        return None
    return ah._all_keys_answered(ah._field(task, "id"), refs[0], ah._field(task, "result"), item.get("payload"), run, memo)
