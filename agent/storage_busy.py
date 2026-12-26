"""Turns lost to a busy session database: what the agent remembers about the refused write, and the daily count.

The count is ``<hermes home>/state/session-db-busy/YYYY-MM-DD.jsonl``, one line per turn that ended on
``session_persistence_failed:locked`` (a turn that is then retried in place counts too), kept 30 days: the logs
rotate in less than a day under load, so no rate could be given for the week before 2026-12-26.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from persistence.core.errors import LockWait
from storage_errors import classify_persistence_error

logger = logging.getLogger(__name__)

KEEP_DAYS = 30


def note_persistence_error(agent: Any, exc: BaseException) -> str:
    """Record on *agent* why its transcript write failed: the classified cause, and the refused write and its
    holder when the store was locked. Returns the cause."""
    cause = classify_persistence_error(exc)
    set_persistence_error(agent, cause, getattr(exc, "lock_wait", None))
    return cause


def set_persistence_error(agent: Any, cause: Optional[str], lock_wait: Optional[LockWait] = None) -> None:
    agent._last_persistence_error_cause = cause
    agent._last_lock_wait = lock_wait


def last_lock_wait(agent: Any) -> Optional[LockWait]:
    wait = getattr(agent, "_last_lock_wait", None)
    return wait if isinstance(wait, LockWait) else None


def ledger_dir() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "state" / "session-db-busy"


def _surface(agent: Any) -> str:
    from agent.kanban_turn_recovery import kanban_task_id
    platform = str(getattr(agent, "platform", None) or "cli")
    return "kanban" if platform == "cli" and kanban_task_id() else platform


def count_busy_turn(agent: Any) -> None:
    """Append this failed turn to today's file. Never raises: a count must not cost the turn its reply."""
    try:
        from agent.redact import redact_sensitive_text
        from hermes_time import now
        wait = last_lock_wait(agent)
        at = now()
        line = json.dumps({
            "at": at.isoformat(timespec="seconds"), "surface": _surface(agent),
            "session_id": str(getattr(agent, "session_id", None) or ""),
            "write": wait.write if wait else "unknown", "waited_s": round(wait.waited_s, 1) if wait else None,
            "holder": redact_sensitive_text(wait.holder) if wait else "unknown",
        }, ensure_ascii=False) + "\n"
        folder = ledger_dir()
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / f"{at.date().isoformat()}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))  # one O_APPEND write: other processes' lines never interleave
        finally:
            os.close(fd)
        _prune(folder, at.date())
    except Exception:
        logger.warning("session database busy: this failed turn was not counted", exc_info=True)


def _prune(folder: Path, today: date) -> None:
    oldest = today - timedelta(days=KEEP_DAYS - 1)
    for path in folder.glob("*.jsonl"):
        try:
            expired = date.fromisoformat(path.stem) < oldest
        except ValueError:  # not one of ours
            continue
        if expired:
            path.unlink(missing_ok=True)
