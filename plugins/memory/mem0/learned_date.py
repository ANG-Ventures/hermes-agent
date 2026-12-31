"""The day a recalled fact was learned (README "When a fact was learned"); ``show_learned_date``, default off."""

from __future__ import annotations

from typing import Any

from . import owner_rule, source_message
from .config_schema import _truthy
from .temporal_parse import local_date


def field(row: Any, config: Any, tz: str) -> dict:
    """What a memory_search result adds: {} when switched off, or when the store gave no date."""
    day = local_date(row.get("created_at"), tz) if _truthy((config or {}).get("show_learned_date", False)) else ""
    return {"learned": day} if day else {}


def lines(rows: Any, config: Any, tz: str) -> list[str]:
    """The recalled rows as the automatic recall shows them."""
    rows = [r for r in rows or [] if r.get("memory")]
    shown = [owner_rule.line(r, config) for r in rows]
    if not any(_truthy((config or {}).get(key, False)) for key in ("show_learned_date", "show_source_message")):
        return shown
    # One line per text, with its latest day and that row's message: memory_context drops only repeats of a whole line.
    latest: dict[str, tuple[str, str]] = {}
    for text, row in zip(shown, rows):
        text, day = text.rstrip(), field(row, config, tz).get("learned", "")
        if text not in latest or day > latest[text][0]:
            latest[text] = day, source_message.suffix(row, config)
    return [(f"(learned {day}) {text}" if day else text) + source for text, (day, source) in latest.items()]
