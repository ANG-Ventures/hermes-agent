"""Hold a card's needs-input page while the wake of the same block is still being answered (t_9edec8ad).

A ``needs_input`` block both wakes the card's subscribed session and pages the operator. On 2026-12-29
all six pages were for cards unblocked 0.5 to 13 min after the block. The page now waits until the
block is :data:`HOLD_SECONDS` old: a wake that failed or was ignored is told then, never later. A card
whose block wakes no session is not held.
"""
from __future__ import annotations

HOLD_SECONDS = 20 * 60
# Clocks of two writers may differ a little; a block stamped further ahead is a clock fault, not a young block.
_SKEW_SECONDS = 60


def held(item: dict, now: float) -> bool:
    """Whether the page of ``item`` (a ``kanban_db.needs_input_page_candidates`` row) must still wait."""
    at = item.get("woken_block_at")
    return at is not None and -_SKEW_SECONDS <= now - at < HOLD_SECONDS
