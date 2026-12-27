"""How the kanban notifier ends a claimed batch: settled, put back, or given up (t_5aae3059).

The collector moves a subscription's cursor before anything is sent, so whatever goes wrong afterwards has to end
here or the batch is lost. A put-back rewinds the whole claim and marks the lines already posted
(``last_ping_event_id``): the next tick skips those lines and still builds the wake from every event of the batch.
"""

from __future__ import annotations

from functools import partial
from typing import Any, Iterable, Iterator

from gateway.kanban_watchers_common import _to_thread_process_service, logger
from gateway.kanban_watchers_notifier import MAX_SEND_FAILURES


def each_delivery(deliveries: list) -> Iterator[Any]:
    """The tick's deliveries, each marked while it runs, so ``after_exception`` knows which one raised."""
    for d in deliveries:
        d["state"] = "running"
        yield d
        d["state"] = "done"


def _fail_key(sub: dict) -> tuple:
    return (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")


def _event_ids(d: dict) -> list:
    return [ev.id for ev in d["events"]]


async def put_back(runner: Any, d: dict) -> None:
    """Return a claim to its board; the next tick collects it again without the lines in ``d["posted"]``."""
    sub, board = d["sub"], d.get("board")
    posted: Iterable[int] = d.get("posted") or ()
    if posted:
        try:
            await _to_thread_process_service(partial(
                runner._kanban_sub_op, board, "record_notify_ping", sub, event_id=max(posted)))
        except Exception as exc:  # health: allow BLE001 -- a line posted twice beats a batch lost
            logger.warning("kanban notifier: posted lines of %s not marked, they may post again: %s",
                           sub["task_id"], exc)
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


async def settle(runner: Any, d: dict) -> None:
    """Delivered. The claim already moved the cursor, so a failed advance repeats and loses nothing."""
    d["settled"] = True
    try:
        await _to_thread_process_service(runner._kanban_advance, d["sub"], d["cursor"], d.get("board"))
    except Exception as exc:  # health: allow BLE001 -- see above
        logger.warning("kanban notifier: cursor of %s not written again after its delivery: %s",
                       d["sub"]["task_id"], exc)


def given_up(runner: Any) -> set:
    """Ids ``(board, event id)`` of events whose line could not be made; the loop passes over them."""
    if not hasattr(runner, "_kanban_given_up_events"):
        runner._kanban_given_up_events = set()
    return runner._kanban_given_up_events


async def _broke(runner: Any, d: dict, exc: Exception) -> None:
    """An exception no step of the delivery handles. Retried like a failed send; then only the event it was at is
    given up, and the rest of its batch goes out."""
    sub, counts, at = d["sub"], runner._kanban_sub_fail_counts, d.get("at")
    if d.get("settled"):
        logger.warning("kanban notifier: %s was delivered, its clean-up failed: %s", sub["task_id"], exc)
        return
    key = _fail_key(sub)
    fails = counts[key] = counts.get(key, 0) + 1
    logger.warning("kanban notifier: delivery for %s on board %s broke at event %s (attempt %d/%d): %s",
                   sub["task_id"], d.get("board"), at, fails, MAX_SEND_FAILURES, exc, exc_info=True)
    if fails >= MAX_SEND_FAILURES:
        counts.pop(key, None)
        if at is None:
            logger.error("kanban notifier: delivery for %s given up outside its lines, events %s, lines posted %s: %s",
                         sub["task_id"], _event_ids(d), sorted(d.get("posted") or ()), exc)
            return
        logger.error("kanban notifier: event %s of %s given up, its line is not posted: %s", at, sub["task_id"], exc)
        given_up(runner).add((d.get("board"), at))
    await put_back(runner, d)


async def after_exception(runner: Any, deliveries: list, exc: Exception) -> list:
    """The tick raised. Ends the delivery that broke and returns those not begun, for the loop to go on with. If
    none had begun, the fault is the tick's own: every claim is put back."""
    waiting = [d for d in deliveries if "state" not in d]
    broken = [d for d in deliveries if d.get("state") == "running"]
    if not broken:
        logger.warning("kanban notifier tick failed: %s", exc)
        for d in waiting:
            await put_back(runner, d)
        return []
    await _broke(runner, broken[0], exc)
    return waiting
