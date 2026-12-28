"""One wake per operator hold on a card's PR (t_9d1c4129).

hermes-home's derived-approve tick holds a PR whose text names a card that says ``operator-read: required``, also when
the PR's own card does not say it. It then writes one ``mechanical_wake`` event (source :data:`WAKE_SOURCE`, payload
``pr``) on the PR's own card, and the owner-wake makes that a turn in the card's home session.

When the worker later blocks the card because of that same hold, the ask is the one the operator already has: the
block posts its line, and its wake is withheld with a ``notify_suppressed`` receipt. That holds only for a hold wake
this gateway DELIVERED to the same session in the last :data:`WOKEN_SECONDS`, for a block whose ``Need:`` line is only that PR's
approval or lift, and while the operator has written nothing on the card since. In every other case the block wakes.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Optional

from gateway.kanban_wake_defer import owner_acted

WAKE_SOURCE = "operator-read-hold"
WOKEN_SECONDS = 86400
REASON = "operator-hold-already-woken"
# One ask: the line and its wrapped lines, up to a blank line or the next "Label:" line.
_NEED_RE = re.compile(r"^[^\w\n]*need\s*:(.*(?:\n(?!\s*$|[^\w\n]*\w[\w ]*:).*)*)", re.I | re.M)
_HOLD_RE = re.compile(r"\bhold\b", re.I)


def pr_of(item: dict) -> str:
    """The PR (``owner/repo#n``) a hold's ``mechanical_wake`` names, else ""."""
    p = item.get("payload") or {}
    if item.get("kind") != "mechanical_wake" or p.get("source") != WAKE_SOURCE:
        return ""
    return str(p.get("pr") or "").strip()


def note_delivered(woken: dict, key: str, items: list[dict], session_key: str, now: float) -> None:
    """Remember the hold wake among ``items`` as delivered to ``session_key``. ``key``: ``board|task``."""
    for i in items:
        if pr := pr_of(i):
            woken[key] = {"pr": pr, "event_id": int(i["event_id"]), "session_key": session_key, "at": now}


def fresh(woken: dict, now: float) -> dict:
    return {k: v for k, v in woken.items() if now - float(v.get("at") or 0) < WOKEN_SECONDS}


def asks_for(reason: Any, pr: str) -> bool:
    """The block names a hold, and its one ``Need:`` is only the approval of ``pr`` or the lift of its hold. A second
    ``Need:``, one that asks for anything else, or one that names the PR only as context, is another ask."""
    text = str(reason or "")
    needs = _NEED_RE.findall(text)
    repo, _, number = pr.rpartition("#")
    owner, _, name = repo.rpartition("/")
    if len(needs) != 1 or not owner or not _HOLD_RE.search(text):
        return False
    o, n, num = re.escape(owner), re.escape(name), re.escape(number)
    ref = rf"(?:(?:the )?pr )?(?:(?:{o}/)?{n}#{num}|(?:https://github\.com/)?{o}/{n}/pull/{num})"
    at = r"(?: at (?:its |the )?(?:(?:live |exact )?head ?)?(?:[0-9a-f]{7,40})?)?"
    hold = r"(?:lift|release) (?:the )?(?:operator )?hold(?: [0-9a-f]{8})?"
    approve = rf"(?:read and )?(?:approve|stamp) {ref}{at}"
    lift = rf"{hold} (?:on|of|for) {ref}{at}"
    ask = rf"(?:{approve}(?:,? or {hold}(?: on (?:it|{ref}))?)?|{lift}(?:,? or approve (?:it|{ref}){at})?)"
    return bool(re.fullmatch(ask, " ".join(needs[0].split()).rstrip(" ."), re.I))


def answered_by_hold_wake(conn: sqlite3.Connection, task_id: str, home_sid: Any, woken: Optional[dict],
                          kind: Any, payload: Optional[dict], now: float) -> bool:
    """True when this block only repeats the ask of the delivered hold wake ``woken``. Blocking; worker thread."""
    p = payload or {}
    if not woken or kind != "blocked" or p.get("kind") != "needs_input":
        return False
    if now - float(woken.get("at") or 0) >= WOKEN_SECONDS or not asks_for(p.get("reason"), str(woken.get("pr") or "")):
        return False
    sid = str(home_sid or "")
    owner = "human:" + sid.partition(":")[2] if sid.startswith("operator:") else "human"
    return owner_acted(conn, {"task_id": task_id, "cursor": woken["event_id"], "owner": owner,
                              "home_sid": sid}) is None
