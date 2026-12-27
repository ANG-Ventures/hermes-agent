"""A card is done only when every follow-up in its handback has a card or a reason (t_f103998e).

The rule, its cutoff and its text live in hermes-home ``scripts/lib/close_receipts.py`` (the review-card closers ask it
too). ``complete_task`` calls :func:`handback` for a worker's own handoff, before it goes to ``done`` or to review with
an open PR, and :func:`close` for anyone else's completion of a card that would be done now.

Switch: ``close_followups`` in ``<hermes root>/config/landing-policy.json``, on only at ``"on"``. Not asked: superseded
and external closes, a claimed reviewer run, and the delegations board (its units report to the session that started
them). Fail-open: a script that is absent, slow or broken never holds a card.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from agent import shell_hook_spawner
from hermes_cli.kanban_delegations_board import conn_is_delegations
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)
BLOCKED = "completion_blocked_close_receipts"
TIMEOUT_S = 30.0   # one local board read


class CloseReceiptsError(ValueError):
    """``complete_task`` refused. Nothing is mutated except the audit event."""

    def __init__(self, task_id: str, text: str):
        super().__init__(f"{text}\n{task_id} is not closed (no state change).")


def _script(root: Path) -> Optional[Path]:
    try:
        policy = json.loads((root / "config" / "landing-policy.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(policy, dict) or policy.get("close_followups") != "on":
        return None
    script = root / "scripts" / "lib" / "close_receipts.py"
    if script.is_file():
        return script
    logger.warning("follow-ups not checked: close_followups is on and %s is missing", script)
    return None


def handback(conn: sqlite3.Connection, task_id: str, summary: Optional[str], result: Optional[str]) -> None:
    """A worker's own handoff, refused while his run can still answer."""
    _require(conn, task_id, "\n\n".join(t for t in (summary, result) if t))


def close(conn: sqlite3.Connection, task_id: str, *, skip: Any) -> None:
    """Anyone else's completion, judged by the last stored handback. ``skip``: a run's own close, asked already, or a
    superseded or external one."""
    if not skip:
        _require(conn, task_id, None)


def _require(conn: sqlite3.Connection, task_id: str, text: Optional[str]) -> None:
    root = get_default_hermes_root()
    script = _script(root)
    if script is None or conn_is_delegations(conn):
        return
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    env = {k: v for k, v in os.environ.items() if k != "HERMES_KANBAN_DB"}
    env["HERMES_HOME"] = str(root)   # a gateway's or worker's own home is a profile; the board is not there
    argv = [sys.executable, str(script), "check", "--db", db, "--card", task_id]
    try:
        with tempfile.TemporaryDirectory(prefix="close-receipts-") as tmp:
            if text is not None:
                file = Path(tmp) / "handback.txt"
                file.write_text(text, encoding="utf-8")
                argv += ["--handback-file", str(file)]
            proc = shell_hook_spawner.run(argv, TIMEOUT_S, env)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        logger.warning("follow-ups of %s not checked: %s: %s", task_id, type(exc).__name__, exc)
        return
    why = (proc.stdout or "").strip()
    if proc.returncode == 1 and why:   # a traceback also ends with 1, and prints nothing here
        from hermes_cli import kanban_db as kb
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, BLOCKED, {"lines": why.splitlines()[0]})
        raise CloseReceiptsError(task_id, why)
    if proc.returncode:
        logger.warning("follow-ups of %s not checked: rc %s %s", task_id, proc.returncode, (proc.stderr or "")[-300:])
