"""A finished result outlives a registry lock its unit cannot take (t_d9505bf9).

Two readers lost 81 and 43 minutes of work to one 5 s lock wait. The owner of a result keeps it in
``<registry>.undelivered/<attempt>.json`` from the first timeout on, and retries; the gateway's drain
delivers a file whose owner gave up or died. A dispatch refused by a busy lock retries here too.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from tools.delegation_store.sidecars import SIDECAR_ID_UNSAFE
from utils import atomic_json_write

logger = logging.getLogger(__name__)
T = TypeVar("T")

#: How long the owner of a finished result keeps retrying the lock (its result is in a spill file by then).
TERMINAL_BUDGET_SECONDS = 300.0
#: How long a dispatch (and a unit reading its record) keeps retrying the lock before it is refused.
DISPATCH_BUDGET_SECONDS = 60.0


class ResultSpilled(TimeoutError):
    """The registry lock never came free; the finished result is in the file this message names."""


#: Attempts whose result THIS process is still retrying to write: their spill files are not up for pickup.
_writers: set[str] = set()


def spill_path(registry: Path, attempt_id: str) -> Path:
    """``<registry>.undelivered/<attempt>.json``: a finished result its unit could not write yet."""
    safe = SIDECAR_ID_UNSAFE.sub("_", attempt_id).replace(":", "_")
    return registry.with_name(f"{registry.name}.undelivered") / f"{safe}.json"


def read_spill(spill: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(spill.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("async_delegation_spill_unreadable path=%s", spill, exc_info=True)
        return None
    return data if isinstance(data, dict) and isinstance(data.get("result"), dict) else None


def spilled_results(registry: Path) -> list[dict[str, Any]]:
    """Every spilled result no thread of this process is still retrying. No lock; empty in steady state."""
    found = [read_spill(path) for path in sorted(spill_path(registry, "_").parent.glob("*.json"))]
    return [data for data in found if data is not None and data.get("attempt_id") not in _writers]


def _keep(spill: Path, content: dict[str, Any]) -> bool:
    try:
        spill.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_json_write(spill, content, mode=0o600, fsync_dir=True)
    except OSError:
        logger.error("async_delegation_spill_failed path=%s", spill, exc_info=True)
        return False
    return True


def write_or_spill(write: Callable[[float], T], spill: Path, content: dict[str, Any], *,
                   lock_timeout: float, budget: float) -> T:
    """``write(timeout)``, retried on a lock timeout until ``budget`` seconds are spent.

    ``content`` (the redacted result) is in ``spill`` from the first timeout until the write lands. Raises
    ``ResultSpilled`` when it never does. ``budget`` 0: one attempt, no spill, for a caller that comes back."""
    attempt_id, deadline = content["attempt_id"], time.monotonic() + budget
    timeout, kept = lock_timeout, False
    try:
        while True:
            try:
                out = write(timeout)
                spill.unlink(missing_ok=True)
                return out
            except TimeoutError as exc:
                if budget <= 0:
                    raise
                _writers.add(attempt_id)
                kept = kept or _keep(spill, content)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not kept:
                        raise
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
