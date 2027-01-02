"""Release-log rows for card events the owner-wake drops: out of date, held too long, or never a wake for the card's
chat (:func:`note_declined`, :func:`drop_card`); and for those the notifier dropped, once the owner-wake had its pass.
The row itself is ``gateway.kanban_wake_freshness``'s. Nothing here changes what is delivered or dropped."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from gateway import kanban_operator_home as _oph
from gateway import kanban_wake_freshness as _fresh
from hermes_cli import kanban_wakes

logger = logging.getLogger("gateway.kanban_owner_wake")

#: Kind -> why the owner-wake sends nothing for an event it did not queue; a ``review_requested`` says it itself.
#: These, and the stuck kinds of a ``wake: off`` card, are the kinds the notifier wakes a chat for. The other kinds
#: are left out: the event itself shows that it owes no wake (22,000 comments a day on cards that are not parked).
_WHY = {"blocked": "asks-nobody", "completed": "frees-no-card", "changes_requested": "sent-back",
        "block_loop_detected": "human-owned"}


def note_declined(state: Any, slug: str, r: Any, item: Optional[dict]) -> int:
    """Blocking. Keep the scanned event *r*, which wakes nobody, for :func:`log_declined`. Returns 0, the events queued.
    Not one of a card with a subscription: the notifier reads that one and has its row, perhaps later than this scan.
    Nor one of an operator-homed card, which goes to the agent inbox (``kanban_operator_home.file_unread_event``)."""
    from gateway.kanban_owner_wake import CARRIED_KINDS, read_card, wake_off
    from hermes_cli import kanban_db as kb

    kind = r["kind"]
    if (kind not in CARRIED_KINDS and kind not in _WHY) or _oph.routes(r["home_sid"]):
        return 0
    try:
        card = read_card(kb, slug, r["task_id"])
    except Exception as exc:  # health: allow BLE001 -- a row that cannot be written must not hold up the board's wakes
        logger.warning("kanban owner-wake: no release-log row for event %s of %s: %s", r["id"], r["task_id"], exc)
        return 0
    if card and not card["subs"]:
        why = item["declined"] if item else "wake-off" if wake_off(r["body"]) else _WHY.get(kind, "not-news")
        state.declined.append([slug, r["task_id"], kind, int(r["id"]), r["created_at"], str(r["home_sid"] or ""), why])
    return 0


def log_declined(runner: Any, state: Any) -> None:
    """Blocking. The rows of what the scan declined, here or on the board's home. A finished card loses its subscription
    when the notifier has delivered the end, before this scan: those events were the notifier's too."""
    declined, state.declined = state.declined, []
    for board, task_id, kind, event, made_at, home_sid, why in declined:
        try:
            if not _fresh.notifier_read(board, task_id, made_at) and _serves(runner, home_sid):
                _fresh.log_unsent(board, task_id, kind, event, cls=why, stage="owner-wake")
        except Exception as exc:  # health: allow BLE001 -- a row that cannot be written must not cost the tick its wakes
            logger.warning("kanban owner-wake: no release-log row for event %s of %s (%s): %s", event, task_id, why, exc)


async def drop_card(runner: Any, state: Any, key: str, current: Optional[dict], why: str, now: float,
                    mode: str) -> None:
    """Drop a held card whose events wake nobody any more; each gets its row."""
    await asyncio.to_thread(_log_cut, runner, state.pending.pop(key), current or {}, why, now, mode)


def _log_cut(runner: Any, card: dict, current: dict, why: str, now: float, mode: str) -> None:
    home_sid = str(current.get("session_id") or "")
    if (_oph.routes(home_sid) and not current.get("subs")) or not _serves(runner, home_sid):
        return
    for i in _undelivered(runner, card, card["items"], mode):
        if (card.get("board"), card["task_id"], i["event_id"]) not in _fresh.PARKED:    # the notifier's drop has the row
            _fresh.log_unsent(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"], cls=why,
                              stage="owner-wake", status=current.get("status"), now=now)


def _serves(runner: Any, home_sid: str) -> bool:
    """Every gateway of the board scans its events; the row is the one's that serves the card's home (the default
    one's, when no profile owns it), which also has the notifier's receipts for the card."""
    from gateway.kanban_owner_wake import _active_profile
    from hermes_cli.kanban_db_notify import owner_profile

    served = {_active_profile(runner), *(str(p) for p in getattr(runner, "_profile_adapters", None) or {})}
    return (owner_profile(home_sid) or "default") in served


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
    """Blocking."""
    if _serves(runner, str(current.get("session_id") or "")):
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
