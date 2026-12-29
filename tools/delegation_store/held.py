"""Finished results that the registry cannot take until a person repairs it: kept, counted, and said aloud.

A registry that cannot be read refuses every write. A result that arrives then stays in its spill file (``spill.py``).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Sequence

from tools import async_delegation_store as store
from tools.delegation_store import units
from tools.delegation_store.records import RegistryError
from tools.delegation_store.spill import read_spill, refusal, spill_path

logger = logging.getLogger("agent.subagents.background")

#: The gateway tries again every 5 s; the error line comes back this often while results are held.
REPEAT_SECONDS = 600.0
#: {registry: (when the line was written, the results that need the database then)}
_reported: dict[str, tuple[float, list[str]]] = {}


def _needs_database(registry: Path, spill: Path) -> bool:
    """Whether only the database can deliver this result, as far as can be told. Asks the file on disk."""
    spilled = read_spill(spill)
    if spilled is None:
        return True
    try:
        if "lost_unit" not in spilled and store.remember_record(registry, spill, spilled) is False:
            return True
        in_file = units.file_registry(registry, store._ROW_RULES)
        if in_file is None or "lost_unit" not in spilled:
            return False
        # A JSON file is imported when the database is gone. It may have the unit damaged or at an earlier attempt, and
        # then refuse the result.
        row_attempt = (spilled["lost_unit"]["record"].get("attempt") or {}).get("attempt_id")
        return (refusal(in_file, registry, spilled) in ("invalid_record", "superseded")
                and row_attempt == spilled["attempt_id"])
    except (OSError, RegistryError):
        logger.debug("no record for %s", spill, exc_info=True)
        return True


def report(registry: Path, kept: Sequence[tuple[Path, dict[str, Any], RegistryError]]) -> None:
    """These results (spill file, its content, why) stay where they are until somebody repairs the registry."""
    bound = [spill.name for spill, _, _ in kept if _needs_database(registry, spill)]
    last = _reported.get(str(registry))
    if last is None or time.monotonic() - last[0] >= REPEAT_SECONDS or last[1] != bound:
        _reported[str(registry)] = time.monotonic(), bound
        logger.error("async_delegation_results_held count=%d need_database=%d dir=%s: the registry refused them: %s%s",
                     len(kept), len(bound), kept[0][0].parent, kept[0][2],
                     f". Do not move {units.db_path(registry).name} away before need_database=0: "
                     f"only it has the units of {bound[:5]}" if bound else "")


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
