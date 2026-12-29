"""Events of a card homed to ``operator:<name>`` reach the chat subscribed to it (t_f4e8ecde).

Such a card has no home session, so the owner-wake had nobody to give a turn, and the notifier posts lines only for
its ``TERMINAL_KINDS``. A comment from another session or a changed home therefore reached nobody, and a handback
parked on ``kanban.review_hold_assignee`` had its wake withheld (2026-12-28: four handbacks on t_d22b7f04, t_9d1c4129,
t_6444442e and t_be90fbdb). Now, for such a card:

* a handback to review (``review_requested``) is a turn in the subscribed session, the hold lane included
  (``kanban_owner_wake.TRIGGER_HANDBACK``; the notifier's own wake when that one was delivered);
* every other owner-wake event the notifier has no line for is ONE line in the subscribed chat, never a turn.

Off switch, read per event (no restart): while :data:`OFF` exists under the fleet root, both are as before.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

OFF = ("state", "kanban-operator-home-events-off")
LINE_KEY = "|line"   # suffix of a WakeState.pending key: a held line never waits for, or delays, the card's turn
LINE_MAX = 600


def routes(home_sid: Any) -> bool:
    """Whether ``home_sid`` is an operator home and the off switch is absent."""
    from hermes_cli.kanban_db import is_operator_home
    from hermes_constants import get_default_hermes_root

    return is_operator_home(home_sid) and not get_default_hermes_root().joinpath(*OFF).exists()


def is_line(kind: Any) -> bool:
    from gateway.kanban_watchers_notifier import TERMINAL_KINDS

    return kind not in TERMINAL_KINDS


def is_handback(actor_profile: Any, home_sid: Any) -> bool:
    """Whether a ``review_requested`` of this card is a turn: any the operator did not write itself."""
    from gateway.kanban_notify_suppress import is_operator_own_echo

    return routes(home_sid) and not is_operator_own_echo(
        {"kind": "review_requested", "actor_profile": actor_profile}, home_sid, str(home_sid).partition(":")[2])


def newest_first(subs: Optional[Iterable[dict]]) -> list[dict]:
    """The card's subscriptions, those that ask to be woken before those that only take lines."""
    return sorted(subs or [], reverse=True, key=lambda s: (
        s.get("delivery_mode") in ("notify+wake", "wake"), int(s.get("created_at") or 0)))


def _target(runner: Any, subs: Optional[Iterable[dict]]) -> Optional[tuple[Any, dict]]:
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _adapter_for_subscription
    from gateway.wake import adapter_supports_push

    for sub in newest_first(subs):
        try:
            plat = Platform(str(sub.get("platform") or "").lower())
        except ValueError:
            continue
        adapter = _adapter_for_subscription(runner, plat, sub, sub.get("notifier_profile") or None)
        if adapter is not None and adapter_supports_push(adapter):
            return adapter, sub
    return None


def render(card: dict, item: dict) -> str:
    from gateway.kanban_owner_wake import describe

    text = " ".join(f"📌 Kanban {card['task_id']} — {card.get('title') or ''}: {describe(item)}".split())
    return text if len(text) <= LINE_MAX else text[:LINE_MAX - 1] + "…"


async def post_lines(runner: Any, card: dict, current: dict) -> list[dict]:
    """Send each held event of ``card`` as one line; the events still owed (their send failed) are returned. What the
    subscribed session did itself is no news to its chat."""
    from gateway import kanban_home_route as _hr
    from gateway.kanban_owner_wake import subscription_entry

    target = await asyncio.to_thread(_target, runner, current.get("subs"))
    if target is None:
        logger.info("kanban operator-home: no subscribed chat for %s; %d event(s) not posted",
                    card["task_id"], len(card["items"]))
        return []
    adapter, sub = target
    entry = await asyncio.to_thread(subscription_entry, runner, sub)
    own = str(getattr(entry, "session_id", "") or "")
    metadata = dict(sub.get("delivery_metadata") or {})
    if sub.get("thread_id"):
        metadata.setdefault("thread_id", sub["thread_id"])
    owed = []
    for item in card["items"]:
        if own and item.get("actor_sid") == own:
            continue
        try:
            res = await adapter.send(sub["chat_id"], _hr.format_for_platform(sub["platform"], render(card, item)),
                                     metadata=metadata)
            why = _hr.send_failed(res)
        except Exception as exc:  # health: allow BLE001 -- one chat's failed send costs this line's try only
            why = f"{type(exc).__name__}: {exc}"
        if why:
            logger.warning("kanban operator-home: line for %s (event %s) not sent (%s); held for retry",
                           card["task_id"], item.get("event_id"), why)
            owed.append(item)
        else:
            logger.info("kanban operator-home: posted %s line for %s to %s/%s", item.get("trigger"),
                        card["task_id"], sub["platform"], sub["chat_id"])
    return owed
