"""The executor's last write (``gateway.kanban_boomerang_wake``): a helper's answer is applied when its receipt is on the
board, and the receipt is checked for and written under one write lock, so one answer never gets two."""
from __future__ import annotations

import logging
from typing import Any, Optional

from gateway import kanban_wake_wide as wide
from hermes_cli.kanban_actors import look_ahead

logger = logging.getLogger("gateway.kanban_boomerang_wake")


class Applied(Exception):
    """Another gateway's receipt for this answer was committed after the executor looked: nothing is written here."""


def commit(kb: Any, conn: Any, entry: dict, verdict: dict, payload: dict, summary: str) -> None:
    """:func:`_commit`, saying of a bookkeeping action what a failure here leaves. A note or a drop: nothing, so the same
    answer can be applied again. Any other is on the board already, and a second try finds a card that moved."""
    action = payload["action"]
    try:
        _commit(kb, conn, entry, verdict, payload, summary)
    except Applied:
        raise
    except Exception as exc:
        if action in wide.COMMENT_ONLY:
            raise wide.Refused(f"write refused: {exc}") from exc
        if action in wide.ACTIONS:
            raise RuntimeError(f"{action} is done on the board, but not all of its record is: {exc}") from exc
        raise


def _commit(kb: Any, conn: Any, entry: dict, verdict: dict, payload: dict, summary: str) -> None:
    """The receipt with the action's comment, in one transaction: who finds the receipt finds the comment. Raises
    :class:`Applied`, or what refused the comment of an action that is done by then; that receipt is kept."""
    from gateway import kanban_boomerang_wake as ah
    tid, alone = entry["task_id"], payload["action"] in wide.COMMENT_ONLY
    author, said = (wide.drop_comment(entry, verdict) if payload["action"] == wide.DROP
                    else (ah.AUTHOR, ah._action_comment(entry, verdict, summary)))
    # Who signs a drop's operator label is asked before the lock: it can open every board.
    proven = {"_proven": {"ahead": look_ahead(conn, tid, author)}} if alone else {}
    unsaid: Optional[Exception] = None
    with kb.write_txn(conn, journals=True):
        if ah._receipt_exists(conn, tid, entry["delegation_id"]):
            raise Applied
        if payload["action"] == "comment_why_waits":
            # Prism 19efbd980406: the comment IS this action, so it commits with its receipt (both or
            # neither). A refused comment rolls back its own savepoint; the receipt records why and the
            # three fields, and the deadman reads a receipt from this episode as the answer either way.
            text = ah.why_waits_text(entry, verdict)
            try:
                payload["comment_id"] = kb.add_comment(conn, tid, ah.AUTHOR, text)
            except Exception as exc:  # health: allow BLE001 -- the receipt records it
                payload["comment_failed"] = f"{type(exc).__name__}: {exc}"[:300]
                payload["why_waits"] = text.removeprefix(f"{ah.WHY_WAITS_TAG} ").removesuffix(
                    f" (delegation {entry['delegation_id']})")
                logger.warning("kanban boomerang-wake: %s why-waits comment refused: %s", tid, payload["comment_failed"])
        kb._append_event(conn, tid, ah.RECEIPT_KIND, payload)  # noqa: SLF001 -- the one event writer
        if payload["action"] != "comment_why_waits":
            try:
                kb.add_comment(conn, tid, author, said, **proven)
            except Exception as exc:  # health: allow BLE001 -- raised again below, once the receipt is committed
                if alone:   # Prism 295a5662f04b: the comment IS the action, so its receipt goes too
                    raise
                unsaid = exc
    if unsaid is not None:
        raise unsaid


def refused(events: Any, live: dict, action: str, exc: Exception, said: dict) -> dict:
    """The executor's result for a write that raised. ``committed`` (Prism 2dd72dddc381): the action and its receipt are
    on the board, only the comment is not. (A failed receipt read escapes to execute_verdict's executor_error.)"""
    from gateway import kanban_boomerang_wake as ah
    done = ah._receipt_in(events, live["delegation_id"])
    return {"ok": False, "action": action, "reason": f"write refused: {exc}", **said, **({"committed": True} if done else {})}
