"""Finished results that the registry cannot take until a person repairs it: kept, counted, and said aloud.

With ``records.delegation_units: on`` a registry that cannot be read refuses every write, and with any switch a result
whose unit only a damaged database can know has nowhere to go. Such a result stays in its spill file (``spill.py``).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Sequence

from tools import async_delegation_store as store
from tools.delegation_store import units
from tools.delegation_store.records import RegistryError
from tools.delegation_store.spill import keep, spill_path

logger = logging.getLogger("agent.subagents.background")

#: The gateway tries again every 5 s; the error line comes back this often while results are held.
REPEAT_SECONDS = 600.0
_reported: dict[str, float] = {}


def remember_record(registry: Path, spill: Path, spilled: dict[str, Any]) -> bool:
    """Put the rows' record of the unit into its spill file, so the result can be delivered whichever store is kept.
    True when it was added now. Raises ``UnitsUnavailable`` or ``TimeoutError`` while the database cannot tell."""
    if "record" in spilled:
        return False
    record = units.lost_record(registry, spilled["delegation_id"], store._ROW_RULES)
    if record is None:
        return False
    spilled["record"] = record
    keep(spill, spilled)
    return True


def report(registry: Path, kept: Sequence[tuple[Path, dict[str, Any], RegistryError]]) -> None:
    """These results (spill file, its content, why) stay where they are until somebody repairs the registry."""
    for spill, spilled, _ in kept:
        try:
            remember_record(registry, spill, spilled)
        except (OSError, RegistryError):
            logger.debug("no record for %s", spill, exc_info=True)
    last = _reported.get(str(registry))
    if last is None or time.monotonic() - last >= REPEAT_SECONDS:
        _reported[str(registry)] = time.monotonic()
        logger.error("async_delegation_results_held count=%d dir=%s: the registry refused them: %s",
                     len(kept), kept[0][0].parent, kept[0][2])


def registry_refusal(reason: str | None, registry: Path) -> dict[str, Any]:
    """The answer to a dispatch the registry refused; nothing of it started. With ``registry_error`` the turn also learns
    why, and how many finished results wait for the same repair."""
    error = "Durable async delegation registry unavailable; no children started."
    if reason == "registry_error":
        try:
            with store.locked_registry(path=registry, write=False, snapshot=True):
                pass  # it answers: the fault was the call's own, or has passed
        except (OSError, RegistryError) as exc:
            error += f" Reason: {exc}."
            folder = spill_path(registry, "_").parent
            if count := len(list(folder.glob("*.json"))):
                error += (f" {count} finished background result(s) are held in {folder} and reach their sessions only "
                          "after the repair. Tell the user.")
    return {"status": "rejected", "reason": reason, "error": error}
