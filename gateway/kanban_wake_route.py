"""The route of a card event: a helper first, or straight into the chat's combined message (t_bde160ae).

Owner's rulings (Discord 1588221909043118180, 1588263495189930107): ``kanban.wake_window.straight_to_chat`` lists the
event types that start no helper. It is read at every event; empty (the default) = every event goes the way it went
before. A type is the row of the disposition table (``blocked_assess``, ``changes_requested``, ...). The one row
``mechanical_wake`` holds the reports of many producers, so there a type is the producer's name (:func:`event_type`).

``kanban_boomerang_wake.dispatch`` asks :func:`straight_event` before it starts a helper. An event on the list is
claimed like any other, and :func:`send` closes the claim with one line of facts as the turn it owes the chat. That turn
goes out as a helper's surfaced result does: kept in the wake state until the chat took it, through the window
(``kanban_wake_window``), and dropped at release when it was overtaken (``kanban_wake_freshness``). An event dropped here
or there has its reason in the claim's ledger row.

With ``kanban.wake_window.sendback_line_only`` on, the line of a send-back whose worker is on it again stays in the window
and starts no turn by itself (t_0671a813): :func:`worker_on_it` answers for the card, the window asks and keeps the line.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Callable, NamedTuple, Optional

from gateway.kanban_wake_freshness import FINAL_STATUSES, GONE, STRAIGHT, _refuse_the_copy_left_behind, is_stale

logger = logging.getLogger(__name__)

_SETTING = "kanban.wake_window.straight_to_chat"
LINE_MAX = 400
_MORE = " … more on the card"
_TITLE_MAX = 60
_PRS_MAX = 2
_TAG = re.compile(r"\A\[[a-z-]+\] ")
_RC = re.compile(r"\brc=(-?\d+)")
_LAST_LOG_LINE = re.compile(r"Last log line: (.*?)(?:\. Log: |\Z)", re.S)
#: The event types that tell the chat of a send-back, and the run outcomes that answer one.
SENDBACKS = frozenset({"changes_requested", "prism-sendback"})
_ANSWERED = frozenset({"review_requested", "completed"})


class Event(NamedTuple):
    type: str
    payload: dict


def read_list() -> frozenset:
    """The setting as the gateway's own config has it now (blocking). Unreadable: empty, so helpers start as before."""
    from gateway.kanban_watchers_common import _run_in_fresh_context
    from hermes_cli.config import load_config_readonly

    try:
        raw = ((_run_in_fresh_context(load_config_readonly) or {}).get("kanban") or {}).get("wake_window") or {}
        names = raw.get("straight_to_chat") or []
    except Exception as exc:  # health: allow BLE001 -- an unreadable config must not lose the event
        logger.warning("%s not read (%s); every event keeps its helper", _SETTING, exc)
        return frozenset()
    if isinstance(names, list) and all(isinstance(name, str) for name in names):
        return frozenset(names)
    logger.warning("%s=%r is not a list of names; every event keeps its helper", _SETTING, names)
    return frozenset()


def _exit_code(payload: dict) -> str:
    said = _RC.search(str(payload.get("text") or ""))
    return str(payload["rc"]) if payload.get("rc") is not None else said[1] if said else "unknown"


def event_type(row: str, payload: dict) -> str:
    """The name of an event in the setting: its row, and for a producer's report the producer."""
    if row != "mechanical_wake":
        return row
    source = str(payload.get("source") or row)
    if source == "review-hold":   # one producer, two events: ``review-hold-landed:<pr>`` and ``review-hold-held:<n>``
        return str(payload.get("episode") or source).partition(":")[0]
    if source == "detached-run":
        return "detached-run-ok" if _exit_code(payload) == "0" else "detached-run-failed"
    return source


def straight_event(board: Optional[str], task_id: str, event_id: int, row: str) -> Optional[Event]:
    """The event when its type is on the list, else None: a helper starts (blocking)."""
    from hermes_cli.kanban_db_notify import read_wake_card

    names = read_list()
    if not names:
        return None
    try:
        card = read_wake_card(task_id, int(event_id), board=board)
    except Exception as exc:  # health: allow BLE001 -- the helper reads the card itself: nothing is lost
        logger.warning("kanban wake route: event %s not read (%s); it keeps its helper", event_id, exc)
        return None
    payload = next((ev.payload for ev in card.events if ev.id == int(event_id)), None) or {}
    name = event_type(row, payload)
    return Event(name, payload) if name in names else None


def _said(payload: dict) -> str:
    return _TAG.sub("", str(payload.get("reason") or payload.get("text") or payload.get("summary") or ""))


def _items(payload: dict) -> str:
    """The list in a report whose first lines are the same instructions every time."""
    return " ".join(ln for ln in _said(payload).splitlines() if ln.startswith("- ")) or _said(payload)


def _job(payload: dict) -> str:
    last = _LAST_LOG_LINE.search(str(payload.get("text") or ""))
    return f"Exit {_exit_code(payload)}, job {payload.get('job') or '?'}. " + (
        f"Last log line: {last[1]}" if last else _said(payload))


