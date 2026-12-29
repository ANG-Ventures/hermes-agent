"""How the kanban notifier ends a claimed batch: settled, put back, or given up (t_5aae3059).

The collector moves a subscription's cursor before anything is sent and records the batch beside it
(``open_claim``), so whatever goes wrong afterwards ends here, or, when the process is killed, at the next gateway: it
delivers a batch nobody settled again, and a wake that has its boomerang claim by then is not run twice
(:func:`withhold_claimed`). A put-back rewinds the whole claim and remembers which lines were posted
(``Unfinished``): the next tick skips those lines and still builds the wake from every event of the batch. That
memory is the process's, like the held lines of the lifecycle digest: after a restart a line may post twice, and
none is missing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Iterator

from gateway.kanban_watchers_common import _to_thread_process_service, logger
from gateway.kanban_watchers_notifier import MAX_SEND_FAILURES, unwritten_settles


@dataclass
class Unfinished:
    """What one subscription's batch carries from a put-back to its next try; gone once it is settled."""
    posted: set[int] = field(default_factory=set)    # events whose line went out
    given_up: set[int] = field(default_factory=set)  # events whose line cannot be made: passed over
    # Exceptions no step handled, counted by the event they came at; None: before or after the lines.
    broke: dict[int | None, int] = field(default_factory=dict)


def each_delivery(deliveries: list) -> Iterator[Any]:
    """The tick's deliveries not begun yet, each marked while it runs, so ``after_exception`` knows which raised."""
    for d in deliveries:
        if "state" in d:
            continue
        d["state"] = "running"
        yield d
        d["state"] = "done"


