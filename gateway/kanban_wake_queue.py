"""How many board-wake children run at once in one gateway, and the queue behind them (t_af5e0309).

``delegation.boomerang.wake_child.max_concurrent`` (default 10, 0 = no cap) children of
``gateway/kanban_boomerang_wake.py`` run at once; the other claimed wakes wait here in arrival order. A
waiting wake is an open claim with ``queued_at`` and no ``slot_at``: a restart puts the same claim back in
its place and spends no retry, because no child ran. Its 45 min budget starts when its child does. Session
asks (``gateway/session_ask.py``) are not counted: a person's question is waiting on them.

A wake that waited acts on nothing decided before the wait: when its turn comes, :func:`start_check` reads the
emergency stop, the card and its home again. Every wake, waited or not, reads its card once more when its parent is
resolved (:func:`begin`), and its child asks the stop right before it starts (:func:`unless_stopped`). After a boot
no wake gets a slot until the waiting ones of the process before are back in line (:func:`reconcile_tick`).

Merge rule: a wake still waiting is merged into a newer wake that arrives for the same card (same board
and same resolved home session) when both have the same disposition row, or when the card has changed
status since the older one was claimed (its verdict would be refused as ``state moved``). The newer wake
takes the older one's place in line and carries its text; the older claim closes with outcome ``merged``
and ``merged_into``, in the same write. A ``mechanical_wake`` never merges either way: each one reports its
own job. A wake whose child has started is never merged. A wake that has its slot and is about to start its child is
merged by the same rule into a newer one whose child has not started either.
"""
from __future__ import annotations

import asyncio
import bisect
import contextvars
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Literal, Optional

from gateway.kanban_watchers_common import _run_in_fresh_context, _tick_step_failed
from hermes_cli.kanban_identity import actor_evaluation
from hermes_cli.sqlite_util import is_busy_error
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

# limit-reason: 48 h of 4,202 wakes, 4.2 live on average and 11 at p90: 10 adds a 0 s median and p90 wait at normal load
DEFAULT_MAX_CONCURRENT = 10
_NEVER_MERGED = "mechanical_wake"
_SETTING = "delegation.boomerang.wake_child.max_concurrent"
#: Events that change nothing the board acts on. Any other event since the claim (a run, a send-back, a new
#: handback) keeps the claim's cursor, so the executor refuses the older wake's write as ``state moved``.
_PASSABLE = frozenset({"commented", "edited", "attached", "mechanical_wake", "review_deadman",
                       "boomerang_wake_executed",   # another wake child's receipt, beside the event of its write
                       "session_restamped", "home_moved"})   # a new home: start_check reads it
_REHOMED = frozenset({"session_restamped", "home_moved"})   # not passable at the child: its parent is the old home's
#: Board events the moved check never counts, whichever session wrote them (t_18dd13a8): each says how the board or a
#: host runs the card, never what the card is, asks or got. A kind that could bear on a verdict stays out.
HOUSEKEEPING_KINDS = frozenset({
    "heartbeat", "claim_extended",                                  # the worker that held the card still lives
    "loop_host_ended", "orphans_reaped", "worker_leftovers_reaped",  # processes of a run that is over
    "continuation_observed", "placement_affinity_warn", "retention_shadow",   # a log of what a switched-off rule would do
    "allocation_wait",                                              # no host is free yet: the card stays ready
    "dispatch_scope_partial", "dispatch_scope_unknown", "dispatch_collision_warning",   # the file overlap check's notes
    "notify_suppressed"})                                           # a chat line was withheld
#: An unreadable board is tried this often before the wake goes to the home its claim names.
_CHECK_TRIES, _CHECK_RETRY_S = 3, 2.0
#: A chat that takes one send no faster than this has failed it: the send is retried and the slot is given up.
DELIVERY_WAIT_S = 300.0
#: The notifier's tick waits this long for the retries of owed deliveries; they go on beside it.
DRAIN_WAIT_S = 30.0
_PAGER = "boomerang-wake-state"
#: The queue key of the wake whose task this is.
_SLOT: contextvars.ContextVar = contextvars.ContextVar("wake_slot", default="")


class _Ticket:
    """One wake in the queue. ``turn`` resolves True when it may start, False when it was merged."""

    def __init__(self, entry: dict):
        self.entry = entry
        self.turn: asyncio.Future = asyncio.get_running_loop().create_future()
        self.absorbed: list[_Ticket] = []   # through every merge: one of them may not be on disk yet


def supersedes(new: dict, old: dict) -> bool:
    """The merge rule in the module docstring."""
    if any(new.get(k) != old.get(k) for k in ("board", "task_id", "home_sid", "home_key")) or not new.get("home_key"):
        return False   # ``home_sid`` alone is not enough: an ``operator:`` alias resolves through the route's chat
    if _NEVER_MERGED in (new.get("row"), old.get("row")) or int(new["event_id"]) <= int(old["event_id"]):
        return False
    moved = bool(new.get("status") and old.get("status") and new["status"] != old["status"])
    return moved or new.get("row") == old.get("row")


class WakeQueue:
    """FIFO slots. Every method runs on the gateway's event loop, so none of them needs a lock."""

    def __init__(self) -> None:
        self.cap = DEFAULT_MAX_CONCURRENT
        self.restored = False   # True once this process has put the waiting wakes of the one before in line
        self._running: dict[str, _Ticket] = {}
        self._waiting: list[_Ticket] = []
        self._last_stamp = 0.0
        self.drain: Optional[asyncio.Task] = None   # the retries of owed deliveries (:func:`drain`)

    def stamp(self) -> float:
        """A place in line: now, but always after the previous one (a clock step must not reorder wakes)."""
        self._last_stamp = max(time.time(), self._last_stamp + 1e-5)
        return self._last_stamp

    def _slot_free(self) -> bool:
        return self.cap <= 0 or (self.restored and len(self._running) < self.cap)

    def has_room(self) -> bool:
        return not self._waiting and self._slot_free()

    def open(self) -> None:
        self.restored = True
        self._start_next()

    def enter(self, entry: dict) -> tuple[_Ticket, list[_Ticket]]:
        """Queue ``entry`` by its ``queued_at`` and start whatever fits: its ticket, and the waiting ones it
        absorbed. The caller resolves those once the merge is on disk: until then their tasks stay alive, so
        ``reconcile`` cannot take one for a wake that lost its task."""
        ticket = _Ticket(entry)
        entry.setdefault("queued_at", self.stamp())
        merged = [t for t in self._waiting if t.entry["task_id"] == entry["task_id"] and supersedes(entry, t.entry)]
        for old in merged:
            ticket.absorbed += [old, *old.absorbed]
            self._waiting.remove(old)
            entry["queued_at"] = min(entry["queued_at"], old.entry["queued_at"])
            entry["wake_text"] = _merged_text(entry, old.entry)
        bisect.insort(self._waiting, ticket, key=lambda t: t.entry["queued_at"])
        self._start_next()
        return ticket, ticket.absorbed

    def leave(self, key: str) -> None:
        """Give up ``key``'s slot or place (no-op when it has neither) and start the next."""
        self._running.pop(key, None)
        self._waiting = [t for t in self._waiting if t.entry["key"] != key]
        self._start_next()

    def _start_next(self) -> None:
        while self._waiting and self._slot_free():
            ticket = self._waiting.pop(0)
            if not ticket.turn.done():   # done: its task was cancelled and is about to leave
                self._running[ticket.entry["key"]] = ticket
                ticket.turn.set_result(True)

    def tickets(self) -> list[_Ticket]:
        """Newest first."""
        return sorted((*self._running.values(), *self._waiting), key=lambda t: t.entry["event_id"], reverse=True)

    def snapshot(self) -> dict:
        return {"pid": os.getpid(), "cap": self.cap, "running": len(self._running), "queued": len(self._waiting),
                "oldest_queued_at": self._waiting[0].entry["queued_at"] if self._waiting else None}


