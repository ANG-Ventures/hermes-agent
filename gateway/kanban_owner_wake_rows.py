"""Release-log rows for card events the owner-wake ends without a turn: held too long, or nobody is subscribed. The row
itself is ``gateway.kanban_wake_freshness``'s. Nothing here changes what is delivered or dropped."""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any, Optional

from gateway import kanban_wake_freshness as _fresh

logger = logging.getLogger("gateway.kanban_owner_wake")
_UNSUBSCRIBED_KEEP_S = 3600.0


def expire_held(state: Any, key: str, now: float) -> None:
    from gateway.kanban_owner_wake import PENDING_MAX_AGE_SECONDS, _Board

    card = state.pending[key]
    # Expire legacy items by their own age, never a fresh event with an old card.
    fresh = [i for i in card.get("items") or [] if _Board.keeps(i, now)]
    if len(fresh) != len(card.get("items") or []):
        logger.warning("kanban owner-wake: dropping %d event(s) of %s held > %ds",
                       len(card["items"]) - len(fresh), key, PENDING_MAX_AGE_SECONDS)
        _log(card, [i for i in card["items"] if i not in fresh], "dropped", _fresh.EXPIRED, now)
        card["items"] = fresh
    if not fresh:
        state.pending.pop(key, None)


def _log(card: dict, items: list, action: str, cls: str, now: float) -> None:
    for i in items:
        if i.get("event_id") is not None:
            _fresh.log_unsent(card.get("board"), card["task_id"], str(i.get("kind")), i["event_id"], action=action,
                              cls=cls, stage="owner-wake", now=now)


def note_unsubscribed(runner: Any, board: Optional[str], task_id: str) -> None:
    """The notifier removed a card's subscription, as it does behind the last delivery of a finished card: the card's
    events up to now had a subscriber, and the scan behind that delivery must not say they had none."""
    from gateway.kanban_owner_wake import runner_state

    state, now = runner_state(runner), time.time()
    state.unsubscribed = {**{k: at for k, at in state.unsubscribed.items() if now - at < _UNSUBSCRIBED_KEEP_S},
                          f"{board or 'default'}|{task_id}": now}


def _had_subscriber(state: Any, board: str, task_id: str, event_ts: Any) -> bool:
    return float(event_ts or 0) <= state.unsubscribed.get(f"{board}|{task_id}", -1.0)


def note_unheard(state: Any, slug: str, r: Any) -> None:
    """Scan: an event the owner is owed no turn for, of a kind the notifier wakes subscribers for."""
    from gateway.kanban_watchers_notifier import _WAKE_KINDS

    if r["kind"] in _WAKE_KINDS and not _had_subscriber(state, slug, r["task_id"], r["created_at"]):
        state.unheard.append((slug, r["task_id"], r["kind"], int(r["id"])))


def writes(runner: Any) -> bool:
    """Every gateway of this board scans it; the one with the dispatcher's lock writes the row, so there is one."""
    return getattr(runner, "_kanban_dispatcher_lock_handle", None) is not None


def log_unheard(runner: Any, state: Any) -> None:
    """Blocking, behind each scan: the rows of the noted events whose card nobody is subscribed to. A card that cannot be
    read counts as subscribed."""
    from gateway.kanban_owner_wake import read_card
    from hermes_cli import kanban_db as kb

    unheard, state.unheard = state.unheard, []
    if not writes(runner):
        return
    cards: dict = {}
    for board, task_id, kind, event in unheard:
        if (board, task_id) not in cards:
            try:
                cards[board, task_id] = read_card(kb, board, task_id)
            except (OSError, ValueError, sqlite3.Error) as exc:
                logger.debug("kanban owner-wake: subscriptions of %s unreadable (%s)", task_id, exc)
                cards[board, task_id] = None
        card = cards[board, task_id]
        if card is not None and not card.get("subs"):
            _fresh.log_unsent(board, task_id, kind, event, action="skipped", cls=_fresh.NOBODY, stage="owner-wake")


def log_homeless(runner: Any, state: Any, card: dict, current: dict, entry: Any, now: float) -> None:
    """Blocking: the held events of a card with no session to wake (*entry*: a session that is no operator's chat) and
    no subscription. A home that another gateway serves is that gateway's to answer for."""
    from gateway.kanban_owner_wake import _active_profile
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_notify import owner_profile

    if current.get("subs"):
        return
    if entry is None:
        home = str(card.get("home_sid") or "")
        owner = "" if not home or kb.is_operator_home(home) else owner_profile(home)
        served = {_active_profile(runner), *(str(p) for p in getattr(runner, "_profile_adapters", None) or {})}
        if owner not in served and (owner or not writes(runner)):
            return
    _log(card, [i for i in card["items"] if not _had_subscriber(state, card["board"], card["task_id"], i.get("event_ts"))],
         "skipped", _fresh.NOBODY, now)
