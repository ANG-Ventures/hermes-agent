"""A finished result outlives a registry lock its unit cannot take (t_d9505bf9).

Two readers lost 81 and 43 minutes of work to one 5 s lock wait. The owner of a result keeps it in
``<registry>.undelivered/<attempt>.json`` until the registry has it, and retries; the gateway's drain
delivers a file whose owner gave up or died. The file is deleted only once the registry holds its result;
one the registry refuses for good moves to ``unclaimed/<attempt>.<reason>.json`` and is pruned after
``UNCLAIMED_KEEP_SECONDS``. A dispatch refused by a busy lock retries here too.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from tools.delegation_store.sidecars import SIDECAR_ID_UNSAFE
from tools.delegation_store.records import RegistryError
from tools.delegation_store.units import Rules, full_record, lost_unit, mode
from utils import atomic_json_write

logger = logging.getLogger(__name__)
T = TypeVar("T")

#: How long the owner of a finished result keeps retrying the lock (its result is in a spill file by then).
TERMINAL_BUDGET_SECONDS = 300.0
#: How long a dispatch (and a unit reading its record) keeps retrying the lock before it is refused.
DISPATCH_BUDGET_SECONDS = 60.0
#: How long a unit runner leaves its finished result to the gateway's 5 s drain before it writes the registry
#: itself. Runners may be at nice 19 with a QoS clamp: rewriting the file there held the lock 18 s at the median
#: and 68 s at worst (2026-12-25), against 1.2 s for the same work in the gateway (t_c72cb596).
HANDOFF_SECONDS = 30.0
#: The drain's loop touches the registry's ``.sweep`` marker every 60 s: older than this, no gateway drains.
DRAIN_ALIVE_SECONDS = 150.0
#: How long a result the registry refused stays on disk, counted from the refusal.
UNCLAIMED_KEEP_SECONDS = 14 * 24 * 60 * 60.0
#: How long the ``.tmp`` of a spill write that was killed half way stays; a live write takes far less.
TMP_KEEP_SECONDS = 24 * 60 * 60.0


class ResultSpilled(TimeoutError):
    """The registry could not be written; the finished result is in the file this message names."""


#: Attempts whose result THIS process is still retrying to write: their spill files are not up for pickup.
_writers: set[str] = set()


def spill_path(registry: Path, attempt_id: str) -> Path:
    """``<registry>.undelivered/<attempt>.json``: a finished result its unit could not write yet."""
    safe = SIDECAR_ID_UNSAFE.sub("_", attempt_id).replace(":", "_")
    return registry.with_name(f"{registry.name}.undelivered") / f"{safe}.json"


def _parse(raw: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        return None
    ok = (isinstance(data, dict) and isinstance(data.get("result"), dict) and "status" in data
          and isinstance(data.get("delegation_id"), str) and isinstance(data.get("attempt_id"), str))
    return data if ok else None


def read_spill(spill: Path) -> dict[str, Any] | None:
    try:
        return _parse(spill.read_bytes())
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("async_delegation_spill_unreadable path=%s", spill, exc_info=True)
        return None


def spilled_results(registry: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Every spilled result no thread of this process is still retrying. No lock; empty in steady state."""
    found = []
    for spill in sorted(spill_path(registry, "_").parent.glob("*.json")):
        try:
            data = _parse(spill.read_bytes())
        except OSError:
            continue  # delivered meanwhile, or unreadable right now: the next tick looks again
        if data is None:
            set_aside(spill, "unreadable")
        elif data["attempt_id"] not in _writers:
            found.append((spill, data))
    return found


def refusal(registry: dict[str, Any], path: Path, spilled: dict[str, Any]) -> str | None:
    """Why the registry took no result from ``spilled``; None when it already holds that very result."""
    if spilled["delegation_id"] in registry.get("_invalid_record_ids", []):
        return "invalid_record"
    record = registry["records"].get(spilled["delegation_id"])
    if not isinstance(record, dict):
        return "unknown_record"
    if (record.get("attempt") or {}).get("attempt_id") != spilled["attempt_id"]:
        return "superseded"
    terminal = (full_record(path, record) or record).get("terminal") or {}
    return None if terminal.get("result") == spilled["result"] else f"already_{record.get('state')}"


def set_aside(spill: Path, reason: str) -> None:
    """Move a result the registry refused for good to ``unclaimed/``; the one log line names where it is."""
    folder = spill.parent / "unclaimed"
    target, n = folder / f"{spill.stem}.{reason}.json", 1
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        while target.exists():
            target, n = folder / f"{spill.stem}.{reason}.{n}.json", n + 1
        os.utime(spill)  # the keep time runs from here
        os.replace(spill, target)
    except FileNotFoundError:
        return  # another process delivered or moved it
    except OSError:
        logger.error("async_delegation_result_unclaimed_move_failed reason=%s path=%s", reason, spill, exc_info=True)
        return
    logger.error("async_delegation_result_unclaimed reason=%s path=%s", reason, target)


def remove(spill: Path) -> None:
    """Delete a file whose result the registry holds. Never raises: the write is done, and its caller must deliver it."""
    try:
        spill.unlink(missing_ok=True)
    except OSError:
        logger.warning("async_delegation_spill_not_removed path=%s", spill, exc_info=True)