QUEUE = WakeQueue()


def _merged_text(new: dict, old: dict) -> str:
    text, earlier = str(new.get("wake_text") or ""), str(old.get("wake_text") or "")
    head = f"[merged: an earlier wake on this card, row {old.get('row')}, event {old.get('event_id')}, waited behind this one]"
    # One notifier batch gives all its events the same text: name the event, do not repeat it.
    return f"{text}\n\n{head}" + (f"\n{earlier}" if earlier and earlier not in text else "")


def read_cap() -> int:
    """The setting, read from config (blocking). A value that is not a whole number >= 0 is the default."""
    from gateway.kanban_wake_child_route import Unusable, wake_child_cfg

    try:
        value = wake_child_cfg().get("max_concurrent", DEFAULT_MAX_CONCURRENT)
    except Unusable as exc:
        logger.warning("%s not read (%s); using %d", _SETTING, exc, DEFAULT_MAX_CONCURRENT)
        return DEFAULT_MAX_CONCURRENT
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    logger.warning("%s=%r is not a whole number >= 0; using %d", _SETTING, value, DEFAULT_MAX_CONCURRENT)
    return DEFAULT_MAX_CONCURRENT


async def refresh_cap() -> None:
    QUEUE.cap = await asyncio.to_thread(read_cap)


def _home_key(runner: Any, entry: dict) -> Optional[str]:
    """The session this wake acts for (blocking). None when it is not live or not readable: never merged."""
    from gateway import kanban_boomerang_wake as ah

    try:
        home = ah.resolve_home(getattr(runner, "session_store", None), entry["home_sid"], entry["route"])
    except Exception as exc:  # health: allow BLE001 -- only the merge needs it; the child resolves it again
        logger.debug("kanban boomerang-wake: home of %s not resolved: %s", entry["task_id"], exc)
        return None
    return f"{home.session_key}|{home.session_id}" if home is not None else None


async def claim_fields(runner: Any, entry: dict, redispatch: bool, queued_at: Optional[float]) -> dict:
    """What a new claim records about the queue, in the claim's own write: a kill at any later point finds
    a waiting wake marked as waiting. ``slot_at`` is set at once when a slot is free. ``redispatch``: a claim made
    from an older one, whose place it takes (``queued_at``); its facts are old, so it counts as one that waited.
    Cap 0: nothing."""
    await refresh_cap()
    if not QUEUE.cap:
        return {}
    home_key = await asyncio.to_thread(_home_key, runner, entry)
    now = QUEUE.stamp()
    return {"home_key": home_key, "queued_at": queued_at or now,
            "slot_at": now if QUEUE.has_room() and not redispatch else None}


def never_started(entry: dict) -> bool:
    """No child ran for this claim: it still waits, or its task had a slot and was resolving the parent (the
    claim turns ``running`` right before the child starts)."""
    return bool(entry.get("state") == "claimed" and entry.get("queued_at"))


def restart_successors(claims: dict) -> dict:
    """``key`` -> the ``<key>#restartN`` claim a restart redispatch created for it (newest N)."""
    found = sorted((int(n), k) for k in claims for n in [k.rpartition("#restart")[2]] if "#restart" in k and n.isdigit())
    return {k.rpartition("#restart")[0]: k for _n, k in found}


def claim_outcomes(board: Optional[str], task_id: str, event_ids: list) -> dict:
    """event id -> the outcome so far of the claim that owns the event's wake; no entry without a claim (blocking)."""
    from gateway import kanban_boomerang_wake as ah

    state = ah.BoomerangWakeState()
    if not event_ids or not state.path.exists():
        return {}
    if ah._row_mode(state):   # the closed ones are read by event
        claims = state.claims_of([ah.claim_key(board, task_id, i) for i in event_ids])
    else:
        with ah._LOCK:
            claims = state._claims_of(state._read(shared=True))
    owned = {i: claims.get(ah.claim_key(board, task_id, i)) for i in event_ids}
    return {i: claim.get("outcome") for i, claim in owned.items() if isinstance(claim, dict)}


def _free_slots(state: Any, keys: list) -> list[dict]:
    """The claims ``keys`` for which still no child ran, read again and without their old slot: one read and one write
    for all of them (blocking). A read and a write each made the first tick quadratic: 126 s with 2,000 waiting."""
    from gateway import kanban_boomerang_wake as ah

    with ah._LOCK:
        data = state._read()
        claims = state._claims_of(data)
        entries = [{**claims[k], "slot_at": None, "ending": False} for k in keys if never_started(claims.get(k) or {})]
        if any(claims[e["key"]].get("slot_at") or claims[e["key"]].get("ending") for e in entries):
            data["claims"] = {**claims, **{e["key"]: e for e in entries}}
            state._write(data)
    return [dict(e) for e in entries]


async def back_in_line(runner: Any, state: Any, claims: dict, run: Callable[[Any, dict, Any], Awaitable[None]]) -> set:
    """``reconcile``: every claim whose child never ran and whose task is gone (a restart) gets a task again, in its old
    place and with no retry spent. Returns their keys."""
    from gateway import kanban_boomerang_wake as ah

    keys = [k for k, e in claims.items() if never_started(e) and not e.get("resurfaced") and not ah._alive(k)]
    if not keys:
        return set()
    await refresh_cap()
    entries = [e for e in await asyncio.to_thread(_free_slots, state, keys) if not ah._alive(e["key"])]
    for entry in sorted(entries, key=lambda e: float(e["queued_at"])):
        ah._INFLIGHT[entry["key"]] = asyncio.ensure_future(run_queued(runner, entry, state, run))
    logger.info("kanban boomerang-wake: %d waiting wakes back in line", len(entries))
    return {e["key"] for e in entries}


