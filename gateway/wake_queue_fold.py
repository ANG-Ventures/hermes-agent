"""Card wakes that waited too long in a busy chat's queue leave as one ``[wake digest]``, next (t_9451091e).

The queue gives one item per turn, and a digest made past the wake budget starts behind the wakes that filled it: on
12-31 two of them waited over 3 h 40 min. ``kanban.wake_queue.fold_after``, seconds, read at every turn end: once the
oldest waiting card wake is older and no person's message waits, all waiting wakes become one digest per destination,
where the first of them waited. 0 = off. The fold only regroups, without an await: each digest is checked at its own
dequeue, as every queued item is. A goal continuation goes last, and runs next once a digest had its turn ahead of it
(``_fold_passed``): with turns longer than ``fold_after`` a wake is old at every turn end.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from types import SimpleNamespace
from typing import Any, Callable, Optional

from gateway import queue_mgmt, wake_digest
from gateway.dead_home_wake import wake_cards
from gateway.kanban_wake_route import cut
from gateway.kanban_watchers_common import _run_in_fresh_context
from gateway.wake_kind import DIGEST, KANBAN
from hermes_cli.goals import is_goal_synthetic_event

logger = logging.getLogger(__name__)


def read_fold_after() -> float:
    """``kanban.wake_queue.fold_after`` as the gateway's own config has it now (blocking). A bad value is 0, off."""
    from hermes_cli.config import load_config_readonly

    try:
        kanban = (_run_in_fresh_context(load_config_readonly) or {}).get("kanban") or {}
        value = (kanban.get("wake_queue") or {}).get("fold_after", 0)
    except Exception as exc:  # health: allow BLE001 -- an unreadable config must not stop a turn end
        logger.warning("kanban.wake_queue not read (%s); the fold is off", exc)
        return 0
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf:
        return value
    logger.warning("kanban.wake_queue.fold_after is not a usable number; the fold is off")
    return 0


def _is_card_wake(event: Any) -> bool:
    return event.internal and (event.wake_kind in (KANBAN, DIGEST) or bool(wake_cards(event)))


def is_fold_digest(event: Any) -> bool:
    """A ``[wake digest]`` that this fold made of waiting wakes."""
    return getattr(event, "_fold_digest", False) is True


def _among(event: Any, events: list) -> bool:
    return any(event is e for e in events)


def show_whole(event: Any, *, past_budget: bool = False) -> None:
    """*event*'s line in a digest becomes all it says; not the reads its slot kept, which stand whole below the lines.
    *past_budget*: as long as the line of an event that went straight to the chat (t_88c1c931). The line its producer
    built stays whole, and the rest gets what room is left."""
    meta = event.metadata or {}
    line = wake_digest.whole_line(SimpleNamespace(text=wake_digest.base_text(event), metadata=meta))
    if past_budget:
        built, shown = meta.get(wake_digest.DIGEST_LINE_KEY) or "", cut(line[wake_digest.DIGEST_LINE_KEY])
        line = {wake_digest.DIGEST_LINE_KEY: shown if shown.startswith(built) else built}
    event.metadata = {**meta, **line}


def join_fold(digest: Any, event: Any) -> None:
    """Before *event*, which arrives, takes its card's line in a waiting *digest*. One that the fold made exists below
    the wake budget too, where the card's own slot would have shown all of *event* (Prism 23196fd1dd41)."""
    show_whole(event, past_budget=not is_fold_digest(digest))


def foldable_wakes(events: list[Any]) -> list[Any]:
    """Those of *events* that ``run_busy.digest_released_wakes`` folds. Prism d78990f79b5a: a digest carries text only, and
    only a destination with 2+ wakes saves a turn; a lone wake keeps its full text."""
    from gateway.run_busy import _is_plugin_wake, _wake_binding

    able = [e for e in events if getattr(e, "internal", False) and not _is_plugin_wake(e)
            and not is_goal_synthetic_event(e) and not getattr(e, "_absorbed_person_input", False)
            and not getattr(e, "media_urls", None)]
    bindings = [_wake_binding(e) for e in able]
    return [e for e, binding in zip(able, bindings) if bindings.count(binding) >= 2]


def fold_old_wakes(runner: Any, key: str, adapter: Any, fold_after: float) -> None:
    """At a turn end, before the dequeue. The queue stays as it is when nothing is due."""
    from gateway.run_busy import digest_released_wakes

    queued = queue_mgmt.active_items(runner, key, adapter)
    if not fold_after or any(queue_mgmt.is_person_item(runner, e) for e in queued):   # a person's turn is next
        return
    passed = [e for e in queued if getattr(e, "_fold_passed", False)]
    if passed:
        queue_mgmt.rewrite_active(runner, key, adapter, passed + [e for e in queued if not _among(e, passed)], arm=None)
        return
    fold = foldable_wakes(queued)
    oldest = max((time.time() - e.timestamp.timestamp() for e in queued if _is_card_wake(e)), default=0)
    if not fold or oldest <= fold_after:
        return
    for event in fold:
        if getattr(event, "_wake_digest", None) is None and wake_cards(event):
            show_whole(event)
    goals = [e for e in queued if is_goal_synthetic_event(e)]
    items = digest_released_wakes([e for e in queued if not _among(e, goals)])
    digests = [e for e in items if _among(e, fold) or not _among(e, queued)]
    for digest in digests:
        digest._fold_digest = True
    queue_mgmt.rewrite_active(runner, key, adapter, items + goals, arm=None)
    logger.info("queue_mgmt op=fold_wakes session=%s folded=%d digests=%d oldest_s=%.0f fold_after=%g",
                key, len(fold), len(digests), oldest, fold_after)


async def dequeue_next(runner: Any, key: str, adapter: Any, session_id: Optional[str], owns_queue: Callable[[], bool],
                       generation: Optional[int], result: dict, *, steer_queued: bool) -> tuple[bool, Any]:
    """The turn-end drain's next item, checked, or None. False, and nothing in hand, once a /stop, /new or newer turn
    owns the queue: the item is in flight while it is checked, so whoever ends the drain puts it back. With unread
    text on the turn's *result*, but for a person's steer that is queued, nothing is read before the pop, and the fold
    waits for the next turn end."""
    from gateway.job_wake_read import drop_handled_job
    from gateway.kanban_wake_freshness import drop_stale

    unread = result.get("pending_steer") and (not steer_queued or result.get("_pending_steer_internal"))
    loose = unread or (result.get("interrupted") and result.get("interrupt_message"))
    fold_after = 0 if loose else await asyncio.to_thread(read_fold_after)
    if not owns_queue():
        return False, None
    while (event := runner._select_and_dequeue(key, adapter, fold_after)) is not None:
        queue_mgmt.mark_inflight(runner, key, event, generation=generation)   # popped: in no store now
        try:
            stale = await drop_stale(event) or await drop_handled_job(event, session_id)
        except BaseException:   # cancelled: a /stop or /new has put it back, or nobody has
            queue_mgmt.reclaim_inflight(runner, key, only=event)
            raise
        # A person item (an absorbed wake included) is kept even when judged stale: its text runs.
        if stale := stale and not queue_mgmt.is_person_item(runner, event):
            queue_mgmt.claim_inflight(runner, key, event)   # dropped
        if not owns_queue():
            queue_mgmt.reclaim_inflight(runner, key, only=event)
            return False, None
        if not stale:
            break
    if event is not None:
        event._fold_passed = False
    if is_fold_digest(event):
        for waiting in queue_mgmt.active_items(runner, key, adapter):
            if is_goal_synthetic_event(waiting):
                waiting._fold_passed = True
    return True, event
