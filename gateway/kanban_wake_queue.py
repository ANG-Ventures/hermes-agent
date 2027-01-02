"""How many board-wake children run at once in one gateway, and the queue behind them (t_af5e0309).

``delegation.boomerang.wake_child.max_concurrent`` (default 10, 0 = no cap) children of
``gateway/kanban_boomerang_wake.py`` run at once; the other claimed wakes wait here in arrival order. A
waiting wake is an open claim with ``queued_at`` and no ``slot_at``: a restart puts the same claim back in
its place and spends no retry, because no child ran. Its 45 min budget starts when its child does. Session
asks (``gateway/session_ask.py``) are not counted: a person's question is waiting on them.

A wake that waited acts on nothing decided before the wait: when its turn comes, :func:`start_check` reads the
emergency stop, the card and its home again. Every child, waited or not, also asks the stop right before it starts
(:func:`unless_stopped`). After a boot no wake gets a slot until the waiting ones of the
process before are back in line (:func:`reconcile_tick`).

Merge rule: a wake still waiting is merged into a newer wake that arrives for the same card (same board
and same resolved home session) when both have the same disposition row, or when the card has changed
status since the older one was claimed (its verdict would be refused as ``state moved``). The newer wake
takes the older one's place in line and carries its text; the older claim closes with outcome ``merged``
and ``merged_into``, in the same write. A ``mechanical_wake`` never merges either way: each one reports its
own job. A wake whose child has started is never merged.

The line of a lost wake ends with "; a later wake for this card ..." when :func:`_later_wake` finds one. That read
chooses words only, so a slow one never holds the line: when it takes over ``WORDING_WAIT_S``, or is skipped because
an earlier one has not ended, the line goes out without the suffix. A line without it does not say that there is no
later wake. The read waits for ``kanban_boomerang_wake._LOCK``, which every read and write of the wake state holds.
With ``records.owed_wakes`` on **or in shadow** that includes asking the cards' boards, over ssh when they are on
another computer: one hold may then last ``kanban_coordinator.CALL_S`` (see ``kanban_wake_rows``). So nothing on the
event loop may take that lock, and building a ``BoomerangWakeState`` takes it.
"""
from __future__ import annotations

import asyncio
import bisect
import contextvars
import hashlib
import itertools
import json
import logging
import os
import re
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Literal, Optional