#: The nine types the owner named: what the chat reads, and which part of the event is its detail.
TYPES: dict[str, tuple[str, Callable[[dict], str]]] = {
    "blocked_assess": ("worker blocked", _said),
    "review-hold-landed": ("PR merged, card still open", _said),
    "review-hold-held": ("handed back, in the review hold", _said),
    "detached-run-ok": ("background job ended", _job),
    "detached-run-failed": ("background job ended", _job),
    "changes_requested": ("reviewer sent the work back", _said),
    "prism-sendback": ("reviewer send-back notice", _said),
    "closer-follow-ups": ("follow-ups listed at close", _items),
    "obligation-reconciler": ("open obligation", _items),
}


def is_sendback_line(card: dict) -> bool:
    """Whether the card entry of a wake can be a send-back's line; :func:`worker_on_it` reads which event it is."""
    return (card.get("handback_action") == STRAIGHT and bool(card.get("claim_key"))
            and card.get("kinds") in (["changes_requested"], ["mechanical_wake"]))


def worker_on_it(card: dict) -> tuple[bool, str]:
    """Whether the worker took up the send-back of this line, and the facts for the ledger (blocking; raises when the
    board cannot be read). True while the card's newest worker run since the send-back is open, and after that run
    handed the work back. False for any other end of it (crash, timeout, block, reclaim), with no run yet, on a closed
    card, and for an event that is no send-back."""
    from hermes_cli.kanban_db_notify import read_sendback

    event_id = int(card["claim_key"].partition("#")[0].rpartition("|")[2])
    _refuse_the_copy_left_behind()
    now = read_sendback(card["task_id"], event_id, board=card.get("board") or None)
    if event_type(now.kind, now.payload) not in SENDBACKS:
        return False, "no send-back"
    if now.status is None or now.status in FINAL_STATUSES:
        return False, f"the card is {now.status or GONE}"
    if now.run_id is None:
        return False, "no worker run yet"
    if now.run_open:
        return True, f"worker run {now.run_id} is open"
    return now.run_outcome in _ANSWERED, f"worker run {now.run_id} ended ({now.run_outcome or 'no outcome'})"


def _pr_facts(entry: dict, payload: dict) -> str:
    """The PRs the event names, else the card's own, with state and head as GitHub has them now."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_open_pr import extract_pr_refs

    named = [f"{payload['repo']}#{payload['pr']}"] if payload.get("repo") and payload.get("pr") else []
    named += [pr for pr in payload.get("prs") or [] if isinstance(pr, str)]
    refs = extract_pr_refs(*named, str(payload.get("episode") or "").partition(":")[2]) or extract_pr_refs(entry.get("pr"))
    health, said = ah._health_fn(), []
    for ref in refs[:_PRS_MAX]:
        try:
            now = (health(ref.repo, int(ref.number)) if health else None) or {}
        except Exception as exc:  # health: allow BLE001 -- the line says that the state was not read
            logger.debug("kanban wake route: %s#%s not read: %s", ref.repo, ref.number, exc)
            now = {}
        head = f", head {now['head'][:8]}" if now.get("head") else ""
        said.append(f"; PR {ref.repo}#{ref.number} {now.get('state') or 'state not read'}{head}")
    return "".join(said) + (f"; {len(refs) - _PRS_MAX} more PRs" if len(refs) > _PRS_MAX else "")


def cut(text: str) -> str:
    return text if len(text) <= LINE_MAX else text[:LINE_MAX - len(_MORE)].rstrip() + _MORE


def line(entry: dict, event: Event) -> str:
    """The event as the chat reads it, facts first, so that a cut takes only the event's own words (blocking)."""
    label, detail = TYPES.get(event.type, (event.type, _said))
    title = str(entry.get("title") or "")
    title = title if len(title) <= _TITLE_MAX else title[:_TITLE_MAX - 1] + "…"
    facts = f"card {entry.get('status')}, {entry.get('assignee') or 'no assignee'}{_pr_facts(entry, event.payload)}"
    return cut(" ".join(f"[card event] {entry['task_id']} \"{title}\": {label}. At {time.strftime('%H:%M')}: {facts}. "
                        f"{detail(event.payload)}".split()))


async def send(runner: Any, entry: dict, state: Any, event: Event) -> None:
    """The claimed event to its card's chat, with no helper; or nothing, when its card is closed."""
    from gateway import kanban_boomerang_wake as ah

    status = entry.get("status") or GONE
    if is_stale(status, entry["kind"], event.payload):
        await asyncio.to_thread(state.update_claim, entry["key"], state=ah.STATE_TERMINAL, outcome="dropped",
                                reason=f"the card is {status}")
        logger.info("kanban wake route: %s %s dropped: the card is %s", entry["task_id"], event.type, status)
        return
    text = await asyncio.to_thread(line, entry, event)
    did, row = ah.handback_row(entry, {"summary": event.type, "action": STRAIGHT}, turn_text=text)
    # The turn is the message. Only one the chat refuses is also posted as a plain line, once; the turn is retried.
    row.update(parts=[ah.PART_TURN], warn_on_failure=True, line=text)
    await asyncio.to_thread(state.update_claim, entry["key"], state=ah.STATE_TERMINAL, outcome=STRAIGHT,
                            reason=f"{event.type} is on {_SETTING}", resurfaced=True, resurface_delivered=False,
                            handback=(did, row))
    await ah.deliver_handbacks(runner, state, delegation_id=did)
