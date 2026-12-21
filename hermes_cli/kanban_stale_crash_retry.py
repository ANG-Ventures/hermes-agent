"""A crash retry on a step the operator already recorded done is stale (t_3846fcfa).

2026-12-21, t_0100952f (board default): the operator finished item 7 by hand and wrote "Item 7 DONE" (comment
691029, 04:45 PT), then unblocked the card. The worker spawned on it crashed (an unknown provider), and every
crash put the card back in ``ready``: three more workers were spawned on the finished step (runs 122830, 122833,
122842), and while one ran, ``kanban assign`` refused (``cannot reassign: currently running``).

``stale_step`` reads the board: the card's newest ENDED run is a crash (``crashed`` / ``reclaimed``) and an
operator comment posted since the card's last real handback (the newest ended run that was not a crash) carries a
completion marker (``DONE`` / ``CLOSED``, upper case, as a word). Then:

- the dispatcher does not claim the card; it parks it ``blocked`` (needs_input) naming the comment, once per
  marker (``stale_crash_retry_parked`` latches it: an operator unblock after the park re-queues normally);
- ``assign`` on a card running such a retry reclaims that run first instead of refusing.
"""

from __future__ import annotations

import re
from typing import Optional

CRASH_OUTCOMES = ("crashed", "reclaimed")
MARKER = re.compile(r"\b(DONE|CLOSED)\b")
PARKED_EVENT = "stale_crash_retry_parked"


def stale_step(conn, task_id: str) -> Optional[dict]:
    """``{comment_id, author, marker, crashed_run}`` when the next run would retry a step the operator recorded
    done, else None. Reads ended runs only, so a running retry is judged by the runs before it."""
    from hermes_cli.kanban_db import OPERATOR_PROFILES

    runs = conn.execute(
        "SELECT id, outcome, ended_at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY id DESC", (task_id,)).fetchall()
    if not runs or runs[0][1] not in CRASH_OUTCOMES:
        return None
    anchor = next((int(r[2] or 0) for r in runs if r[1] not in CRASH_OUTCOMES), 0)
    parked = conn.execute(
        "SELECT MAX(created_at) FROM task_events WHERE task_id = ? AND kind = ?",
        (task_id, PARKED_EVENT)).fetchone()[0]
    anchor = max(anchor, int(parked or 0))
    marks = ",".join("?" * len(OPERATOR_PROFILES))
    for cid, author, body in conn.execute(
            f"SELECT id, author, body FROM task_comments WHERE task_id = ? AND created_at > ? "
            f"AND author IN ({marks}) ORDER BY id DESC", (task_id, anchor, *sorted(OPERATOR_PROFILES))):
        m = MARKER.search(str(body or ""))
        if m:
            return {"comment_id": cid, "author": author, "marker": m.group(1), "crashed_run": runs[0][0]}
    return None


def reason(hit: dict) -> str:
    return (f"stale crash retry: run {hit['crashed_run']} crashed after operator comment {hit['comment_id']} "
            f"({hit['author']}) recorded the step {hit['marker']}; no worker spawned. Unblock to retry anyway, "
            f"or close the card.")


def park_if_stale(conn, task_id: str) -> Optional[dict]:
    """Dispatcher hook before the claim: park a stale crash retry ``blocked`` (needs_input). Returns the hit when
    parked. Fenced on ``ready`` with no claim, so it never ends a run claimed in the meantime."""
    from hermes_cli import kanban_db as _kb

    hit = stale_step(conn, task_id)
    if hit is None:
        return None
    if not _kb.block_task(conn, task_id, reason=reason(hit), kind="needs_input",
                          require_unclaimed_ready=True, loop_breaker=False):
        return None
    with _kb.write_txn(conn):
        _kb._append_event(conn, task_id, PARKED_EVENT, hit)
    return hit