def prune_unclaimed(registry: Path) -> None:
    folder = spill_path(registry, "_").parent
    for files, keep_seconds in (((folder / "unclaimed").glob("*.json"), UNCLAIMED_KEEP_SECONDS),
                                (folder.glob("*.tmp"), TMP_KEEP_SECONDS)):
        for kept in files:
            with contextlib.suppress(OSError):
                if time.time() - kept.stat().st_mtime > keep_seconds:
                    kept.unlink()


def _keep(spill: Path, content: dict[str, Any]) -> bool:
    try:
        spill.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_json_write(spill, content, mode=0o600, fsync_dir=True)
    except (OSError, TypeError, ValueError):
        logger.error("async_delegation_spill_failed path=%s", spill, exc_info=True)
        return False
    return True


def remember_record(registry: Path, spill: Path, spilled: dict[str, Any], read: Callable[[], dict[str, Any]],
                    rules: Rules) -> bool | None:
    """Put the rows' record of a unit the JSON file lost into its spill file, so the result can be delivered whichever
    store is kept. ``read``: the JSON file's registry. None when there is no such record; else ``spilled`` has it now, and
    False means that the file on disk could not take it: only the database has the record then.

    With the switch ``off`` the rows are not asked: nobody writes them, so they may still call a unit running that was
    cancelled or delivered since. Raises ``UnitsUnavailable`` or ``TimeoutError`` while the database cannot tell."""
    if mode(registry) == "off":
        return None
    lost = lost_unit(registry, spilled["delegation_id"], read(), rules)
    if lost is None:
        return None
    spilled["lost_unit"] = lost
    return _keep(spill, spilled)


def _taken_by_drain(spill: Path, registry: Path) -> bool:
    """Wait up to ``HANDOFF_SECONDS`` for a live gateway's drain to deliver ``spill`` (or set it aside)."""
    try:
        if time.time() - registry.with_suffix(".sweep").stat().st_mtime > DRAIN_ALIVE_SECONDS:
            return False
    except OSError:
        return False
    deadline = time.monotonic() + HANDOFF_SECONDS
    while spill.exists():
        if time.monotonic() >= deadline:
            logger.warning("async_delegation_handoff_not_taken waited_s=%.0f path=%s", HANDOFF_SECONDS, spill)
            return False
        time.sleep(0.1)
    return True


def write_or_spill(write: Callable[[float], T], spill: Path, content: dict[str, Any], *,
                   lock_timeout: float, budget: float, prepare: Callable[[], Any],
                   on_refusal: Callable[[], Any], hand_to_drain_of: Path | None = None) -> T | None:
    """``write(timeout)``, retried on a lock timeout until ``budget`` seconds are spent.

    ``content`` (the redacted result) is in ``spill`` before anything here waits (``prepare`` may, too) and until
    the write lands; a refused write (None) leaves it there for the drain. Raises ``ResultSpilled`` when the lock
    never came free, or at once when the registry itself cannot be read or written. ``budget`` 0: one attempt,
    no spill, for a caller that comes back. ``on_refusal`` runs whenever the file stays behind: what it needs from the
    registry is put there now, before somebody repairs the registry by moving it away. ``hand_to_drain_of`` (the
    registry): a live gateway's drain gets the file first; None once it took it, and this process never touches the lock."""
    attempt_id, deadline = content["attempt_id"], time.monotonic() + budget
    timeout, kept = lock_timeout, False

    def left_behind() -> None:
        try:
            on_refusal()
        except (OSError, RegistryError):  # the drain tries again, and says so while it fails (``held.report``)
            logger.debug("no record for %s", spill, exc_info=True)

    try:
        if budget > 0:
            _writers.add(attempt_id)
            kept = _keep(spill, content)
            if kept and hand_to_drain_of is not None and _taken_by_drain(spill, hand_to_drain_of):
                return None
            prepare()
        while True:
            try:
                out = write(timeout)
                if out is not None:
                    remove(spill)
                elif kept:
                    left_behind()
                return out
            except (OSError, RuntimeError) as exc:
                remaining = deadline - time.monotonic()
                # Anything but a lock timeout (a full disk, a RegistryError) is not worth another try now.
                if budget <= 0 or remaining <= 0 or not isinstance(exc, TimeoutError):
                    if not kept:
                        raise
                    left_behind()
                    raise ResultSpilled(f"result of {attempt_id} kept in {spill}: {exc}") from exc
                logger.warning("async_delegation_terminal_retry attempt_id=%s remaining_s=%.0f: %s",
                               attempt_id, remaining, exc)
                timeout = max(0.05, min(lock_timeout, remaining))
    finally:
        _writers.discard(attempt_id)


def retry_busy_registry(register: Callable[[], T], refusal_of: Callable[[T], Any] = lambda outcome: outcome) -> T:
    """``register()``, repeated while it is refused with ``registry_busy`` and ``DISPATCH_BUDGET_SECONDS`` lasts.

    ``register`` takes the caller's own lock itself, so /stop, a finishing unit or another session's
    dispatch gets its turn between two attempts."""
    busy_until = time.monotonic() + DISPATCH_BUDGET_SECONDS
    while True:
        outcome = register()
        refusal = refusal_of(outcome)
        if refusal is None or refusal["reason"] != "registry_busy" or time.monotonic() >= busy_until:
            return outcome
        time.sleep(0.05)
