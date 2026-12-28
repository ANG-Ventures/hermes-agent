"""How long a kanban run has been silent, counted from the run's own activity."""
from __future__ import annotations

from typing import Optional

from utils import env_var_enabled


def run_heartbeat_stale(
    heartbeat_at: Optional[int], run_started_at: Optional[int], now: int, max_stale_seconds: int,
) -> bool:
    """True when the card's CURRENT run has been silent for more than ``max_stale_seconds``.

    ``tasks.last_heartbeat_at`` survives a requeue, so a new run inherits its predecessor's beat:
    silence counts from the later of that beat and the run's own start (2026-12-26: three healthy
    workers were killed 17-18 min into their runs on an earlier run's beat, t_e5629cbe). A card with
    no beat on record is never stale here. ``HERMES_KANBAN_RECLAIM_CARD_HEARTBEAT=1`` restores the
    card-only comparison.
    """
    if heartbeat_at is None:
        return False
    active_at = heartbeat_at
    if run_started_at is not None and not env_var_enabled("HERMES_KANBAN_RECLAIM_CARD_HEARTBEAT"):
        active_at = max(active_at, run_started_at)
    return now - active_at > max_stale_seconds
