"""Release-log rows for card events the owner-wake drops: out of date, or held too long; and for those the notifier
dropped, once the owner-wake had its pass. The row itself is ``gateway.kanban_wake_freshness``'s. Nothing here changes
what is delivered or dropped."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from gateway import kanban_wake_freshness as _fresh
from hermes_cli import kanban_wakes

logger = logging.getLogger("gateway.kanban_owner_wake")


def _undelivered(runner: Any, card: dict, items: list, mode: str) -> list:
    """Blocking. Those of *items* that no delivered wake carried, to any chat: that wake has the event's row. With
    ``records.owed_wakes`` *on* (*mode*) the receipts are on the board, and the gateway's own set has only the wakes
    of subscriptions without a conversation. None of them when the board cannot be read: a missing row is the safe
    failure, a false drop is not."""
    carried = {k.rsplit("|", 3)[0] for k in getattr(runner, "_kanban_red_carried", None) or ()}
    left = [i for i in items if i.get("event_id") is not None
            and f"{card.get('board')}|{card['task_id']}|{i['event_id']}" not in carried]
    if not left or mode != "on":
        return left
    try:
        delivered = set(kanban_wakes.gateway_op("delivered", card.get("board"), task_id=card["task_id"]))
    except Exception as exc:
        logger.warning("kanban owner-wake: receipts of %s not read (%s); no release-log row for its dropped event(s) %s",
                       card["task_id"], exc, ",".join(str(i["event_id"]) for i in left), exc_info=True)
        return []
    return [i for i in left if i["event_id"] not in delivered]


async def expire_held(runner: Any, state: Any, key: str, now: float, mode: str) -> None:
    from gateway.kanban_owner_wake import PENDING_MAX_AGE_SECONDS, _Board

    card = state.pending[key]
    # Expire legacy items by their own age, never a fresh event with an old card.
    items = card.get("items") or []
    fresh = [i for i in items if _Board.keeps(i, now)]
    if not fresh:
        state.pending.pop(key, None)
    if len(fresh) != len(items):
        logger.warning("kanban owner-wake: dropping %d event(s) of %s held > %ds",
                       len(items) - len(fresh), key, PENDING_MAX_AGE_SECONDS)
        card["items"] = fresh
        await asyncio.to_thread(_log_expired, runner, card, [i for i in items if i not in fresh], now, mode)


def _log_expired(runner: Any, card: dict, gone: list, now: float, mode: str) -> None:
    for i in _undelivered(runner, card, gone, mode):
        _fresh.log_unsent(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"],
                          cls=_fresh.EXPIRED, stage="owner-wake", now=now)


async def live_items(runner: Any, card: dict, current: dict, now: float, mode: str) -> list:
    """The held events that are still news to the card's owner; the others are dropped, and get their rows."""
    from gateway.kanban_owner_wake import _live_items

    live = _live_items(card, current, now)
    if len(live) < len(card["items"]):
        await asyncio.to_thread(_log_stale, runner, card, [i for i in card["items"] if i not in live], current, now,
                                mode)
    return live


def _log_stale(runner: Any, card: dict, gone: list, current: dict, now: float, mode: str) -> None:
    """Blocking. Every gateway of the board scans these events; the row is the one's that serves the card's home (the
    default one's, when no profile owns it), which also has the notifier's receipts for the card."""
    from gateway.kanban_owner_wake import _active_profile
    from hermes_cli.kanban_db_notify import owner_profile

    served = {_active_profile(runner), *(str(p) for p in getattr(runner, "_profile_adapters", None) or {})}
    if (owner_profile(str(current.get("session_id") or "")) or "default") in served:
        for i in _undelivered(runner, card, gone, mode):
            _fresh.log_stale(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"], "owner-wake",
                             current.get("status"), now)


async def tick(runner: Any) -> None:
    """The owner-wake's pass, then the rows of what the notifier dropped before it."""
    from gateway import kanban_owner_wake as owner

    await asyncio.to_thread(_fresh.load_parked)
    try:
        await owner.tick(runner)
    finally:
        if _fresh.PARKED:
            await asyncio.to_thread(settle_parked, runner, time.time())


def settle_parked(runner: Any, now: float) -> None:
    """Blocking. Write the row of each event the notifier dropped, unless another wake of it was handed on. One that
    the owner side still holds, or has not read yet, waits for a later pass."""
    from gateway.kanban_owner_wake import PENDING_MAX_AGE_SECONDS, owed_ids, resolve_settings, runner_state

    state, enabled = runner_state(runner), resolve_settings()[0]
    held = {(c.get("board"), c.get("task_id"), i.get("event_id"))
            for c in list(state.pending.values()) for i in c.get("items") or ()}
    settled = False
    for key, (kind, status, at) in list(_fresh.PARKED.items()):
        board, task_id, event = key
        unread = (now - at <= PENDING_MAX_AGE_SECONDS
                  and (event > state.cursors.get(board, event) or event in owed_ids(state, board)))
        if enabled and (key in held or unread):
            continue
        if _fresh.PARKED.pop(key, None):   # not handed on since the list was made
            _fresh.log_stale(board, task_id, kind, event, "notifier", status, at)
            settled = True
    if settled:
        _fresh.save_parked()