def over_budget(entry: dict, now: float, default_minutes: float, *, unclaimed: float) -> bool:
    """True when the claim's child has had its minutes. Time in the queue does not count: a wake still
    waiting is never over budget. ``unclaimed``: the start time of a claim that recorded none."""
    if entry.get("queued_at") and not entry.get("slot_at"):
        return False
    started = float(entry.get("slot_at") or entry.get("claimed_at") or unclaimed)
    return now - started > float(entry.get("max_minutes") or default_minutes) * 60


async def run_queued(runner: Any, entry: dict, state: Any,
                     run: Callable[[Any, dict, Any], Awaitable[None]]) -> None:
    """``run(runner, entry, state)`` once a slot is free, or nothing when a newer wake absorbed this one.
    Also takes a waiting claim of the gateway process before this one (``reconcile``)."""
    from gateway import kanban_boomerang_wake as ah

    if entry.get("blocked_budget_exhausted"):   # goes straight to the owner: no child, so no slot
        await run(runner, entry, state)
        return
    key, was_waiting = entry["key"], never_started(entry) and not entry.get("slot_at")
    _SLOT.set(key)
    ticket, absorbed = QUEUE.enter(entry)
    waited = not ticket.turn.done()
    if QUEUE.restored:   # else the boot's reconcile_tick publishes once for all of them
        _publish(runner)
        if waited:
            snap = QUEUE.snapshot()
            logger.info("kanban boomerang-wake: %s queued (%d running, %d waiting, cap %d) delegation=%s",
                        entry["task_id"], snap["running"], snap["queued"], snap["cap"], entry.get("delegation_id"))
    try:
        if absorbed or (waited and entry.get("slot_at")):   # else the claim on disk says all of it already
            try:
                await _record_wait(entry, [t.entry for t in absorbed], state, waited)
            finally:
                for old in absorbed:
                    if not old.turn.done():
                        old.turn.set_result(False)
        if not await ticket.turn:
            return   # merged: the newer wake's task closes this claim
        if waited or was_waiting:
            if ah._gateway_stopping(runner):
                return   # the claim still says waiting: the next gateway process puts it back in line
            logger.info("kanban boomerang-wake: %s starts after %.0f s in the queue delegation=%s", entry["task_id"],
                        time.time() - entry["queued_at"], entry.get("delegation_id"))
            started = await _start(runner, entry, state)
            if started is None:
                return
            entry = started
        await run(runner, entry, state)
    finally:
        QUEUE.leave(key)
        _publish(runner)


def _write_wait(entry: dict, absorbed: list[dict], state: Any, waited: bool) -> list[dict]:
    """One state write: ``entry``'s place and text, and the end of the claims it absorbed. A kill leaves both
    or neither, so no wake is lost and none runs twice. Returns the entries closed. The text is built here, from the
    claims on disk, so two merges at the same time lose none of it. An ``entry`` that was itself merged meanwhile
    passes the text on to the wake that took it. One that will not read its text again (stopped, ending, or its child
    has started) closes nothing: the absorbed wakes run on their own, or ``reconcile`` puts them back in line."""
    from gateway import kanban_boomerang_wake as ah

    with ah._LOCK:
        data = state._read()
        claims = state._claims_of(data)
        key = entry["key"]
        while (claims.get(key) or {}).get("outcome") == "merged":
            key = claims[key]["merged_into"]
        live = claims.get(key) or {}
        if live.get("state") != ah.STATE_CLAIMED or live.get("ending"):
            return []
        done = [old for old in absorbed if (claims.get(old["key"]) or {}).get("state") in ah.OPEN_STATES - {ah.STATE_CANCELLED}]
        for old in done:
            live = {**live, "wake_text": _merged_text(live, claims[old["key"]])}
            claims[old["key"]] = {**claims[old["key"]], "state": ah.STATE_TERMINAL, "outcome": "merged",
                                  "merged_into": key, "finished_at": time.time()}
        if key == entry["key"]:
            live = {**live, "queued_at": entry["queued_at"], **({"slot_at": None} if waited else {})}
        claims[key] = live
        data["claims"] = claims
        state._write(data)
    return done


