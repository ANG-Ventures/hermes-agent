"""Events of a card homed to ``operator:<name>`` reach the chat subscribed to it (t_f4e8ecde).

Such a card has no home session, so the owner-wake had nobody to give a turn, and the notifier posts lines only for
its ``TERMINAL_KINDS``. A comment from another session or a changed home therefore reached nobody, and a handback
parked on ``kanban.review_hold_assignee`` had its wake withheld (2026-12-28: four handbacks on t_d22b7f04, t_9d1c4129,
t_6444442e and t_be90fbdb). Now, for such a card:

* a handback to review (``review_requested``) is a turn in the subscribed session, the hold lane included
  (``kanban_owner_wake.TRIGGER_HANDBACK``; the notifier's own wake when that one was delivered);
* every other owner-wake event the notifier has no line for is ONE line in the subscribed chat, never a turn;
* an event that needs a reader (:data:`INBOX_KINDS`) while NO chat is subscribed is one agent-inbox item (t_39664f57:
  the handback of t_f6417f62 reached nobody for 4 h, 2026-12-29).

Off switch, read per event (no restart): while :data:`OFF` exists under the fleet root, both are as before.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Iterable, Optional

from gateway.platforms.base import classify_send_error

logger = logging.getLogger(__name__)

OFF = ("state", "kanban-operator-home-events-off")
LINE_KEY = "|line"   # suffix of a WakeState.pending key: a held line never waits for, or delays, the card's turn
INBOX_KEY = "|inbox"   # the same, for the events that go to the agent inbox when no chat is subscribed
INBOX_KINDS = frozenset({"blocked", "review_requested", "changes_requested", "crashed"})
LINE_MAX = 600
RETRY_FIRST_S, RETRY_MAX_S = 30.0, 600.0   # the wait after a card's second failed try, doubled up to the max
_PERMANENT = frozenset({"forbidden", "not_found"})   # SEND_ERROR_KINDS no later try of the same bot and chat mends


def routes(home_sid: Any) -> bool:
    """Whether ``home_sid`` is an operator home and the off switch is absent."""
    from hermes_cli.kanban_db import is_operator_home
    from hermes_constants import get_default_hermes_root

    return is_operator_home(home_sid) and not get_default_hermes_root().joinpath(*OFF).exists()


def is_line(kind: Any) -> bool:
    from gateway.kanban_watchers_notifier import TERMINAL_KINDS

    return kind not in TERMINAL_KINDS


def hold_for_inbox(state: Any, slug: str, r: Any, now: float) -> None:
    """Hold a scanned event of an operator-homed card next to its wake: whether a chat is subscribed is read when the
    tick delivers (:func:`to_inbox`). A row scanned again while its event is held adds nothing. Raises, with nothing
    held, when the event cannot be written as JSON: one BLOB in there and no state is saved."""
    if r["kind"] not in INBOX_KINDS or not routes(r["home_sid"]):
        return
    item = {"event_id": int(r["id"]), "kind": r["kind"], "trigger": r["kind"], "queued_at": now,
            "event_ts": r["created_at"], "reason": _why(r["payload"])}
    json.dumps(item)
    card = state.pending.setdefault(f"{slug}|{r['task_id']}{INBOX_KEY}", {
        "board": slug, "task_id": str(r["task_id"]), "home_sid": "", "title": "", "items": []})
    if all(i["event_id"] != item["event_id"] for i in card["items"]):
        card["items"].append(item)


def _why(payload: Any) -> str:
    try:
        p = json.loads(payload or "{}")
    except ValueError:
        return ""
    if not isinstance(p, dict):
        return ""
    why = p.get("reason") or p.get("summary") or p.get("error")
    if not why and p.get("exit_kind"):     # a crash the reaper found says it in these two only
        why = f"{p['exit_kind']} {p.get('exit_code')}"
    return str(why or "").strip()[:LINE_MAX]


async def to_inbox(card: dict, current: dict, now: float) -> list[dict]:
    """File each held event of a card that still has an operator home and no subscription; the events the inbox did not
    take are returned, for the next tick, up to an hour after their first try (``held_away`` lifts the age limit)."""
    from gateway.dead_home_wake import file_card_event
    from gateway.kanban_owner_wake import PENDING_MAX_AGE_SECONDS

    if current.get("subs") or current.get("home_conversation_id") or not routes(card["home_sid"]):
        return []
    owed = []
    for item in card["items"]:
        title = " ".join(card["title"].split())[:160]
        try:
            iid = await asyncio.to_thread(
                file_card_event, card["board"], card["task_id"], card["home_sid"], item["event_id"],
                f"kanban: {card['task_id']} \"{title}\" (board {card['board']}): {item['kind']}, and no chat is "
                f"subscribed to the card (home {card['home_sid']})", item["reason"] or "(no reason given)")
        except Exception as exc:  # health: allow BLE001 -- an inbox that did not take one event is asked again
            again = now - item.setdefault("tried_at", now) <= PENDING_MAX_AGE_SECONDS
            logger.warning("kanban operator-home: %s of %s (event %s) not filed (%r); %s", item["kind"],
                           card["task_id"], item["event_id"], exc, "held for retry" if again else "dropped")
            if again:
                owed.append(item)
            continue
        logger.info("kanban operator-home: %s of %s (event %s) has no subscribed chat; agent inbox item %s",
                    item["kind"], card["task_id"], item["event_id"], iid)
    return owed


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


async def settled(runner: Any, state: Any, key: str, card: dict, current: dict, now: float) -> bool:
    """Whether these are the inbox events or the lines of an operator-homed card. Lines not any more, once the card has
    a session for its home or the switch is off: then they take the owner path. What was not sent stays in ``card``."""
    from gateway.kanban_owner_wake import TRIGGER_HOME_MOVED

    if key.endswith(INBOX_KEY):
        card["items"] = await to_inbox(card, current, now)
        return True
    if not key.endswith(LINE_KEY) or current.get("home_conversation_id") or not routes(card["home_sid"]):
        return False
    owed = await post_lines(runner, card, current, now)
    for i in card["items"]:
        if i["trigger"] == TRIGGER_HOME_MOVED and i not in owed:
            state.moves_woken[f"{card['board']}|{i['event_id']}"] = now
    card["items"] = owed
    return True


async def post_lines(runner: Any, card: dict, current: dict, now: float) -> list[dict]:
    """Send each held event of ``card`` as one line; the events still owed (their send failed) are returned. What the
    subscribed session did itself is no news to its chat. A chat that refuses the bot, or is gone, is owed nothing; any
    other failed send is tried again on the next tick, then after a growing wait (``card["line_retry"]``)."""
    from gateway import kanban_home_route as _hr
    from gateway.kanban_owner_wake import subscription_entry

    tries, not_before = card.get("line_retry") or (0, 0.0)
    if now < not_before:
        return card["items"]
    target = await asyncio.to_thread(_target, runner, current.get("subs"))
    if target is None:
        logger.info("kanban operator-home: no subscribed chat of %s is served here; %d event(s) not posted",
                    card["task_id"], len(card["items"]))
        return []
    adapter, sub = target
    entry = await asyncio.to_thread(subscription_entry, runner, sub)
    own = str(getattr(entry, "session_id", "") or "")
    metadata = dict(sub.get("delivery_metadata") or {})
    if sub.get("thread_id"):
        metadata.setdefault("thread_id", sub["thread_id"])
    news = [i for i in card["items"] if not (own and i.get("actor_sid") == own)]
    owed = []
    for n, item in enumerate(news):
        try:
            res = await adapter.send(sub["chat_id"], _hr.format_for_platform(sub["platform"], render(card, item)),
                                     metadata=metadata)
            why, kind = _failure(res)
        except Exception as exc:  # health: allow BLE001 -- one chat's failed send costs this line's try only
            why, kind = f"{type(exc).__name__}: {exc}", classify_send_error(exc)
        if not why:
            logger.info("kanban operator-home: posted %s line for %s to %s/%s", item.get("trigger"),
                        card["task_id"], sub["platform"], sub["chat_id"])
        elif kind in _PERMANENT:
            logger.warning("kanban operator-home: %s/%s refuses the lines of %s (%s); %d event(s) dropped",
                           sub["platform"], sub["chat_id"], card["task_id"], why, len(owed) + len(news) - n)
            owed = []
            break
        else:
            logger.warning("kanban operator-home: line for %s (event %s) not sent (%s); held for retry",
                           card["task_id"], item.get("event_id"), why)
            owed.append(item)
    if owed:
        wait = min(RETRY_FIRST_S * 2 ** (tries - 1), RETRY_MAX_S) if tries else 0.0
        card["line_retry"] = (tries + 1, now + wait)
    else:
        card.pop("line_retry", None)
    return owed


def _failure(res: Any) -> tuple[Optional[str], Optional[str]]:
    """What a send result says went wrong, and its ``SEND_ERROR_KINDS`` kind; ``(None, None)`` when it was sent."""
    from gateway import kanban_home_route as _hr

    failed = _hr.send_failed(res)
    if not failed:
        return None, None
    error = str(getattr(res, "error", None) or "")
    return error or failed, getattr(res, "error_kind", None) or classify_send_error(None, error)
