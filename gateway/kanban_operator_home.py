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
from pathlib import Path
from typing import Any, Iterable, Optional

from gateway import kanban_wake_freshness as _fresh
from gateway.platforms.base import classify_send_error

logger = logging.getLogger(__name__)

OFF = ("state", "kanban-operator-home-events-off")
LINE_KEY = "|line"   # suffix of a WakeState.pending key: a held line never waits for, or delays, the card's turn
INBOX_KINDS = frozenset({"blocked", "review_requested", "changes_requested", "crashed", "gave_up", "timed_out", "stalled",
                         "block_loop_detected", "schedule_elapsed"})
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


def file_unread_event(kb: Any, slug: str, r: Any) -> None:
    """File a scanned event of an operator-homed card that no chat is subscribed to as one agent-inbox item. Blocking.

    One try, beside the owner-wake: nothing is held, nothing is raised, and an event the inbox did not take is lost
    with a warning. The item's key is the board and the event id, and all gateways share the inbox: an event that has
    an item, open or resolved, is not sent again by a later scan or by another gateway."""
    try:
        if r["kind"] in INBOX_KINDS and routes(r["home_sid"]):
            _file(kb, slug, r)
    except Exception as exc:  # health: allow BLE001 -- one event's item must not cost the scan its wakes
        logger.warning("kanban operator-home: %s of %s (board %s, event %s) reached nobody, inbox item not filed: %r",
                       r["kind"], r["task_id"], slug, r["id"], exc)


def _file(kb: Any, slug: str, r: Any) -> None:
    from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib
    from gateway.dead_home_wake import INBOX_PRODUCER
    from gateway.kanban_owner_wake import read_card, wake_off
    from hermes_constants import get_hermes_home

    card = read_card(kb, slug, r["task_id"])
    if (card is None or card["subs"] or card.get("home_conversation_id") or wake_off(card["body"])
            or card["status"] in ("done", "archived")):
        return
    root = _fleet_root(Path(get_hermes_home()))
    lib = _load_lib(root) if root is not None else None
    if lib is None:
        raise LookupError("no agent inbox library")
    inbox = lib.Inbox(lib.inbox_dir(root))
    fault = lib.stamp_key(f"card-event-{slug}-{int(r['id'])}")
    title = " ".join(str(card["title"]).split())[:160]
    text = (f"kanban: {r['task_id']} \"{title}\" (board {slug}): {r['kind']}, and no chat is subscribed to the card "
            f"(home {r['home_sid']})\n{_why(slug, r)}\n"
            f"-# fault={fault}\n-# family=gateway:card-event")
    if inbox.get(lib.item_id(INBOX_PRODUCER, lib.family_key(text))) is None:
        item = inbox.record(INBOX_PRODUCER, "warn", text)
        logger.info("kanban operator-home: %s of %s (event %s) has no subscribed chat; agent inbox item %s",
                    r["kind"], r["task_id"], r["id"], item["id"])


def _why(slug: str, r: Any) -> str:
    """What the event says of its cause, on one line: a quoted ``-# fault=`` line would be read as the item's own."""
    p = json.loads(r["payload"] or "{}")
    why = p.get("reason") or p.get("summary") or p.get("error")
    if r["kind"] == "schedule_elapsed":     # the event names no cause: a park ended, or a todo got its daily reminder
        why = "a todo with no date has been quiet for 24 hours" if p.get("idle_todo") else _parked_for(slug, r)
    if not why and p.get("exit_kind"):     # a crash the reaper found says it in these two only
        why = f"{p['exit_kind']} {p.get('exit_code')}"
    return " ".join(str(why or "(no reason given)").split())[:LINE_MAX]


def _parked_for(slug: str, r: Any) -> Any:
    """The reason of the park that the timer end ``r`` ended, as ``kanban_owner_wake.park_facts`` picks it."""
    from hermes_cli.kanban_db_notify import read_wake_card

    reason = None
    for e in read_wake_card(r["task_id"], r["id"], board=slug).events:
        said = (e.payload or {}).get("reason")
        if e.id < r["id"] and (e.kind == "scheduled" or (e.kind == "schedule_wake_set" and said)):
            reason = said
    return reason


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
            if item["kind"] == "schedule_elapsed":   # t_ab4a0ffa: no wake has a row for this timer
                raw = getattr(res, "raw_response", None)
                fell_back = isinstance(raw, dict) and raw.get("thread_fallback")   # a deleted topic: sent to the chat
                await _log_line(card, item, sub, None if fell_back else metadata.get("thread_id"))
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


async def _log_line(card: dict, item: dict, sub: dict, thread_id: Any) -> None:
    """The line's row, in this gateway's own log: entering the sender's profile scope can raise a config outage, a
    ``SystemExit``. The line is out: no fault here may send it again."""
    try:
        await asyncio.to_thread(_fresh.log_line, card, item, sub, thread_id)
    except Exception as exc:  # health: allow BLE001 -- see above
        logger.warning("kanban operator-home: no release-log row for the line of %s (event %s): %r",
                       card["task_id"], item.get("event_id"), exc)


def _failure(res: Any) -> tuple[Optional[str], Optional[str]]:
    """What a send result says went wrong, and its ``SEND_ERROR_KINDS`` kind; ``(None, None)`` when it was sent."""
    from gateway import kanban_home_route as _hr

    failed = _hr.send_failed(res)
    if not failed:
        return None, None
    error = str(getattr(res, "error", None) or "")
    return error or failed, getattr(res, "error_kind", None) or classify_send_error(None, error)
