"""Did a card's work land (ontology D2; ``records.landing``). Stub: slice L1 fills it in.

Computed, never stored: from D1's ``card_prs`` rows with role ``implements`` and D5's deployment row.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

CLOSE_KINDS = ("completed", "superseded", "duplicate", "external", "abandoned", "not_needed")
LANDINGS = ("not_expected", "pending", "merged", "live", "abandoned", "unknown")


def card_landing(conn: sqlite3.Connection, task_id: str) -> str:
    """``unknown`` until slice L1: the answer that releases nothing."""
    return "unknown"


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """Stub (slice L1): set ``tasks.close_kind`` when the card closes."""