def ending(entry: dict, state: Any) -> dict:
    """The claim as it is now, for a wake that ends (blocking). When its child never started, no older wake is merged
    into it from here on: the text read here is the text its owner gets."""
    from gateway import kanban_boomerang_wake as ah

    live = state.get_claim(entry["key"]) or entry
    if live.get("state") == ah.STATE_CLAIMED:
        live = state.update_claim(entry["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL), ending=True) or live
    return live


async def _record_wait(entry: dict, absorbed: list[dict], state: Any, waited: bool) -> bool:
    done = await asyncio.to_thread(_write_wait, entry, absorbed, state, waited)
    for old in done:
        logger.info("kanban boomerang-wake: %s wake %s merged into %s delegation=%s", old["task_id"], old["key"],
                    entry["key"], old.get("delegation_id"))
        await _close_ledger(old, "merged")
    return bool(done)


async def _close_ledger(entry: dict, reason: str) -> None:
    from gateway import kanban_boomerang_wake as ah

    try:
        await asyncio.to_thread(ah.ledger_append, {"event": "close", "delegation_id": entry["delegation_id"],
                                                   "closed_at": ah._now_iso(), "reason": reason})
    except Exception as exc:  # health: allow BLE001 -- the ledger is a log; the claim holds the state
        logger.debug("kanban boomerang-wake: ledger close failed: %s", exc)


#: t_4759f1ab, read every tick: present = a card under an operator's ``merge-hold:`` comment gets the first-read child
#: again; absent = its hand-off to a human reviewer wakes the home session at once.
MERGE_HOLD_STOP_FILE = "boomerang-wake-merge-hold.disabled"
# hermes-home scripts/lib/land_on_approve.py MERGE_HOLD_RX, copied verbatim: both must read the same lines.
_MERGE_HOLD_RE = re.compile(r"^merge-hold:[ \t]*(\S[^\n]*?)[ \t]*$", re.M | re.I)


def merge_hold_stop_file_path() -> Path:
    return get_hermes_home() / "state" / MERGE_HOLD_STOP_FILE


def merge_hold(task_id: str, read_comments: Callable[[], list]) -> bool:
    """An operator's ``merge-hold: <reason>`` comment is active on the card, by the lander's own rule (hermes-home
    ``land_on_approve.merge_hold_reason``): the newest line of an operator writing outside a worker run wins, and
    ``merge-hold: release`` lifts it. Comments that cannot be read count as a hold. False while the row's stop file
    is present."""
    from hermes_cli.kanban_close_on_guard import comment_can_hold

    if merge_hold_stop_file_path().exists():
        return False
    held = False
    try:
        for c in sorted(read_comments(), key=lambda c: (c.created_at, c.id)):
            lines = _MERGE_HOLD_RE.findall(c.body or "")
            if lines and c.run_id is None and comment_can_hold(c.author, c.body):
                held = lines[-1].strip().lower() != "release"
    except Exception as exc:  # health: allow BLE001 -- unread comments may hold a hold: the owner reads the PR
        logger.warning("kanban boomerang-wake: comments of %s not read for a merge-hold (%s); surfacing", task_id, exc)
        return True
    return held


def classify_now(kb: Any, conn: Any, task: Any, ev: Any, retries: int, pr_health: Any, memo: dict) -> Any:
    """The disposition of one card event against ``task`` as given (blocking: PR health)."""
    from gateway import kanban_boomerang_wake as ah

    payload = ev.payload
    if ev.kind == "review_requested":
        tid = str(ah._field(task, "id"))
        payload = ah.review_payload(kb, conn, tid, ah._field(task, "result"), ev.payload, ev.run_id,
                                    pr_health, memo)
        payload["human_reviewer"] = ah.human_reviewer(ev.payload, task)
        payload["operator_read"] = ah.operator_read(task)
        payload["merge_hold"] = merge_hold(tid, lambda: kb.list_comments(conn, tid))
        payload["park_return"] = ah.park_return(ev.payload, task)
    return ah.classify_event(ev.kind, payload, task, retries)


def _chat(route: Any) -> tuple[str, str, str]:
    return (str(route.get("platform") or "").lower(), str(route.get("chat_id") or ""), str(route.get("thread_id") or ""))


def _claimed_event(card: Any, claim: dict) -> Any:
    return next((e for e in card.events if e.id == int(claim["event_id"])),
                SimpleNamespace(kind=claim["kind"], payload=None, run_id=None))


def _home_now(runner: Any, claim: dict, card: Any) -> dict:
    """The claim's ``home_sid`` and ``route`` as the board has them now (``card``). The home is the recipient the
    event names, else the card's. The claimed chat stays the route only while its subscription to the card wakes (a
    notify-only one is what a wake takeover leaves behind); then it is the home session's chat, or for a home with no
    live chat (``operator:``) the card's waking subscription. With none of them it stays: the wake is still owed."""
    from gateway import kanban_boomerang_wake as ah
    from gateway import kanban_owner_wake as ow
    from hermes_cli.kanban_db_notify import NOTIFY_WAKE_MODES

    ev = _claimed_event(card, claim)
    sid = ow.routed_recipient({"kind": ev.kind, "payload": ev.payload}) or str(card.task.session_id or "")
    route = dict(claim.get("route") or {})
    if _chat(route) not in {_chat(s) for s in card.subs if s.get("delivery_mode") in NOTIFY_WAKE_MODES}:
        store = getattr(runner, "session_store", None)
        home = None if ah._operator_home(sid) else ah.resolve_home(store, sid, None)
        if home is not None and ow.is_chat_origin(home):
            origin = home.origin
            route = {"platform": str(getattr(origin.platform, "value", origin.platform)).lower(), "chat_id": origin.chat_id,
                     "thread_id": origin.thread_id or "", "profile": origin.profile}
        elif card.waker:
            waker = card.waker
            route = {"platform": str(waker["platform"] or "").lower(), "chat_id": waker["chat_id"],
                     "thread_id": waker["thread_id"] or "", "profile": waker["notifier_profile"] or None}
    return {"home_sid": sid, "route": route}


def _owner_gate(runner: Any, claim: dict, home: dict) -> Optional[str]:
    """Why the owner-wake sends nothing to ``home``, or None (blocking). Its profile gate
    (``kanban.wake_owner_profiles``) passed the home the wake was claimed for; the card may have another one now."""
    from gateway import kanban_boomerang_wake as ah

    if not str(claim.get("path") or "").startswith("owner-wake"):
        return None
    live = ah.resolve_home(getattr(runner, "session_store", None), home["home_sid"], home["route"])
    return not_allowed(runner, [claim], live) if live is not None else None   # else the turn's delivery says so


def not_allowed(runner: Any, wakes: list, live: Any) -> Optional[str]:
    """Why ``wakes`` (claims or handbacks) must not wake the session ``live``, or None (blocking): one of them is an
    owner-wake and ``kanban.wake_owner_profiles`` does not name the session's profile."""
    from gateway import kanban_owner_wake as ow

    if not any(str(w.get("path") or "").startswith("owner-wake") for w in wakes):
        return None
    # The gateway's own policy, as the owner-wake scan reads it: a child asks from inside its home's profile scope.
    profile, allowed = _run_in_fresh_context(lambda: (ow.owner_profile_of(runner, live), ow.resolve_settings()[1]))
    return None if profile in allowed else f"its home's profile {profile!r} is not an operator profile"


@dataclass(frozen=True)
class StartCheck:
    """What a wake that waited does with its slot: ``start`` its child, ``surface`` the original wake to the
    card's home, or ``drop`` it. ``fields``: the claim's facts as read now."""

    verdict: Literal["start", "surface", "drop"]
    reason: str = ""
    fields: dict = field(default_factory=dict)


@actor_evaluation()
def start_check(runner: Any, claim: dict, state: Any, at_child: bool = False) -> StartCheck:
    """The one place that decides what a wake does with its slot, from what is true now (blocking): the emergency
    stop, the card's home, whether the wake still applies, and its class. The claim only says which wake it is,
    and what the card looked like then, to tell whether it moved. ``at_child``: the parent is resolved and the child is
    next, so a card that only changed cancels nothing; the child is told what changed (``card_now``)."""
    from gateway import kanban_boomerang_wake as ah
    from gateway import kanban_wake_freshness as fresh
    from gateway.kanban_wake_disposition import AUTO
    from hermes_cli.kanban_db_notify import read_wake_card

    board, tid, event_id = claim.get("board"), claim["task_id"], int(claim["event_id"])
    cursor = int(claim.get("cursor_event_id") or event_id)
    # A job's report is owed whatever became of its card: nobody else is told that the job failed.
    moot: Literal["surface", "drop"] = "surface" if claim.get("row") == ah.ROW_MECHANICAL_WAKE else "drop"
    card = read_wake_card(tid, event_id, board=board)
    if card.task is None:
        return StartCheck(moot, "the card is gone")
    ev, home = _claimed_event(card, claim), _home_now(runner, claim, card)
    refused = _owner_gate(runner, claim, home)
    if refused:
        return StartCheck("drop", refused, home)
    # Before the stop: a surfaced wake is never dropped later, so one a closed card made moot must not become one.
    status = fresh.read_status(board, tid)
    # At the child, a job's report on a closed card goes on: the helper reads it, and surfaces what is still owed.
    if status != claim.get("status") and fresh.is_stale(status, ev.kind, ev.payload) and not (
            at_child and moot == "surface"):
        return StartCheck(moot, f"the card is {status}", home)
    if is_stopped(state):
        return StartCheck("surface", _STOPPED, home)
    if not at_child and not ah.opted_in(card.task):
        return StartCheck("surface", "boomerang wake is off on the card", home)
    if claim.get("row") == ah.ROW_REVIEW_DEADMAN and (
            ah.review_episode_answered(state, board, tid, event_id) or ah.deadman_owner_acted({**claim, **home})):
        return StartCheck("drop", "the review was answered", home)
    # A crash wake already counted its own retry when it was claimed.
    retries = 0 if claim.get("row") == "crash_first_occurrence" else state.retries(tid)
    # The review's own run and the comments are all the classifier reads from the board: they are on ``card``.
    read = SimpleNamespace(get_run=lambda _conn, _run_id: card.run, list_comments=lambda _conn, _tid: card.comments)
    disp = classify_now(read, None, card.task, ev, retries, ah._health_fn(), {})
    switched = disp.row in (ah.ROW_REVIEW_DEADMAN, ah.ROW_MECHANICAL_WAKE) and not ah.row_enabled(disp.row)
    owners = disp.verdict != AUTO or switched
    if owners and not at_child:
        return StartCheck("surface", f"the card is now the owner's to read (row {disp.row}{', off' if switched else ''})", home)
    since = [e for e in card.events if e.id > cursor]
    snap = ah.card_snapshot(board, tid)
    passable = _PASSABLE - _REHOMED if at_child else _PASSABLE
    keep = owners or (snap["status"], snap["assignee"]) != (claim.get("status"), claim.get("assignee")) or any(
        e.kind not in passable and not _is_noise(e) for e in since)
    told, whole = _card_now(claim, card, ev, snap)
    keep = keep or not whole   # also for a wake that still resolves its parent: its child will not be shown all of it
    if at_child:
        # The child answers with what the claim allowed, for the revision it was made for, and only for what it reads.
        keep = keep or (disp.row, snap["pr"], snap["head"]) != tuple(claim.get(k) for k in ("row", "pr", "head"))
        home = {"card_now": told + (_REFUSED if keep and _refuses(claim, since, snap) else "")}   # the parent is the claimed home's
    if keep:
        return StartCheck("start", fields=home)   # the card moved: the old, stricter snapshot refuses a write on it
    # The digest moves only at the child: until then it is how an edit without a board event is found.
    return StartCheck("start", fields={
        **home, "row": disp.row, "mode": disp.mode, "pr": snap["pr"], "head": snap["head"],
        "cursor_event_id": max((e.id for e in since), default=cursor), "assessed_last_comment": snap["last_comment"],
        **({"assessed_card_digest": ah._card_digest(snap["card_text"])} if at_child else {})})


_BRIEF_TEXT_MAX, _BRIEF_COMMENTS = 4000, 5   # characters of one text (the card's body, a comment), comments in the brief
_REFUSED = "\nThe board refuses a write for this wake now. What the owner still needs goes in a `surface`."


def _is_noise(event: Any) -> bool:
    from gateway import kanban_boomerang_wake as ah

    return ah._moved_noise((event.actor_session_id, event.kind, json.dumps(event.payload), event.created_at), None)


def _refuses(claim: dict, since: list, snap: dict) -> bool:
    """The executor's rule (``_moved``) on the facts already read: it refuses a write for ``claim`` as it stands."""
    skipped = "commented" if claim.get("row") == "own_repo_review_all_keys_answered" else None
    pr = (claim.get("pr"), claim.get("head"))
    return (snap["status"] != claim.get("status") or (any(pr) and (snap["pr"], snap["head"]) != pr)
            or any(e.kind != skipped and not _is_noise(e) for e in since))


def _unshown(event: Any) -> bool:
    """A change the brief can only name: a new file, or an edit of more than the card's title and body."""
    fields = (event.payload or {}).get("fields") or ["?"]
    return event.kind == "attached" or (event.kind == "edited" and not {"title", "body"}.issuperset(fields))


def _card_now(claim: dict, card: Any, ev: Any, snap: dict) -> tuple[str, bool]:
    """What the child is told about the card when it changed after the wake's event ``ev``, else ""; and whether that
    is the whole of the new text."""
    from gateway import kanban_boomerang_wake as ah

    task, at = card.task, getattr(ev, "created_at", None) or claim.get("claimed_at") or 0
    news = [e for e in card.events if e.id > int(claim["event_id"]) and e.kind != ah.RECEIPT_KIND and not _is_noise(e)]
    kinds = [e.kind for e in news]
    edited = "edited" in kinds or ah._card_digest([task.title, task.body]) != claim.get("assessed_card_digest")
    pushed = (snap["pr"], snap["head"]) != (claim.get("pr"), claim.get("head"))
    if not (kinds or edited or pushed or task.status != claim.get("status")):
        return "", True
    said = [c for c in card.comments if c.created_at >= at and c.author != ah.AUTHOR]
    texts = [(f"comment by {c.author}: ", str(c.body or "")) for c in said[-_BRIEF_COMMENTS:]]
    if edited:
        texts.append((f"its text was edited: {task.title}\n", str(task.body or "")))
    whole = (len(said) <= _BRIEF_COMMENTS and all(len(text) <= _BRIEF_TEXT_MAX for _, text in texts)
             and not any(_unshown(e) for e in news if e.id > int(claim.get("cursor_event_id") or 0)))
    return "\n".join([
        "", "[the card has changed since; read again right before you started]",
        f"status {task.status} (at the claim: {claim.get('status')}), assignee {task.assignee}",
        *([f"PR {snap['pr']} at {snap['head']} (at the claim: {claim.get('pr')} at {claim.get('head')})"] if pushed else []),
        f"events since: {', '.join(kinds[-12:]) or 'none'}", *(label + text[:_BRIEF_TEXT_MAX] for label, text in texts),
        *([] if whole else ["Not all of the new text is shown here: read the card."])]), whole


async def _checked(runner: Any, entry: dict, state: Any, **at: bool) -> Optional[StartCheck]:
    """:func:`start_check`, tried again while the card cannot be read; None when it never could. It runs in the
    gateway's own context: a wake about to start its child is already in its home's profile."""
    for left in range(_CHECK_TRIES - 1, -1, -1):
        try:
            return await asyncio.to_thread(_run_in_fresh_context, lambda: start_check(runner, entry, state, **at))
        except Exception as exc:  # health: allow BLE001 -- the caller decides what a wake with unread facts does
            logger.warning("kanban boomerang-wake: %s not re-read before its child (%d tries left): %s", entry["task_id"],
                           left, exc)
            if left:
                await asyncio.sleep(_CHECK_RETRY_S)
    return None


async def _start(runner: Any, entry: dict, state: Any) -> Optional[dict]:
    """:func:`start_check` carried out: the claim, with its slot, when its child may start; else None."""
    from gateway import kanban_boomerang_wake as ah

    # Unread facts start no child; the wake still goes to a home.
    check = await _checked(runner, entry, state) or StartCheck("surface", "the card could not be read")
    if check.verdict == "start":
        return await asyncio.to_thread(state.update_claim, entry["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL),
                                       slot_at=time.time(), **check.fields) or entry
    await _end_unstarted(runner, entry, state, check)
    return None


async def _end_unstarted(runner: Any, entry: dict, state: Any, check: StartCheck) -> None:
    """The end of a wake whose child does not start: ``check`` says surface or drop."""
    from gateway import kanban_boomerang_wake as ah

    live = await asyncio.to_thread(ending, entry, state)
    if live.get("state") in (ah.STATE_CANCELLED, ah.STATE_TERMINAL):
        return
    logger.info("kanban boomerang-wake: %s starts no child after its wait: %s (%s) delegation=%s", entry["task_id"],
                check.reason, check.verdict, entry.get("delegation_id"))
    await _close_ledger(entry, "owner_review" if check.verdict == "surface" else "dropped")
    if check.verdict == "surface":
        await _surface(runner, {**live, **check.fields}, state, check.reason)
        return
    await _drop(live, state, check.reason, comment=bool(check.fields))   # a card that is gone has no thread


async def begin(runner: Any, entry: dict, state: Any, **running: Any) -> dict:
    """The claim as its child starts from it: ``running`` with the card as it is now. A wake that is moot by now is
    ended here, before any model call, and comes back closed. A card that cannot be read starts its child from the
    claim, as it would have without this read."""
    from gateway import kanban_boomerang_wake as ah

    ended = {**entry, "state": ah.STATE_TERMINAL}
    if await _merged_into_newer(entry, state):
        return ended
    check = await _checked(runner, entry, state, at_child=True) or StartCheck("start")
    if check.verdict != "start":
        await _end_unstarted(runner, entry, state, check)
        return ended
    return await asyncio.to_thread(state.update_claim, entry["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL),
                                   state=ah.STATE_RUNNING, **running, **check.fields) or entry


async def _merged_into_newer(entry: dict, state: Any) -> bool:
    """The merge rule for a wake that already has its slot: a newer wake whose child has not started takes its text."""
    for newer in [t.entry for t in QUEUE.tickets() if supersedes(t.entry, entry)]:
        if await _record_wait(newer, [entry], state, waited=False):
            return True
    return False


async def owner_acted(entry: dict) -> bool:
    """``deadman_owner_acted`` once the child has answered. A busy board is asked again; one that stays busy, or fails
    in any other way, reads False: the child's finding is delivered without this check. The executor still refuses a
    write on a card that moved since the claim."""
    from gateway import kanban_boomerang_wake as ah

    for left in range(_CHECK_TRIES - 1, -1, -1):
        try:
            return await asyncio.to_thread(ah.deadman_owner_acted, entry)
        except Exception as exc:  # health: allow BLE001 -- an unread board must not cost the owner the finding
            again = left > 0 and is_busy_error(exc)
            logger.warning("kanban boomerang-wake: %s owner check unread (%s); %s", entry["task_id"], exc,
                           "asked again" if again else "the finding goes out without it")
            if not again:
                break
            await asyncio.sleep(_CHECK_RETRY_S)
    return False


async def _drop(entry: dict, state: Any, reason: str, *, comment: bool = True) -> None:
    from gateway import kanban_boomerang_wake as ah

    if comment:
        await asyncio.to_thread(_drop_comment, entry, reason)
    await asyncio.to_thread(state.update_claim, entry["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL),
                            state=ah.STATE_TERMINAL, outcome="dropped", reason=reason, finished_at=time.time())


def done_parts(row: dict, delegation_id: str) -> Optional[set]:
    """The parts of a pending handback the board has a receipt for (blocking). None: the board is busy, and they may
    have been sent already, so the next drain asks again."""
    from gateway import kanban_boomerang_wake as ah

    try:
        return ah._board_delivered(row.get("board"), row["task_id"], delegation_id)
    except Exception as exc:  # health: allow BLE001 -- unreadable board: send; the state row still dedupes
        if is_busy_error(exc):
            return None
        logger.debug("kanban boomerang-wake: delivered read for %s failed (%s)", row.get("task_id"), exc)
        return set()


LOST_PREFIX = "⚠️ boomerang-wake lost "


def lost_lines(task_id: str, reason: str) -> dict:
    """The chat line of a wake whose helper gave no result, for each end of its re-surface: ``send_part`` posts
    ``delivered_line`` once the owner session has the wake (nothing is lost then), else ``line``. The line goes to the
    claim's ``route``; ``delivered_away_line`` is for a route that is not the owner session's chat."""
    why = reason.removeprefix("gateway restart, ")
    cut = why != reason
    delivered = (f"boomerang-wake {task_id}: {'helper cut by a gateway restart' if cut else 'no helper result'} "
                 f"({why}); the wake was delivered to ")
    return {
        "line": f"{LOST_PREFIX}{task_id} (reason: {reason})" + ("; the wake was NOT delivered" if cut else ""),
        "delivered_line": delivered + "this session",
        "delivered_away_line": delivered + "the card's owner session, not to this chat"}


def _route_is_home(runner: Any, handback: dict) -> bool:
    """The chat of ``handback``'s line is the chat of the session that got its turn (blocking). False when the home
    cannot be read: a line must not claim this chat then."""
    from gateway import kanban_boomerang_wake as ah
    from gateway import kanban_home_route as hr

    route = handback.get("route") or {}
    try:
        home = ah._entry_home(getattr(runner, "session_store", None), handback, handback.get("home_sid") or "")
    except Exception as exc:  # health: allow BLE001 -- the line is still owed; only its wording depends on this
        logger.warning("kanban boomerang-wake: home of %s not read for its line: %s", handback.get("task_id"), exc)
        return False
    origin = getattr(home, "origin", None)
    if origin is None:
        return False
    target = hr.HomeTarget(str(route.get("platform") or "").lower(), str(route.get("chat_id") or ""),
                           str(route.get("thread_id") or ""))
    return hr.same_chat(target, getattr(origin.platform, "value", origin.platform), origin.chat_id, origin.thread_id)


def _later_wake(state: Any, handback: dict) -> str:
    """What a lost line adds when a later wake of its card is open (blocking), else "". It never replaces the line: the
    later wake does not carry this one's text."""
    from gateway import kanban_boomerang_wake as ah

    key = handback.get("claim_key") or ""
    mine, card = state.get_claim(key), key.rpartition("|")[0] + "|"
    if not mine:
        return ""
    later = {c.get("state") for k, c in state.claims().items()
             if k.startswith(card) and ah._claimed_at(c) > ah._claimed_at(mine)}
    if later & {ah.STATE_RUNNING, ah.STATE_EXECUTING}:
        return "; a later wake for this card has started"
    return "; a later wake for this card is queued" if ah.STATE_CLAIMED in later else ""


async def send_part(runner: Any, state: Any, handback: dict, part: str, failure: dict, *, handled: bool,
                    arrived: bool, turn_failed: bool) -> bool:
    """One part of a pending handback; ``failure`` says why it was not taken."""
    from gateway import kanban_boomerang_wake as ah

    token = ah._SEND_FAILURE.set(failure)
    try:
        if part == ah.PART_TURN:
            return await ah.resurface(runner, handback, handback.get("turn"))
        if handled:
            return await ah._deliver_handled_line(runner, handback, handback, turn_failed=turn_failed)
        # ``delivered_line`` says the wake arrived: only on the turn part's receipt (``arrived``), never for a turn
        # that is still owed or was dead-lettered.
        line = (handback.get("delivered_line") if arrived else None) or handback.get("line")
        away = handback.get("delivered_away_line") if arrived else None
        if away and not await asyncio.to_thread(_route_is_home, runner, handback):
            line = away
        line = str(line or "")
        if str(handback.get("line") or "").startswith(LOST_PREFIX):
            try:
                line += await asyncio.to_thread(_later_wake, state, handback)
            except Exception as exc:  # health: allow BLE001 -- the line is owed whatever the other claims say
                logger.warning("kanban boomerang-wake: later wakes of %s not read: %s", handback.get("task_id"), exc)
        return await ah.post_line(runner, handback, line)
    finally:
        ah._SEND_FAILURE.reset(token)


async def drop_refused_handback(state: Any, handback: dict, reason: str) -> None:
    """A pending handback nobody may get any more: a comment on its card, then the row goes."""
    claim = await asyncio.to_thread(state.get_claim, handback.get("claim_key") or "") or {}
    await asyncio.to_thread(_drop_comment, {"row": handback.get("kind"), "wake_text": handback.get("turn"), **claim,
                                            **handback}, reason)
    await asyncio.to_thread(state.drop_handback, handback["delegation_id"])
    logger.info("kanban boomerang-wake: handback of %s dropped: %s delegation=%s", handback["task_id"], reason,
                handback["delegation_id"])


async def _surface(runner: Any, entry: dict, state: Any, reason: str) -> None:
    """The original wake to the home ``entry`` names, once, and no child: the claim ends ``owner_review``.
    ``resurface`` keeps every later stale rule off the turn: they judge what a child found, and no child ran."""
    from gateway import kanban_boomerang_wake as ah

    why, text = f"{reason}; the original wake went to the owner", str(entry.get("wake_text") or "")
    blocked = entry.get("row") == "blocked_assess"
    if blocked:
        text = ah.finding_text(entry, {"summary": why}, "owner assessment required")
    handback = ah.handback_row(entry, {"summary": why, "action": "resurface"}, turn_text=text)
    await asyncio.to_thread(state.update_claim, entry["key"], state=ah.STATE_TERMINAL, outcome="owner_review",
                            reason=why, resurfaced=True, resurface_delivered=False, handback=handback)
    if blocked:
        try:
            await asyncio.to_thread(ah.record_surface, entry, why)
        except Exception as exc:  # health: allow BLE001 -- the comment is a record; the turn is the delivery
            logger.warning("kanban boomerang-wake: blocked escalation comment failed: %s", exc)
    await ah.deliver_handbacks(runner, state, delegation_id=entry["delegation_id"])


def _drop_comment(entry: dict, reason: str) -> None:
    """The card's record of a wake nobody gets a turn for (blocking). Written before the claim ends; the same text
    is never written twice, so a kill in between repeats nothing."""
    from gateway import kanban_boomerang_wake as ah

    head = f"{ah.MARKER} dropped a {entry.get('row')} wake: {reason}."
    tail = f"(delegation {entry['delegation_id']})"
    said = f"It said: {ah._first_line(entry.get('wake_text'))}"
    if ah._dead_letter_comment(entry, entry["delegation_id"], f"{head} {said} {tail}"):
        ah._dead_letter_comment(entry, entry["delegation_id"], f"{head} {tail}")   # a comment lint may refuse the quote


# --- the emergency stop, asked by every child --------------------------------------------

_STOPPED = "boomerang wake is stopped"


class WakeStopped(RuntimeError):
    """The emergency stop is set: this child does not start."""


def is_stopped(state: Any) -> bool:
    """The emergency stop of the HERMES_HOME ``state`` lives in: a child's thread runs in its home session's
    profile, whose own HERMES_HOME can be another one."""
    from gateway import kanban_boomerang_wake as ah

    return (state.path.parent.parent / "state" / ah.STOP_FILE).exists()


def refuse_if_stopped(state: Any) -> None:
    if is_stopped(state):
        raise WakeStopped(_STOPPED)


def unless_stopped(entry: dict, state: Any, run: Callable[..., tuple], *args: Any) -> tuple:
    """``run(*args)``, the child itself, on its own thread. A session ask is no board wake (it claims no event)
    and has its own switch."""
    if entry.get("event_id") is not None:
        refuse_if_stopped(state)
    return run(*args)


async def stopped(runner: Any, entry: dict, state: Any, *, retry: bool) -> tuple:
    """A child met the stop: ``(status, final message)`` for its caller. The wake goes to the card's home as it is
    now, and the claim is closed. ``retry``: the citation retry's child; its caller hands the first child's read to
    the claim's home, which is brought up to date here."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_db_notify import read_wake_card

    home: dict = {}
    refused = None
    try:
        card = await asyncio.to_thread(read_wake_card, entry["task_id"], int(entry["event_id"]), board=entry.get("board"))
        if card.task is not None:
            home = await asyncio.to_thread(_home_now, runner, entry, card)
            refused = await asyncio.to_thread(_owner_gate, runner, entry, home)
    except Exception as exc:  # health: allow BLE001 -- an unread card starts no child; the wake goes to the claim's home
        logger.warning("kanban boomerang-wake: home of %s not re-read at the stop: %s", entry["task_id"], exc)
    closed = (ah.STATE_CANCELLED, ah.STATE_TERMINAL)
    live = await asyncio.to_thread(state.update_claim, entry["key"], unless_state=closed, **home) or {**entry, **home}
    if live.get("state") in closed:
        return "interrupted", "claim closed before the child started"
    if retry:
        return "failed", _STOPPED
    logger.info("kanban boomerang-wake: %s starts no child: %s delegation=%s", entry["task_id"], _STOPPED,
                entry.get("delegation_id"))
    await _close_ledger(live, "dropped" if refused else "owner_review")
    if refused:
        await _drop(live, state, refused)
    else:
        await _surface(runner, live, state, _STOPPED)
    return "interrupted", _STOPPED


# --- deliveries that hang ----------------------------------------------------------------

async def bounded(send: Awaitable[Any]) -> Any:
    """``send``'s result, or TimeoutError after ``DELIVERY_WAIT_S``: the delivery stays owed and is retried. The wake
    whose task this is gives up its slot then, whatever else it still has to send."""
    task = asyncio.ensure_future(send)
    try:
        if (await asyncio.wait({task}, timeout=DELIVERY_WAIT_S))[0]:
            return task.result()
        QUEUE.leave(_SLOT.get())
        raise TimeoutError(f"the chat did not take it in {DELIVERY_WAIT_S:.0f} s")
    finally:
        if not task.done():   # not awaited: a send that ignores its cancel must not hold the wake either
            task.cancel()
            task.add_done_callback(lambda t: t.cancelled() or t.exception())


async def drain(runner: Any, state: Any) -> None:
    """The tick's retries of owed deliveries, one pass at a time. A chat that hangs keeps its own pass busy, not the
    tick: every other wake of the gateway starts from there."""
    from gateway import kanban_boomerang_wake as ah

    if QUEUE.drain is None or QUEUE.drain.done():
        QUEUE.drain = asyncio.ensure_future(ah.deliver_handbacks(runner, state, paced=True))
    if (await asyncio.wait({QUEUE.drain}, timeout=DRAIN_WAIT_S))[0]:
        QUEUE.drain.result()


# --- a damaged state file ----------------------------------------------------------------

_UNREADABLE: set[Path] = set()   # paged, and not read since


def _page_unreadable(path: Path, exc: OSError) -> None:
    if path in _UNREADABLE:
        return
    _UNREADABLE.add(path)
    from gateway.shutdown_forensics import start_page

    try:
        version = path.stat().st_mtime_ns   # nobody writes it meanwhile: a restart pages under the same key
    except OSError:
        version = 0
    fault = (f"wake state file {path} cannot be read ({type(exc).__name__}, errno {exc.errno}). Until it can, no "
            "boomerang-wake child starts and every wake goes to its session; the file is left as it is")
    logger.error("kanban boomerang-wake: %s", fault)
    if not start_page(_PAGER, f"{path.stem}.unreadable-{version}{path.suffix}", f"⚠️ boomerang-wake: {fault}."):
        logger.error("kanban boomerang-wake: the unreadable state file %s was not paged", path)


def read_state(path: Path) -> tuple[dict, Optional[str]]:
    """``(wake state, sha256 of the bytes read)`` of the file ``path``; ``({}, None)`` when there is no such file. One
    that is there and cannot be read is paged once and raises: read as empty, the next write would erase the waiting
    wakes in it.
    A file that is no JSON object is moved aside, logged and paged once: the wakes that waited in it are not run, and
    the next write must not erase the only record of them. A failed move raises, for the same reason."""
    try:
        blob = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        _page_unreadable(path, exc)
        raise
    _UNREADABLE.discard(path)
    try:
        data = json.loads(blob.decode("utf-8-sig"))
        if isinstance(data, dict):
            return data, hashlib.sha256(blob).hexdigest()
        why = f"it holds a {type(data).__name__}, not an object"
    except ValueError as exc:
        why = str(exc)
    kept = path.with_name(f"{path.stem}.damaged-{datetime.now():%Y%m%d-%H%M%S-%f}{path.suffix}")
    damage = (f"wake state file {path} is damaged ({len(blob)} bytes; {why}). Kept as {kept}. The gateway goes on with an "
              f"empty one: wakes that were waiting or running are in the kept file only")
    logger.error("kanban boomerang-wake: %s", damage)
    os.replace(path, kept)
    from gateway.shutdown_forensics import start_page

    if not start_page(_PAGER, kept.name, f"⚠️ boomerang-wake: {damage}. Read its open claims and wake their cards by hand."):
        logger.error("kanban boomerang-wake: the damaged state file %s was not paged", kept)
    return {}, None


async def reconcile_tick(runner: Any) -> None:
    """The notifier's reconcile, before it dispatches anything. The first one of a boot puts the waiting wakes of
    the process before back in line; only then does the queue give out slots."""
    from gateway import kanban_boomerang_wake as ah

    try:
        await ah.reconcile(runner)
    except Exception as exc:  # health: allow BLE001 -- the next tick retries; a bad claim must not stop every wake
        _tick_step_failed(logger, "kanban boomerang-wake reconcile failed: %s", exc)
    if QUEUE.restored or ah._gateway_stopping(runner):
        return
    # The tasks reconcile created take their place in their first step: let each of them run it.
    entered = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(entered.set_result, None)
    await entered
    QUEUE.open()
    _publish(runner)


def _publish(runner: Any) -> None:
    """Put the queue into ``gateway_state.json`` (off the loop, in the status writer's own order)."""
    write = getattr(runner, "_dispatch_runtime_status_write", None)
    if write is not None:
        write(wake_children=QUEUE.snapshot())


def status_lines(state: Optional[dict], now: Optional[float] = None) -> list[str]:
    """The ``hermes gateway status`` line. Nothing before this gateway process's first wake."""
    snap = (state or {}).get("wake_children")
    if not isinstance(snap, dict) or snap.get("pid") != (state or {}).get("pid"):
        return []
    line = f"Board-wake children: {snap['running']} running (cap {snap['cap'] or 'off'}), {snap['queued']} queued"
    if snap.get("oldest_queued_at"):
        line += f", oldest waiting {max(0, (time.time() if now is None else now) - snap['oldest_queued_at']):.0f} s"
    return [line]