def _fail_key(sub: dict) -> tuple:
    return (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")


def _batches(runner: Any) -> dict:
    if not hasattr(runner, "_kanban_unfinished"):
        runner._kanban_unfinished = {}
    return runner._kanban_unfinished


def _batch_key(d: dict) -> tuple:
    return (d.get("board"), *_fail_key(d["sub"]))


def unfinished(runner: Any, d: dict) -> Unfinished:
    """The record of ``d``'s subscription on its board. Per subscription: what one chat got or cannot get says
    nothing about another chat subscribed to the same card."""
    return _batches(runner).setdefault(_batch_key(d), Unfinished())


def _event_ids(d: dict) -> list:
    return [ev.id for ev in d["events"]]


async def put_back(runner: Any, d: dict) -> None:
    """Return a claim to its board; the next tick collects it again."""
    sub, board = d["sub"], d.get("board")
    try:
        await _to_thread_process_service(
            runner._kanban_rewind, sub, d["cursor"], d.get("old_cursor", 0), board)
    except Exception as exc:  # health: allow BLE001 -- the other deliveries of the tick still go out
        logger.error("kanban notifier: claim for %s on board %s not put back, events %s may be lost: %s",
                     sub["task_id"], board, _event_ids(d), exc)


async def delivery_failed(runner: Any, d: dict, what: str, exc: Exception, *, noun: str, gone: bool = False,
                          exc_info: bool = False) -> None:
    """A send or a wake that IS the delivery failed: put the claim back, or drop the subscription after
    MAX_SEND_FAILURES in a row (at once when the target is ``gone``)."""
    sub, counts = d["sub"], runner._kanban_sub_fail_counts
    key = _fail_key(sub)
    fails = counts[key] = counts.get(key, 0) + 1
    logger.warning("kanban notifier: %s (attempt %d/%d): %s", what, fails, MAX_SEND_FAILURES, exc, exc_info=exc_info)
    if fails < MAX_SEND_FAILURES and not gone:
        await put_back(runner, d)
        return
    logger.warning("kanban notifier: dropping subscription %s on %s after %d consecutive %s",
                   sub["task_id"], (sub["platform"] or "").lower(), fails, noun)
    await _to_thread_process_service(runner._kanban_unsub, sub, d.get("board"))
    counts.pop(key, None)
    _batches(runner).pop(_batch_key(d), None)


async def settle(runner: Any, d: dict) -> None:
    """Delivered: the batch's ``open_claim`` ends. The cursor has moved already; a failed write is made up by the next
    tick, and until then this process knows not to deliver the batch again. So it does when the claim is not there any
    more: the subscription has moved to another chat and took it along, or another gateway took the batch over."""
    d["settled"] = True
    _batches(runner).pop(_batch_key(d), None)
    claim, settled = d["sub"].get("open_claim"), False
    try:
        settled = await _to_thread_process_service(runner._kanban_advance, d["sub"], d["cursor"], d.get("board"))
    except Exception as exc:  # health: allow BLE001 -- see above
        logger.warning("kanban notifier: cursor of %s not written again after its delivery: %s",
                       d["sub"]["task_id"], exc)
    if claim and not settled:
        unwritten_settles(runner).add(claim)


async def withhold_claimed(d: dict) -> None:
    """Before the batch's wake is built: an event whose wake a boomerang claim owns already wakes nobody here, however
    the card reads now. It has one when the batch was claimed, dispatched and then not settled (a kill, a put-back).
    An event whose dispatch failed is the session's own wake, and so is a block for a subscription that is no chat
    (``dispatch_or_warn``): the claim belongs to the card's chat, and this wake is all the subscriber gets."""
    from gateway import kanban_owner_wake as owner_wake
    from gateway import kanban_wake_queue as wake_queue

    try:
        outcomes = await asyncio.to_thread(wake_queue.claim_outcomes, d.get("board"), d["sub"]["task_id"], _event_ids(d))
    except OSError as exc:   # as for a claim that cannot be written: the wake goes out
        logger.warning("kanban notifier: wake claims of %s not read: %s", d["sub"]["task_id"], exc)
        return
    chat = owner_wake.is_chat_origin(SimpleNamespace(origin=SimpleNamespace(**d["sub"])))
    blocks = set() if chat else {ev.id for ev in d["events"] if ev.kind == "blocked"}
    for event_id, outcome in outcomes.items():
        if event_id in blocks:
            continue
        if outcome == "dispatch_failed":
            (d.get("auto") or {}).pop(event_id, None)
        else:
            d.setdefault("suppressed", {})[event_id] = "boomerang-claimed"


async def _broke(runner: Any, d: dict, exc: Exception) -> None:
    """An exception no step of the delivery handles. The batch is put back every time; an event it was at
    MAX_SEND_FAILURES times is given up, and the rest of the batch goes out. With no event to blame nothing is given
    up: the batch waits until the fault is gone."""
    sub, at = d["sub"], d.get("at")
    if d.get("settled"):
        logger.warning("kanban notifier: %s was delivered, its clean-up failed: %s", sub["task_id"], exc)
        return
    batch = unfinished(runner, d)
    fails = batch.broke[at] = batch.broke.get(at, 0) + 1
    logger.warning("kanban notifier: delivery for %s on board %s broke at event %s (attempt %d/%d): %s",
                   sub["task_id"], d.get("board"), at, fails, MAX_SEND_FAILURES, exc, exc_info=True)
    if fails >= MAX_SEND_FAILURES:
        batch.broke.pop(at)
        if at is None:
            logger.error("kanban notifier: delivery for %s keeps failing outside its lines, events %s wait: %s",
                         sub["task_id"], _event_ids(d), exc)
        else:
            logger.error("kanban notifier: event %s of %s given up, its line is not posted: %s",
                         at, sub["task_id"], exc)
            batch.given_up.add(at)
    await put_back(runner, d)


async def after_exception(runner: Any, deliveries: list, exc: Exception) -> list:
    """The tick raised. Ends the delivery that broke and returns what the loop goes on with: those not begun, then
    those that broke this tick. ``each_delivery`` passes over the latter; they are there so that a lane's one failure
    notice, planned again, still names their cards. If none had begun, the fault is the tick's own: every claim is
    put back."""
    waiting = [d for d in deliveries if "state" not in d]
    running = [d for d in deliveries if d.get("state") == "running"]
    if not running:
        logger.warning("kanban notifier tick failed: %s", exc)
        for d in waiting:
            await put_back(runner, d)
        return []
    running[0]["state"] = "broke"
    await _broke(runner, running[0], exc)
    return waiting + [d for d in deliveries if d.get("state") == "broke"] if waiting else []
