"""Card wakes that waited too long in a busy chat's queue leave as one ``[wake digest]``, next (t_9451091e).

The queue gives one item per turn, and a digest made past the wake budget starts behind the wakes that filled it: on
12-31 two of them waited over 3 h 40 min. ``kanban.wake_queue.fold_after``, seconds, read at every turn end: once the
oldest waiting card wake is older and no person's message waits, all waiting wakes become one digest per destination,
ahead of the rest. 0 = off. A goal continuation that one fold went ahead of runs before the next (``_fold_passed``):
with turns longer than ``fold_after`` a wake is old at every turn end, and the continuation would never run.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from types import SimpleNamespace
from typing import Any, Callable, Optional

from gateway import queue_mgmt, wake_digest
from gateway.dead_home_wake import wake_cards
from gateway.job_wake_read import filter_job
from gateway.kanban_wake_freshness import filter_event
from gateway.kanban_watchers_common import _run_in_fresh_context
from gateway.wake_kind import DIGEST, KANBAN
from hermes_cli.goals import is_goal_synthetic_event

logger = logging.getLogger(__name__)

DEFAULT_FOLD_AFTER = 1800


def read_fold_after() -> float:
    """``kanban.wake_queue.fold_after`` as the gateway's own config has it now (blocking). A bad value is the default."""
    from hermes_cli.config import load_config_readonly

    try:
        kanban = (_run_in_fresh_context(load_config_readonly) or {}).get("kanban") or {}
        value = (kanban.get("wake_queue") or {}).get("fold_after", DEFAULT_FOLD_AFTER)
    except Exception as exc:  # health: allow BLE001 -- an unreadable config must not stop a turn end
        logger.warning("kanban.wake_queue not read (%s); using the default", exc)
        return DEFAULT_FOLD_AFTER
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return value
    logger.warning("kanban.wake_queue.fold_after=%r is not usable; using the default", value)
    return DEFAULT_FOLD_AFTER


def _is_card_wake(event: Any) -> bool:
    return event.wake_kind in (KANBAN, DIGEST) or bool(wake_cards(event))


def _among(event: Any, events: list) -> bool:
    return any(event is e for e in events)


def foldable_wakes(events: list[Any]) -> list[Any]:
    """Those of *events* that ``run_busy.digest_released_wakes`` folds. Prism d78990f79b5a: a digest carries text only, and
    only a destination with 2+ wakes saves a turn; a lone wake keeps its full text."""
    from gateway.run_busy import _is_plugin_wake, _wake_binding

    able = [e for e in events if getattr(e, "internal", False) and not _is_plugin_wake(e)
            and not is_goal_synthetic_event(e) and not getattr(e, "_absorbed_person_input", False)
            and not getattr(e, "media_urls", None)]
    bindings = [_wake_binding(e) for e in able]
    return [e for e, binding in zip(able, bindings) if bindings.count(binding) >= 2]


async def fold_old_wakes(runner: Any, key: str, adapter: Any, session_id: Optional[str],
                         owns_queue: Callable[[], bool]) -> bool:
    """At a turn end, before the dequeue. The queue stays as it is when nothing is due. False, and untouched, when a
    /stop, /new or newer turn took it over during the check: the caller may not dequeue from it."""
    from gateway.run_busy import digest_released_wakes

    def queue() -> list:
        return queue_mgmt.active_items(runner, key, adapter)

    def person_waits() -> bool:   # their turn is next: a digest made now would go stale behind it
        return any(queue_mgmt.is_person_item(runner, e) for e in queue())

    def handled(event: Any) -> bool:   # what a wake that takes its own turn is asked before it
        return filter_event(event, stage="fold") or filter_job(event, session_id)

    if person_waits():
        return owns_queue()
    passed = [e for e in queue() if getattr(e, "_fold_passed", False)]
    if passed:
        if owns_queue():
            others = [e for e in queue() if not _among(e, passed)]
            queue_mgmt.rewrite_active(runner, key, adapter, passed + others, arm=None)
        return owns_queue()
    waiting = [e.timestamp.timestamp() for e in queue() if e.internal and _is_card_wake(e)]
    if not waiting:
        return owns_queue()
    fold_after, oldest = await asyncio.to_thread(read_fold_after), time.time() - min(waiting)
    if not fold_after or oldest <= fold_after:
        return owns_queue()
    checked = foldable_wakes(queue())
    answers = []
    for event in checked:   # asked of a copy: text can join the queue's own event during the board read
        seen, text = copy.copy(event), event.text
        seen.metadata = {k: dict(v) if isinstance(v, dict) else v for k, v in (event.metadata or {}).items()}
        answers.append((event, text, seen, await asyncio.to_thread(handled, seen)))
    if not owns_queue():
        return False
    if person_waits():   # came during the check
        return True
    gone = []
    for event, text, seen, drop in answers:
        if event.text != text:   # a wake joined it during the check: the answer is not about what it says now
            continue
        if drop:
            gone.append(event)
        else:
            event.text, event.metadata = seen.text, seen.metadata
    # The queue as it is now: a wake that came during the check has not had it, and keeps its own turn.
    queued = [e for e in queue() if not _among(e, gone)]
    fold = foldable_wakes([e for e in queued if _among(e, checked)])
    for event in fold:
        if getattr(event, "_wake_digest", None) is None and wake_cards(event):
            # Not the reads its slot kept: the digest shows those whole, below the card lines.
            said = SimpleNamespace(text=wake_digest.base_text(event), metadata=event.metadata)
            event.metadata = {**event.metadata, **wake_digest.whole_line(said)}
    digests = digest_released_wakes(fold)
    rest = sorted((e for e in queued if not _among(e, fold)), key=lambda e: not _is_card_wake(e))
    if queue_mgmt.rewrite_active(runner, key, adapter, digests + rest, arm=None):
        for event in filter(is_goal_synthetic_event, rest):
            event._fold_passed = True
        logger.info("queue_mgmt op=fold_wakes session=%s folded=%d digests=%d dropped=%d oldest_s=%.0f fold_after=%g",
                    key, len(fold), len(digests), len(gone), oldest, fold_after)
    return True
