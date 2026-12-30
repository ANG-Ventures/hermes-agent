"""Finished results that the registry cannot take until a person repairs it: kept, counted, and said aloud.

With ``records.delegation_units: on`` a registry that cannot be read refuses every write, and with ``shadow`` or ``on``
a result whose unit only a damaged database can know has nowhere to go. Such a result stays in its spill file (``spill.py``).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Sequence

from tools import async_delegation_store as store
from tools.delegation_store import units
from tools.delegation_store.choose import _TERMINAL_STATES
from tools.delegation_store.records import RegistryError
from tools.delegation_store.spill import read_spill, refusal, spill_path

logger = logging.getLogger("agent.subagents.background")

#: The gateway tries again every 5 s; the error line comes back this often while results are held.
REPEAT_SECONDS = 600.0
#: {registry: (when the line was written, the results that need the database then)}
_reported: dict[str, tuple[float, list[str]]] = {}


def _needs_database(registry: Path, spill: Path) -> bool:
    """Whether only the database has the record of this result's unit, as far as can be told. Asks the file on disk."""
    if units.mode(registry) == "off":
        return False
    spilled = read_spill(spill)
    if spilled is None:
        return True
    try:
        if "lost_unit" not in spilled:
            saved = store.remember_record(registry, spill, spilled)
            if saved is not None:
                return not saved
        # A saved record counts only while the JSON file lacks the unit. The file may have it, but only damaged or at an
        # earlier attempt, and would refuse the result.
        why = refusal(store._load_json(registry, verify_content=True)[0], registry, spilled)
        return why in ("invalid_record", "superseded") and units.has_attempt(
            registry, spilled["delegation_id"], spilled["attempt_id"])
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
                     f". Do not move {units.db_path(registry).name} away and do not switch to 'off' before need_database=0: "
                     f"only it has the units of {bound[:5]}" if bound else "")


def warn_left_behind(registry: Path) -> None:
    """After ``shadow`` or ``on`` the switch is ``off``: name, once, each unfinished unit that only the rows know. Nobody
    asks the rows from here on, so its result will not be delivered."""
    if units.mode(registry) != "off" or not units.left_behind_unasked(registry):
        return
    try:
        left = units.left_behind(registry, store._load_json(registry)[0], _TERMINAL_STATES, store._ROW_RULES)
    except TimeoutError:
        return  # being written: the next tick asks again
    except (OSError, RegistryError) as exc:
        logger.warning("delegation_units_left_behind path=%s: the switch is off and the rows cannot be read; results of units "
                       "only they know go to %s: %s", registry, spill_path(registry, "_").parent / "unclaimed", exc)
        return
    for delegation_id, record in (left or {}).items():
        attempt_id = str((record.get("attempt") or {}).get("attempt_id"))
        route = record.get("route") or {}
        file = spill_path(registry, attempt_id)
        logger.warning("delegation_unit_left_behind delegation_id=%s state=%s session_key=%s: the switch is off and only the "
                       "rows know this unit; its result will not be delivered but kept for 14 days as %s", delegation_id,
                       record.get("state"), route.get("session_key"), file.parent / "unclaimed" / f"{file.stem}.unknown_record.json")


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
