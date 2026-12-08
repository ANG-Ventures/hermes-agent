"""Retention for the mem0 capture queue: delete old done turn rows of this profile's target.

The capture queue (capture_queue.py) is a work queue. A turn row is useful while it is pending,
inflight or dead; once it is done, its turn has been extracted into mem0 and the raw text also
lives in the session store (state.db / LCM: 227 of 228 sampled deletable rows found there,
card t_e8a0cfb8). Nothing in the plugin or the fleet scripts reads a done row's payload, and the
liveness check only reads the newest done row. Without retention the file grows ~50k rows / month.

Policy (default OFF, mem0.json ``capture_retention``):
    {"enabled": true, "keep_days": 14, "max_rows_per_run": 5000}

One run (always on a background thread; the turn path does no retention I/O):
  1. select at most max_rows_per_run rows with kind='turn', status='done', target = THIS
     profile's target (the mem0 host it writes to) and updated_at older than keep_days, reading
     each row's updated_at
  2. delete them in batches, each row only if it is still a done turn row of this target with the
     updated_at read in step 1

Never deleted: conclude rows, pending/inflight/dead rows, rows of another target, and rows with an
empty target (legacy rows queued before targets were recorded). A profile with no target (a
hostless cloud profile) runs no retention at all. A keep_days or max_rows_per_run that is not a
number (a bool included), or is out of range, refuses the policy (logged, counted) on every entry
point, including a direct call. No archive is written: the session store holds the text.

Standard library only, so the CLI also runs from a copy of this file:

    python3 capture_retention.py --db <queue.db> --target <mem0 host> [--keep-days 14]
        [--max-rows 5000] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import sys
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_KEEP_DAYS = 14
DEFAULT_MAX_ROWS = 5000
MIN_KEEP_DAYS = 1.0
DELETE_BATCH = 500

# Policies / calls refused for an invalid value since process start (each also logged).
POLICY_REFUSALS = 0


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


def _refuse(why: str) -> None:
    global POLICY_REFUSALS
    POLICY_REFUSALS += 1
    logger.warning("mem0 capture retention: %s; retention off (refusal %d)", why, POLICY_REFUSALS)


def check_keep_days(v: Any) -> float:
    """keep_days as a float, or ValueError. A bool, a string or any other non-number is refused
    (True must never mean one day); so are NaN, inf and anything below MIN_KEEP_DAYS."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"keep_days={v!r} is not a number")
    f = float(v)
    if not (math.isfinite(f) and f >= MIN_KEEP_DAYS):
        raise ValueError(f"keep_days={v!r} is out of range (finite, >= {MIN_KEEP_DAYS})")
    return f


def check_max_rows(v: Any) -> int:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ValueError(f"max_rows_per_run={v!r} is not a whole number >= 1")
    return v


def check_target(target: Any) -> str:
    """Retention only ever deletes rows of one named target. An empty target is the legacy
    marker for rows with no known destination, so it is refused, never swept."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"target={target!r} is empty; retention deletes only a named target's rows")
    return target


def resolve_policy(cfg: Any) -> Optional[Dict[str, Any]]:
    """mem0.json ``capture_retention`` block -> policy dict, or None when retention is off or the
    block is invalid (refusal counted and logged; a bad value is never clamped). Pure."""
    if not isinstance(cfg, dict) or not _truthy(cfg.get("enabled", False)):
        return None
    try:
        return {"keep_days": check_keep_days(cfg.get("keep_days", DEFAULT_KEEP_DAYS)),
                "max_rows": check_max_rows(cfg.get("max_rows_per_run", DEFAULT_MAX_ROWS))}
    except ValueError as e:
        _refuse(str(e))
        return None


def _counts(conn: sqlite3.Connection, target: str) -> Dict[str, int]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM capture_queue WHERE kind='turn' AND target=? "
        "GROUP BY status", (target,))}


def run_retention(db_path: str, *, keep_days: Any, target: Any, max_rows: Any = DEFAULT_MAX_ROWS,
                  now: Optional[float] = None, dry_run: bool = False) -> Dict[str, Any]:
    """One capped delete pass over the old done turn rows of ``target``. Returns a summary dict.
    Raises ValueError (and counts a refusal) on an invalid keep_days / max_rows / target before
    the database is opened."""
    try:
        keep_days = check_keep_days(keep_days)
        max_rows = check_max_rows(max_rows)
        target = check_target(target)
    except ValueError as e:
        _refuse(str(e))
        raise
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400.0
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        before = _counts(conn, target)
        rows = conn.execute(
            "SELECT idem_key, updated_at FROM capture_queue WHERE kind='turn' AND status='done' "
            "AND target=? AND updated_at<? LIMIT ?", (target, cutoff, max_rows)).fetchall()
        summary: Dict[str, Any] = {
            "at": now, "db": db_path, "target": target, "keep_days": keep_days,
            "cutoff": cutoff, "max_rows": max_rows, "before": before, "selected": len(rows),
            "deleted": 0, "more": len(rows) >= max_rows, "dry_run": dry_run}
        if dry_run or not rows:
            summary["after"] = before
            return summary
        deleted = 0
        for i in range(0, len(rows), DELETE_BATCH):
            conn.execute("BEGIN IMMEDIATE")
            try:
                for key, updated_at in rows[i:i + DELETE_BATCH]:
                    deleted += conn.execute(
                        "DELETE FROM capture_queue WHERE idem_key=? AND kind='turn' "
                        "AND status='done' AND target=? AND updated_at=?",
                        (key, target, updated_at)).rowcount
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        summary["deleted"] = deleted
        summary["after"] = _counts(conn, target)
        return summary
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--target", required=True,
                    help="the mem0 host whose done turn rows to prune (non-empty)")
    ap.add_argument("--keep-days", type=float, default=DEFAULT_KEEP_DAYS)
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    ap.add_argument("--dry-run", action="store_true", help="count only; delete nothing")
    a = ap.parse_args(argv)
    try:
        s = run_retention(a.db, keep_days=a.keep_days, target=a.target, max_rows=a.max_rows,
                          dry_run=a.dry_run)
    except ValueError as e:
        print(json.dumps({"error": str(e)}))
        return 2
    print(json.dumps(s, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