from agent.daemon_pool import DaemonThreadPoolExecutor
from gateway import kanban_wake_carry as wake_carry, kanban_wake_freshness as fresh
from gateway.kanban_watchers_common import _run_in_fresh_context, _tick_step_failed
from terminal_backends.delegated_child_qos import CARD_EVENT_HELPER
from hermes_cli.kanban_board_home import on_board_home, stopped as stopped_file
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
#: Board events the moved check never counts, whichever session wrote them (t_18dd13a8): each says how the board or a
#: host runs the card, never what the card is, asks or got. A kind that could bear on a verdict stays out.
HOUSEKEEPING_KINDS = frozenset({
    "heartbeat", "claim_extended",                                  # the worker that held the card still lives
    "loop_host_ended", "orphans_reaped", "worker_leftovers_reaped",  # processes of a run that is over
    "loop_host_transcript_owed", "loop_host_transcript_tried", "loop_host_transcript",  # its session store, fetched later
    "continuation_observed", "placement_affinity_warn", "retention_shadow",   # a log of what a switched-off rule would do
    "allocation_wait",                                              # no host is free yet: the card stays ready
    "dispatch_scope_partial", "dispatch_scope_unknown", "dispatch_collision_warning",   # the file overlap check's notes
    "boomerang_helper_grant", "boomerang_helper_answer",            # another event's helper started, or answered
    "attachment_read",                                              # someone was handed a file's bytes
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

    def snapshot(self) -> dict:
        return {"pid": os.getpid(), "cap": self.cap, "running": len(self._running), "queued": len(self._waiting),
                "oldest_queued_at": self._waiting[0].entry["queued_at"] if self._waiting else None}


QUEUE = WakeQueue()


# --- the ledger row of a closed claim (t_54a213a4) ----------------------------------------

#: What every row has, null when that stage did not happen (each field: the kanban docs page, "The wake ledger").
_ROW_FIELDS = ("event_ts", "queued_at", "slot_at", "child_started_at", "child_mode", "child_route", "fallback")
LEDGER_FIELDS = frozenset({*_ROW_FIELDS, "child_ran"})
NO_REASON = "no reason recorded"
EPISODE_ANSWERED = "the review's first helper already answered it"
ON_BOARD = "its verdict was already on the board"
RESTART_CUT = "a gateway restart cut it; the wake runs again"


def ledger_row(claim: dict, was: Optional[str] = None) -> dict:
    """``claim``, completed as its ledger row when this write closes it; ``was``: its state before. Every close goes
    through here. A missing reason is a bug that must not cost the wake: the row says so and the log warns. A session
    ask (no board event) is not a card event and stays as it is."""
    if claim.get("state") != "terminal" or was == "terminal" or claim.get("event_id") is None:
        return claim
    row = {**dict.fromkeys(_ROW_FIELDS), **claim, "child_ran": bool(claim.get("child_mode"))}
    row["finished_at"] = claim.get("finished_at") or time.time()
    if claim.get("blocked_budget_exhausted"):   # past the queue (``run_queued``); open, it keeps them for a restart
        row["queued_at"] = row["slot_at"] = None
    if not str(claim.get("reason") or "").strip():
        logger.warning("kanban boomerang-wake: %s closed without a reason (outcome %s)", claim.get("key"), claim.get("outcome"))
        row["reason"] = NO_REASON
    return row


class ChildRun:
    """The helpers of one wake, as its ledger row names them. Filled from the child's thread and its watcher."""

    def __init__(self) -> None:
        self.fields: dict = {}   # of the claim; no ``child_*`` while no helper has run
        self._routes: list[str] = []
        self._ids: dict[str, str] = {}   # a planned route that names a slot -> the same route with its model id
        self._mode = ""
        self.moved_to: Optional[str] = None   # where the last helper's own fallback list took it

    def trying(self, route: str, mode: str) -> None:
        self._routes.append(route)
        self._mode, self.moved_to = mode, None
        self._note_tried()

    def _note_tried(self) -> None:
        tried = [route for route, _again in itertools.groupby(self._ids.get(r, r) for r in self._routes)]
        if len(tried) > 1:   # also when the last one never started
            self.fields = {**self.fields, "fallback": tried}   # a new dict: the watcher may be reading the old one

    def ran(self, started_at: Optional[float]) -> None:
        last = self._routes[-1]
        self.fields = {"child_started_at": started_at, **self.fields, "child_mode": self._mode,
                       "child_route": self._ids.get(last, last)}

    def ended(self, result: dict) -> dict:
        """``result``, the child's entry of ``delegate_task``. One that made no call and did not complete never ran."""
        if not (result.get("api_calls") or result.get("status") == "completed"):
            return result
        on, planned = result.get("route") or {}, self._routes[-1]
        if on.get("fallback_activated"):   # its own chain took over: the route it ended on
            self.moved_to = f"{on.get('provider') or '?'}/{on.get('model') or '?'}"
            self._routes.append(self.moved_to)
        elif result.get("model"):
            self._ids[planned] = f"{planned.partition('/')[0]}/{result['model']}"
        self._note_tried()
        # Its own clock, which starts after the delegate queue; it stops before the child is torn down, so a start the
        # watcher missed reads late by that much. No clock: null, never a guess.
        took = result.get("duration_seconds")
        self.ran(None if took is None else time.time() - float(took))
        return result


#: The run of the wake whose task this is; None in a session ask.
CHILD_RUN: contextvars.ContextVar[Optional[ChildRun]] = contextvars.ContextVar("wake_child_run", default=None)


def child_run(route: str, mode: str) -> ChildRun:
    """A helper is about to be asked for on ``route``: the wake's record (a throwaway one in a session ask)."""
    run = CHILD_RUN.get() or ChildRun()
    run.trying(route, mode)
    return run


def moved_to() -> Optional[str]:
    run = CHILD_RUN.get()
    return run.moved_to if run else None


def child_seen(record: dict) -> dict:
    """The claim's fields once the child is in the live registry: a restart may leave nothing else that says it ran."""
    child = {"child_session": record["session_id"], "subagent_id": record.get("subagent_id")}
    run = CHILD_RUN.get()
    if run is None or record.get("status") == "queued":
        return child
    run.ran(record.get("started_at"))
    return {**child, **run.fields}


async def recorded(entry: dict, state: Any, child: Awaitable[tuple]) -> tuple:
    """``child``'s result, with what ran put on the claim before anything closes it."""
    from gateway import kanban_boomerang_wake as ah

    try:
        return await child
    finally:
        run = CHILD_RUN.get()
        if run is not None and run.fields:
            try:
                live = await asyncio.to_thread(state.get_claim, entry["key"]) or {}
                if any(live.get(k) != v for k, v in run.fields.items()):   # else the watcher wrote all of it
                    await asyncio.to_thread(state.update_claim, entry["key"], unless_state=(ah.STATE_TERMINAL,), **run.fields)
            except Exception as exc:  # health: allow BLE001 -- the row is a record: the verdict goes on without it
                logger.warning("kanban boomerang-wake: what ran for %s not recorded: %s", entry["key"], exc)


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


def started_as(key: str) -> Optional[str]:
    """The key under which the helper now running for the claim *key* was started, or None when none runs. The files
    call a retried claim ``<key>#restartN`` and the rows call it *key*: with ``records.owed_wakes`` switched on while
    that helper runs, its task keeps the name of the files."""
    from gateway import kanban_boomerang_wake as ah

    task = ah._INFLIGHT.get(key)
    if task is not None and not task.done():
        return key
    return next((k for k, t in list(ah._INFLIGHT.items())
                 if k.startswith(key + "#") and not k.endswith("#cancel") and not t.done()), None)


def keep_started_names(data: dict, archived: dict) -> None:
    """The other way round, for that helper's own reads and writes, which go on through the state it was started with:
    its claim, which the import stored under *key*, is ``<key>#restartN`` to it again. Of the
    claim that was cut the import kept nothing: *archived* has it, or it is said here as the files say it."""
    from gateway import kanban_boomerang_wake as ah

    claims = data.get("claims")
    if not isinstance(claims, dict):
        return
    for name, task in list(ah._INFLIGHT.items()):
        key, renamed, _ = name.partition("#")
        if not renamed or name.endswith("#cancel") or name in claims or key not in claims or task.done():
            continue
        claim = claims[key]
        claims[name] = dict(claim, key=name)
        if claim.get("state") != ah.STATE_TERMINAL:
            claims[key] = archived.get(key) or dict(claim, state=ah.STATE_TERMINAL, outcome="redispatched_after_restart",
                                                    redispatched_as=name, reason=RESTART_CUT)
        for did, row in ah.BoomerangWakeState._handbacks_of(data).items():
            if row.get("claim_key") == key:
                data["handbacks"][did] = dict(row, claim_key=name)


#: State files last written by a state that does not mirror to the shadow rows: one made before the switch went to
#: shadow, which its helper or its reconcile pass still uses. The next read in shadow records what differs.
UNMIRRORED: set[Path] = set()


def mark_write(state: Any, data: dict) -> None:
    """What a write of the state file says of its writer, for the states of the other modes."""
    mode = getattr(state, "mode", None)
    if mode != "on":
        data.pop("rows", None)   # kanban_wake_rows.ROWS_MARK
    if mode != "shadow":
        UNMIRRORED.add(state.path)


def claim_outcomes(board: Optional[str], task_id: str, event_ids: list) -> dict:
    """event id -> the outcome so far of the claim that owns the event's wake; no entry without a claim (blocking)."""
    from gateway import kanban_boomerang_wake as ah

    state = ah.BoomerangWakeState()
    if not event_ids:
        return {}
    if ah._row_mode(state):
        return state.claim_outcomes(board, task_id, event_ids)
    if not state.path.exists():
        return {}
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
        entries = [{**claims[k], "slot_at": None} for k in keys if never_started(claims.get(k) or {})]
        if any(claims[e["key"]].get("slot_at") for e in entries):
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
        ah.track(entry["key"], run_queued(runner, entry, state, run))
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
    CHILD_RUN.set(ChildRun())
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
    or neither, so no wake is lost and none runs twice. Returns the entries closed. An ``entry`` that was
    itself stopped meanwhile closes nothing: ``reconcile`` puts the absorbed wakes back in line."""
    from gateway import kanban_boomerang_wake as ah

    closed = (ah.STATE_CANCELLED, ah.STATE_TERMINAL)
    with ah._LOCK:
        data = state._read()
        claims = state._claims_of(data)
        live = claims.get(entry["key"]) or {}
        if live.get("state") not in closed:
            claims[entry["key"]] = {**live, "wake_text": entry["wake_text"], "queued_at": entry["queued_at"],
                                    **({"slot_at": None} if waited else {})}
        elif live.get("outcome") != "merged":
            return []
        done = [old for old in absorbed if (claims.get(old["key"]) or {}).get("state") not in closed]
        for old in done:
            claims[old["key"]] = ledger_row({
                **claims[old["key"]], "state": ah.STATE_TERMINAL, "outcome": "merged", "merged_into": entry["key"],
                "reason": "a newer wake of this card took it over while it waited"})
        data["claims"] = claims
        state._write(data)
    return done


async def _record_wait(entry: dict, absorbed: list[dict], state: Any, waited: bool) -> None:
    done = await asyncio.to_thread(_write_wait, entry, absorbed, state, waited)
    for old in done:
        logger.info("kanban boomerang-wake: %s wake %s merged into %s delegation=%s", old["task_id"], old["key"],
                    entry["key"], old.get("delegation_id"))
        await _close_ledger(old, "merged")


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


def merge_hold(task_id: str, read_comments: Callable[[], list], row_open: Callable[[], bool]) -> bool:
    """An operator's ``merge-hold: <reason>`` comment is active on the card, by the lander's own rule (hermes-home
    ``land_on_approve.merge_hold_reason``): the newest line of an operator writing outside a worker run wins, and
    ``merge-hold: release`` lifts it. A comment is stored without its indent, so an indented release, which is an
    example, reads here like a real one: ``row_open`` (``kanban_records_pr_state.card_held``) also holds the card. A card
    held before it had rows goes by its comments alone. What cannot be read counts as a hold. False while the row's
    stop file is present."""
    from hermes_cli.kanban_close_on_guard import comment_can_hold

    if stopped_file(merge_hold_stop_file_path()):
        return False
    held = False
    try:
        for c in sorted(read_comments(), key=lambda c: (c.created_at, c.id)):
            lines = _MERGE_HOLD_RE.findall(c.body or "")
            if lines and c.run_id is None and comment_can_hold(c.author, c.body):
                held = lines[-1].strip().lower() != "release"
        return held or row_open()
    except Exception as exc:  # health: allow BLE001 -- unread comments may hold a hold: the owner reads the PR
        logger.warning("kanban boomerang-wake: comments of %s not read for a merge-hold (%s); surfacing", task_id, exc)
        return True


def classify_now(kb: Any, conn: Any, task: Any, ev: Any, retries: int, pr_health: Any, memo: dict,
                 hold_open: Optional[bool] = None) -> Any:
    """The disposition of one card event against ``task`` as given (blocking: PR health). ``hold_open``: the card's
    hold row, when the caller read it; else it is read on ``conn``."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_records_pr_state import card_held

    payload = ev.payload
    if ev.kind == "review_requested":
        tid = str(ah._field(task, "id"))
        payload = ah.review_payload(kb, conn, tid, ah._field(task, "result"), ev.payload, ev.run_id,
                                    pr_health, memo)
        payload["human_reviewer"] = ah.human_reviewer(ev.payload, task)
        payload["operator_read"] = ah.operator_read(task)
        payload["merge_hold"] = merge_hold(tid, lambda: kb.list_comments(conn, tid),
                                           lambda: card_held(conn, tid) if hold_open is None else hold_open)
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


@on_board_home()
def _status_now(board: Optional[str], task_id: str) -> Optional[str]:
    from gateway import kanban_wake_freshness as fresh

    return fresh.read_status(board, task_id)


@actor_evaluation()
def start_check(runner: Any, claim: dict, state: Any) -> StartCheck:
    """The one place that decides what a wake that waited does, from what is true now (blocking): the emergency
    stop, the card's home, whether the wake still applies, and its class. The claim only says which wake it is,
    and what the card looked like then, to tell whether it moved."""
    from gateway import kanban_boomerang_wake as ah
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
    status = _status_now(board, tid)
    if status != claim.get("status") and fresh.is_stale(status, ev.kind, ev.payload):
        return StartCheck(moot, f"the card is {status}", home)
    if is_stopped(state):
        return StartCheck("surface", _STOPPED, home)
    if not ah.opted_in(card.task):
        return StartCheck("surface", "boomerang wake is off on the card", home)
    if claim.get("row") == ah.ROW_REVIEW_DEADMAN and (
            ah.review_episode_answered(state, board, tid, event_id) or ah.deadman_owner_acted({**claim, **home})):
        return StartCheck("drop", "the review was answered", home)
    # A crash wake already counted its own retry when it was claimed.
    retries = 0 if claim.get("row") == "crash_first_occurrence" else state.retries(tid)
    # The review's own run, the comments and the hold row are all the classifier reads from the board: they are on ``card``.
    read = SimpleNamespace(get_run=lambda _conn, _run_id: card.run, list_comments=lambda _conn, _tid: card.comments)
    disp = classify_now(read, None, card.task, ev, retries, ah._health_fn(), {}, card.hold_open)
    switched = disp.row in (ah.ROW_REVIEW_DEADMAN, ah.ROW_MECHANICAL_WAKE) and not ah.row_enabled(disp.row)
    if disp.verdict != AUTO or switched:
        return StartCheck("surface", f"the card is now the owner's to read (row {disp.row}{', off' if switched else ''})", home)
    since = [e for e in card.events if e.id > cursor]
    snap = ah.card_snapshot(board, tid)
    if ((snap["status"], snap["assignee"]) != (claim.get("status"), claim.get("assignee"))
            or any(e.kind not in _PASSABLE and not ah._moved_noise(
                (e.actor_session_id, e.kind, json.dumps(e.payload), e.created_at), None) for e in since)):
        return StartCheck("start", fields=home)   # the card moved: the old, stricter snapshot refuses a write on it
    return StartCheck("start", fields={
        **home, "row": disp.row, "mode": disp.mode, "pr": snap["pr"], "head": snap["head"],
        "cursor_event_id": max((e.id for e in since), default=cursor),
        "assessed_card_digest": ah._card_digest(snap["card_text"]), "assessed_last_comment": snap["last_comment"]})


async def _start(runner: Any, entry: dict, state: Any) -> Optional[dict]:
    """:func:`start_check` carried out: the claim, with its slot, when its child may start; else None."""
    from gateway import kanban_boomerang_wake as ah

    closed = (ah.STATE_CANCELLED, ah.STATE_TERMINAL)
    for left in range(_CHECK_TRIES - 1, -1, -1):
        try:
            check = await asyncio.to_thread(fresh.on_board, entry, start_check, runner, entry, state)
            break
        except Exception as exc:  # health: allow BLE001 -- unread facts start no child; the wake still goes to a home
            logger.warning("kanban boomerang-wake: %s not re-read after its wait (%d tries left): %s", entry["task_id"],
                           left, exc)
            check = StartCheck("surface", "the card could not be read")
            if left:
                await asyncio.sleep(_CHECK_RETRY_S)
    if check.verdict == "start":
        return await asyncio.to_thread(state.update_claim, entry["key"], unless_state=closed, slot_at=time.time(),
                                       **check.fields) or entry
    live = await asyncio.to_thread(state.get_claim, entry["key"]) or entry
    if live.get("state") in closed:
        return None
    live = {**live, "slot_at": time.time()}   # its turn came, and ends here
    logger.info("kanban boomerang-wake: %s starts no child after its wait: %s (%s) delegation=%s", entry["task_id"],
                check.reason, check.verdict, entry.get("delegation_id"))
    await _close_ledger(entry, "owner_review" if check.verdict == "surface" else "dropped")
    if check.verdict == "surface":
        await _surface(runner, {**live, **check.fields}, state, check.reason)
        return None
    await _drop(live, state, check.reason, comment=bool(check.fields))   # a card that is gone has no thread
    return None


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
                            state=ah.STATE_TERMINAL, outcome="dropped", reason=reason, slot_at=entry.get("slot_at"))


async def write_landed(entry: dict) -> Optional[bool]:
    """Whether the board has the receipt of an executing claim. None: its board was refused or cannot be read, so the
    claim stays as it is for the next tick, and the claims after it still get their turn."""
    from gateway import kanban_boomerang_wake as ah

    try:
        return await asyncio.to_thread(
            fresh.on_board, entry, ah.board_has_receipt, entry.get("board"), entry["task_id"], entry["delegation_id"])
    except Exception as exc:  # health: allow BLE001 -- one claim's board must not stop the recovery of the others
        logger.warning("kanban boomerang-wake: %s receipt not read (%s); its claim waits", entry["task_id"], exc)
        return None


def done_parts(row: dict, delegation_id: str) -> Optional[set]:
    """The parts of a pending handback the board has a receipt for (blocking). None: the board is busy, and they may
    have been sent already, so the next drain asks again."""
    from gateway import kanban_boomerang_wake as ah

    try:
        return fresh.on_board(row, ah._board_delivered, row.get("board"), row["task_id"], delegation_id)
    except Exception as exc:  # health: allow BLE001 -- unreadable board: send; the state row still dedupes
        if is_busy_error(exc):
            return None
        logger.debug("kanban boomerang-wake: delivered read for %s failed (%s)", row.get("task_id"), exc)
        return set()


LOST_PREFIX = "⚠️ boomerang-wake lost "
HANDED_OVER = "the wake was handed over"   # the session accepted it; a busy queue, a stop or a crash can still lose it
TO_HERE = " to this session"
INSTEAD = " here instead"
TO_OWNER = " to the card's owner session, not to this chat"
# limit-reason: two local reads take ms; each may wait for a board on another computer for 600 s (CALL_S)
WORDING_WAIT_S = 10.0
_WORDING_READS = DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="wake-line-read")
_unanswered: Optional[Future] = None   # the read that outlived its wait; until it ends, lines go out without a read


