"""Which record of a unit to go on with when its row and the JSON file differ, and what that needs to know of a record."""
from __future__ import annotations

import copy
import time
from typing import Any

TERMINAL_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Lifecycle breadcrumb trail cap per record (oldest entries dropped first).
MAX_LIFECYCLE_EVENTS = 50


def append_lifecycle_event(
    record: dict[str, Any],
    event: str,
    detail: str = "",
    *,
    now: float | None = None,
) -> None:
    """Append a breadcrumb to the record's additive ``lifecycle`` trail.

    Purely observational (Phase-0 cancel forensics): older readers ignore the
    key, and records written before the upgrade simply have no trail.
    """
    try:
        trail = record.setdefault("lifecycle", [])
        if not isinstance(trail, list):  # defensive against hand-edited state
            return
        entry: dict[str, Any] = {"event": str(event), "ts": now if now is not None else time.time()}
        if detail:
            entry["detail"] = str(detail)[:240]
        trail.append(entry)
        if len(trail) > MAX_LIFECYCLE_EVENTS:
            del trail[: len(trail) - MAX_LIFECYCLE_EVENTS]
    except Exception:  # pragma: no cover - forensics must never break a write
        pass


_TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})
#: A unit that may have finished while the rows did not follow the JSON file: not run again, takes a result.
SET_ASIDE = "set_aside"


def _terminal_pending(record: dict[str, Any]) -> bool:
    return any(
        event.get("state") in {"pending", "admitted"}
        for event in record.get("outbox", [])
        if isinstance(event, dict)
    )


def choose(row: dict[str, Any], in_file: Any) -> dict[str, Any] | None:
    """The record to go on with when the JSON file, an older copy or one started anew, is not newer than the rows.

    The row's, unless only the file's copy has the unit's end. A unit the file lacks comes back unless it was settled;
    one unchanged for the retention time may have finished since, and comes back as ``SET_ASIDE``."""
    state, pending = row.get("state"), _terminal_pending(row)
    if isinstance(in_file, dict):
        ended = state not in _TERMINAL_STATES and in_file.get("state") in _TERMINAL_STATES
        return in_file if ended and _attempt(in_file, "generation", 0) >= _attempt(row, "generation", 0) else row
    if state in _TERMINAL_STATES:
        return row if pending else None
    unchanged = time.time() - float(row.get("updated_at") or row.get("created_at") or 0.0)
    if state == SET_ASIDE or unchanged < TERMINAL_RETENTION_SECONDS:
        return row
    return _set_aside(row, f"unchanged_days={unchanged / 86400:.1f}")


def rescue(row: dict[str, Any], damaged: Any) -> dict[str, Any]:
    """The row's record, when the JSON file is as new but has only a damaged one. An unfinished unit may have ended there
    since: ``SET_ASIDE``, unless the damaged record still reads as the same unfinished attempt."""
    same = (isinstance(damaged, dict) and damaged.get("state") == row["state"]
            and _attempt(damaged, "attempt_id") == _attempt(row, "attempt_id"))
    return row if same or row["state"] in _TERMINAL_STATES else _set_aside(row, "damaged in the JSON file")


def _set_aside(row: dict[str, Any], why: str) -> dict[str, Any]:
    was, row = row.get("state"), {**copy.deepcopy(row), "state": SET_ASIDE}
    append_lifecycle_event(row, SET_ASIDE, f"was={was} {why}")
    return row


def _attempt(record: dict[str, Any], key: str, default: Any = None) -> Any:
    attempt = record.get("attempt")
    return (attempt.get(key) if isinstance(attempt, dict) else None) or default
