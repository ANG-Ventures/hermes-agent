"""The end of a parked card's timer, with ``kanban.boomerang_wake_rows.timer_end: false`` (t_ab4a0ffa).

A park that runs out writes two events: the card's return to review (``review_requested``, which started a helper) and
right after it ``schedule_elapsed``, which wakes the chat itself and says why the card was parked. Owner's ruling
(Discord 1588221909043118180): a timer end starts no helper. So the first event is closed in the claim ledger and the
second is the chat's line. Where the second would not reach that chat, the first is an ordinary wake.

Two cases still start a helper. The board commits the two events one after the other: a notifier tick between them sees
no timer yet. And no helper has answered the review, so its deadman page (15 min without a word of the owner) has one.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from gateway import kanban_owner_wake as _ow
from gateway import kanban_wake_queue as wake_queue

logger = logging.getLogger(__name__)

ROW_TIMER_END = "timer_end"
TOLD = "the park's timer ended; its schedule_elapsed wake tells the chat"


def is_timer_end(board: Optional[str], task_id: str, event_id: int) -> bool:
    """Blocking. A person's unblock writes no ``schedule_elapsed``: that return is no timer end."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_db_notify import read_wake_card

    events = read_wake_card(task_id, event_id, board=board).events
    if not any(e.id == event_id and (e.payload or {}).get("source") == ah.PARK_RETURN_SOURCE for e in events):
        return False
    later = (e.kind for e in events if e.id > event_id and e.kind in ("schedule_elapsed", "scheduled", "review_requested"))
    return next(later, None) == "schedule_elapsed"


def chat_is_told(runner: Any, entry: dict, task: Any) -> bool:
    """Blocking. Whether the owner-wake of *task* goes to the chat ``entry["route"]``: the gates of its ``tick``."""
    from gateway import kanban_boomerang_wake as ah

    enabled, profiles = _ow.resolve_settings()
    if not enabled or _ow.wake_off(ah._field(task, "body")) or not _ow.nonspawnable(ah._field(task, "assignee")):
        return False
    home = ah._entry_home(getattr(runner, "session_store", None), entry, entry["home_sid"])
    return (home is not None and _ow.is_chat_origin(home) and _ow.owner_profile_of(runner, home) in profiles
            and wake_queue._route_is_home(runner, entry))


async def settle(runner: Any, route: dict, *, board: Optional[str], task: Any, event_id: int, kind: str, event_ts: Any,
                 disposition: Any, home_sid: Optional[str], held: Any = None, **_wake: Any) -> Optional[bool]:
    """What ``dispatch_or_warn`` answers for a timer end: True, the event is closed here; False, it wakes the chat
    itself. None: no timer end, or the switch is off, or the board could not be read: a helper, as before."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_db import pin_first_board_resolution

    if kind != "review_requested" or ah.row_enabled(ROW_TIMER_END):
        return None
    task_id = ah._field(task, "id")
    entry = {"board": board, "task_id": task_id, "home_sid": home_sid or "", "route": route, "owner_only": True}
    try:
        with pin_first_board_resolution():   # claimed in this tick
            timer_end = await asyncio.to_thread(is_timer_end, board, task_id, int(event_id))
        if not timer_end:
            return None
        if not await asyncio.to_thread(chat_is_told, runner, entry, task):
            return False
    except Exception as exc:  # health: allow BLE001 -- an unread board or home must not cost the wake
        logger.warning("kanban boomerang-wake: timer end of %s not read (%s); handled as before", task_id, exc)
        return None
    state, key = await ah._state_off_loop(), ah.claim_key(board, task_id, event_id)
    if held and getattr(state, "mode", None):
        state.held[key] = held
    await asyncio.to_thread(state.claim, key, {
        "key": key, "board": board, "task_id": task_id, "event_id": int(event_id), "kind": kind, "row": disposition.row,
        "state": ah.STATE_TERMINAL, "outcome": "dropped", "reason": TOLD, "event_ts": event_ts, "claimed_at": time.time()})
    logger.info("kanban notifier: boomerang-wake %s starts no child: %s", task_id, TOLD)
    return True   # claimed here, or by the other path before: owned