def lost_lines(task_id: str, reason: str) -> dict:
    """The chat line of a wake whose helper gave no result, for each end of its re-surface: ``send_part`` posts
    ``delivered_line`` once the owner session accepted the wake, else ``line``. The line goes to the
    claim's ``route``; ``delivered_away_line`` is for a route that is not the owner session's chat."""
    why = reason.removeprefix("gateway restart, ")
    cut = why != reason
    accepted = (f"boomerang-wake {task_id}: {'helper cut by a gateway restart' if cut else 'no helper result'} "
                f"({why}); {HANDED_OVER}")
    return {
        "line": f"{LOST_PREFIX}{task_id} (reason: {reason})" + ("; the wake was NOT delivered" if cut else ""),
        "delivered_line": accepted + TO_HERE,
        "delivered_away_line": accepted + TO_OWNER}


def no_helper_lines(task_id: str, reason: str, busy_s: Optional[float] = None) -> dict:
    """The chat lines of a wake no helper handled: it failed (``reason``), or none ran because the session stayed busy
    for ``busy_s``. ``delivered_line`` once the session accepted the wake (t_71436b28), ``owed_line`` while a refused
    wake is still tried again (t_afe3da49). One that was given up on keeps the row's ``line``, which says failed."""
    cause = reason.removeprefix("child failed: ").removeprefix("dispatch failed: ") or "no reason given"
    why = (f"boomerang-wake {task_id}: "
           + (f"no helper handled it ({cause}); " if busy_s is None else
              f"no helper ran (this session was busy for {busy_s:.0f} s); "))
    return {"owed_line": why + "the wake is not handed over yet", "delivered_line": why + HANDED_OVER + INSTEAD,
            "delivered_away_line": why + HANDED_OVER + TO_OWNER}


