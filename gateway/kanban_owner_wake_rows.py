"""Release-log rows for card events the owner-wake drops: out of date, or held too long. The row itself is
``gateway.kanban_wake_freshness``'s. Nothing here changes what is delivered or dropped."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from gateway import kanban_wake_freshness as _fresh

logger = logging.getLogger("gateway.kanban_owner_wake")


def _undelivered(runner: Any, card: dict, items: list) -> list:
    """Those of *items* that no delivered wake of the notifier carried, to any chat: that wake has the event's row."""
    carried = {k.rsplit("|", 3)[0] for k in getattr(runner, "_kanban_red_carried", None) or ()}
    return [i for i in items if i.get("event_id") is not None
            and f"{card.get('board')}|{card['task_id']}|{i['event_id']}" not in carried]


def expire_held(runner: Any, state: Any, key: str, now: float) -> None:
    from gateway.kanban_owner_wake import PENDING_MAX_AGE_SECONDS, _Board

    card = state.pending[key]
    # Expire legacy items by their own age, never a fresh event with an old card.
    fresh = [i for i in card.get("items") or [] if _Board.keeps(i, now)]
    if len(fresh) != len(card.get("items") or []):
        logger.warning("kanban owner-wake: dropping %d event(s) of %s held > %ds",
                       len(card["items"]) - len(fresh), key, PENDING_MAX_AGE_SECONDS)
        for i in _undelivered(runner, card, [i for i in card["items"] if i not in fresh]):
            _fresh.log_unsent(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"],
                              cls=_fresh.EXPIRED, stage="owner-wake", now=now)
        card["items"] = fresh
    if not fresh:
        state.pending.pop(key, None)


async def live_items(runner: Any, card: dict, current: dict, now: float) -> list:
    """The held events that are still news to the card's owner; the others are dropped, and get their rows."""
    from gateway.kanban_owner_wake import _live_items

    live = _live_items(card, current, now)
    if len(live) < len(card["items"]):
        await asyncio.to_thread(_log_stale, runner, card, [i for i in card["items"] if i not in live], current, now)
    return live


def _log_stale(runner: Any, card: dict, gone: list, current: dict, now: float) -> None:
    """Blocking. Every gateway of the board scans these events; the row is the one's that serves the card's home (the
    default one's, when no profile owns it), which also has the notifier's receipts for the card."""
    from gateway.kanban_owner_wake import _active_profile
    from hermes_cli.kanban_db_notify import owner_profile

    gone = _undelivered(runner, card, gone)
    served = {_active_profile(runner), *(str(p) for p in getattr(runner, "_profile_adapters", None) or {})}
    if gone and (owner_profile(str(current.get("session_id") or "")) or "default") in served:
        for i in gone:
            _fresh.log_stale(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"], "owner-wake",
                             current.get("status"), now)
