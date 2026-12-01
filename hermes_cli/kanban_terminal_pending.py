"""A review card that is approved at its PR head and has a land in flight is TERMINAL-PENDING (t_26ebe71a).

Apollo, 2026-10-13 07:5x / 08:1x: a review claim has a fixed 15-min lease and no legal way to extend it from
outside the claiming session (``heartbeat_claim`` requires ``status='running'`` AND the caller's own lock). On a
slow-CI morning every approved card outlived its lease; the TTL sweep scored each expiry as a worker failure
(``gave_up``: failures 2-3 vs effective_limit 2, ``retry_status=review``) and the owner got ``stuck`` and
``gave_up`` wakes for cards that were finished. Seven cards that morning.

The rule here: a card whose newest ``review_coverage`` record is an APPROVE naming a PR head, with an OPEN land
intent for that card at that same head, is waiting for the lander, not for a reviewer. Then

* :func:`extend_claim` keeps its review claim alive (``release_stale_claims`` extends instead of reclaiming);
* the owner wake and the notifier write a ``notify_suppressed`` receipt with :data:`REASON` instead of a
  ``stuck`` / ``gave_up`` turn.

2026-12-01 (t_94cefba1, retired-lander plan row A2): the three land-intent sources this module read
(``var/land-requests``, ``var/land-watch`` pins, ``state/apollo-land-queue``) lost their writers with the retired
lander, and their readers are deleted. :func:`land_intent` has no source left and returns None, so no card is
terminal-pending until a live lander writes an intent this module can read.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Optional

REASON = "terminal-pending"
# The owner wake's receipt for a pid-less review claim whose lease ran out (no worker existed to be stuck).
REASON_LEASE_LAPSE = "review-lease-lapse"
_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")
# A ``running`` row that is an operator review lease this module EXTENDED for the lander: no worker process, the
# current run carries a ``claim_extended`` with reason ``terminal_pending``. Board, host and per-profile worker
# budgets AND this onto ``status = 'running'``, so the lease keeps review ownership but no worker slot
# (Prism 5207920d8aa5). CASE: json_extract only on valid JSON, so a legacy malformed payload cannot raise.
NOT_EXTENDED_LEASE_SQL = (
    "NOT (tasks.worker_pid IS NULL AND EXISTS (SELECT 1 FROM task_events e WHERE e.run_id = tasks.current_run_id "
    "AND e.task_id = tasks.id AND e.kind = 'claim_extended' AND CASE WHEN json_valid(e.payload) "
    "THEN json_extract(e.payload, '$.reason') END = 'terminal_pending'))"
)


def approve_head(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The PR head of the card's newest ``review_coverage`` record when that record is an APPROVE, else None.

    The NEWEST record decides: an APPROVE followed by a send-back is not an approval any more. An operator
    send-back (``request_changes(operator=...)``) writes no coverage record, only a ``changes_requested`` event,
    so any non-machine ``changes_requested`` at or after the APPROVE withdraws it too (Prism 43b2117caf62) until
    a newer APPROVE supersedes it. A machine send-back never holds a landing (t_86ca5b3d), so it does not."""
    from hermes_cli import kanban_db as kb

    record, approved_at = None, None
    for body, created_at in conn.execute(
        "SELECT body, created_at FROM task_comments WHERE task_id = ? AND body LIKE '%review_coverage:%' "
        "ORDER BY id DESC LIMIT 20", (task_id,),
    ).fetchall():
        # Plain tuples -> dicts: a read-only board connection carries no row factory.
        record, _err = kb._latest_review_coverage([{"body": body or ""}])  # noqa: SLF001 -- the one parser
        if isinstance(record, dict):
            approved_at = created_at
            break
    if not isinstance(record, dict) or str(record.get("verdict") or "").upper() != "APPROVE":
        return None
    head = str(record.get("head_sha") or "").strip().lower()
    if not _HEX_RE.match(head):
        return None
    withdrawn = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'changes_requested' AND created_at >= ? "
        "AND COALESCE(CASE WHEN json_valid(payload) THEN json_extract(payload, '$.operator_kind') END, '') "
        "!= 'machine' LIMIT 1", (task_id, int(approved_at or 0)),
    ).fetchone()
    return None if withdrawn else head


def land_intent(task_id: str, head: str) -> Optional[dict]:
    """The open land intent for ``task_id`` at ``head``, or None. No intent source exists since the retired lander
    (t_94cefba1), so this is always None."""
    return None


def terminal_pending(conn: sqlite3.Connection, task_id: str) -> Optional[dict]:
    """``{"approve_head", "land"}`` when the card is approved at a head with a land in flight there, else None.
    Never raises: an unreadable board or tree is NOT terminal-pending."""
    try:
        head = approve_head(conn, task_id)
        if head is None:
            return None
        land = land_intent(task_id, head)
    except Exception:
        return None
    return {"approve_head": head, "land": land} if land else None


def extend_claim(conn: sqlite3.Connection, row: sqlite3.Row, now: int, pending: dict) -> bool:
    """Extend an EXPIRED review claim of a terminal-pending card by one claim TTL (``claim_extended``,
    reason ``terminal_pending``). CAS on the expired lock and run, as ``_extend_live_stale_claim``."""
    from hermes_cli import kanban_db as kb

    new_expires = now + kb._resolve_claim_ttl_seconds()  # noqa: SLF001
    until = (pending.get("land") or {}).get("until")
    if until:
        new_expires = max(now + 60, min(new_expires, int(until)))
    with kb.write_txn(conn):
        cur = conn.execute(
            "UPDATE tasks SET claim_expires = ? WHERE id = ? AND status = 'running' AND claim_lock IS ? "
            "AND claim_expires IS NOT NULL AND claim_expires < ? AND current_run_id IS ?",
            (new_expires, row["id"], row["claim_lock"], now, row["current_run_id"]),
        )
        if cur.rowcount != 1:
            return False
        run_id = kb._extend_run_claim(conn, row["id"], new_expires)  # noqa: SLF001
        kb._append_event(  # noqa: SLF001
            conn, row["id"], "claim_extended",
            {"reason": "terminal_pending", "claim_lock": row["claim_lock"],
             "claim_expires_was": int(row["claim_expires"]), "claim_expires_now": new_expires,
             "approve_head": pending.get("approve_head"), "land": pending.get("land")},
            run_id=run_id,
        )
    return True