def line_kind(text: str) -> str:
    """Which line this is, for the log: its fixed opening words and whether it says the wake was handed over. The rest
    can hold a card's own text."""
    opening = " ".join(word for word in text.split(":", 1)[0].split() if not word.startswith(("t_", "(")))
    return f"{opening!r}, wake handed over: {'yes' if HANDED_OVER in text else 'not said'}"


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


async def _for_wording(read: Callable[..., Any], *args: Any, unread: Any) -> Any:
    """``read(*args)`` off the loop, or ``unread`` when it fails or takes over ``WORDING_WAIT_S``. Only the wording of
    an owed line depends on it, so it must not hold the line. The wait ends, the read does not: all of them share one
    thread, and none is tried while an unanswered one still has it."""
    global _unanswered
    try:
        if _unanswered is not None and not _unanswered.done():
            raise TimeoutError("an earlier read has not ended")
        job = _WORDING_READS.submit(read, *args)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(job), WORDING_WAIT_S)
        finally:
            if not job.cancel():   # running or done; one that still waited for the thread is dropped
                _unanswered = job
    except Exception as exc:  # health: allow BLE001 -- the line is owed whatever this read says
        logger.warning("kanban boomerang-wake: %s for the line of %s not read: %r", read.__name__,
                       args[-1].get("task_id"), exc)
        return unread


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
                    arrived: bool, turn_failure: Optional[dict]) -> bool:
    """One part of a pending handback; ``failure`` says why it was not taken, ``turn_failure`` why its turn just was not."""
    from gateway import kanban_boomerang_wake as ah

    token = ah._SEND_FAILURE.set(failure)
    try:
        if part == ah.PART_TURN:
            return await ah.resurface(runner, handback, handback.get("turn"))
        if handback.get("carry") and not await wake_carry.keep(runner, handback):
            failure["error"] = "line not kept for the chat's next message"
            return False
        if handled:
            refused = turn_failure is not None or bool(handback.get("turn_failed"))
            return await ah._deliver_handled_line(runner, handback, handback, turn_failed=refused)
        # ``delivered_line``: only on the turn part's receipt (``arrived``), never for a turn that is still owed or
        # was dead-lettered. That receipt is the session's acceptance, not a turn, so the line never says delivered.
        accepted = handback.get("delivered_line") if arrived else None
        away = handback.get("delivered_away_line") if arrived else None
        if away and not (here := await _for_wording(_route_is_home, runner, handback, unread=None)):
            # unread: names no session
            accepted = away if here is False else accepted.removesuffix(TO_HERE).removesuffix(INSTEAD)
        later = ""
        if str(handback.get("line") or "").startswith(LOST_PREFIX):
            later = await _for_wording(_later_wake, state, handback, unread="")
        if accepted:   # the replace: a line stored by a gateway from before t_b43bcc62
            accepted = accepted.replace("the wake was delivered", HANDED_OVER) + "; whether a turn ran on it is not known"
        # Refused, but not for good: the turn is tried again, so its wake has not failed.
        owed = turn_failure is not None and not (turn_failure.get("ended") or turn_failure.get("permanent"))
        line = accepted or (handback.get("owed_line") if owed else None) or handback.get("line")
        return await ah.post_line(runner, handback, str(line or "") + later)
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
                            reason=why, slot_at=entry.get("slot_at"), resurfaced=True, resurface_delivered=False,
                            handback=handback)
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
        CARD_EVENT_HELPER.set(True)   # in this child's own copy of the context (_run_child_watched)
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
        card = await asyncio.to_thread(fresh.on_board, entry, read_wake_card, entry["task_id"], int(entry["event_id"]),
                                       board=entry.get("board"))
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


def append_records(path: Path, records: list) -> None:
    """Append ``records`` as JSON lines, fsynced. A torn tail (crash mid-append) is closed with a
    newline first, so a new record never joins the fragment (Prism e9d482d1e7d6 / 12cc7535efb9)."""
    if not records:
        return
    payload = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                payload = b"\n" + payload
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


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
