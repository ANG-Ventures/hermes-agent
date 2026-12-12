"""Operator comments posted while a run is live reach that run before it hands back (t_b2884e4e).

A worker's context is built when its run starts. The mid-run steer (``inject_new_comments_from_env``)
is best-effort: it polls on agent activity and a refused steer is retried on the next poll, so a
comment can still miss the run. This module is the guarantee: the worker's ``kanban_complete`` /
``kanban_request_review`` is refused once while operator comments newer than its context exist, and
the refusal carries their text. The refusal records a ``live_comments_delivered`` event for the run;
the next handback attempt proceeds.

"Newer than its context": past the comment id the run's first own-card ``kanban_show`` saw and past the
run's newest ``live_comments_delivered`` watermark. ``kanban_show`` stays read-only (t_5c9cda6b): that
first-show boundary is kept in this process, keyed by board file, card and run. A handback from a
process that never showed the card falls back to the durable boundary the claim wrote
(``claimed.context_through_comment_id``, the newest comment id when the run started): comment ids
only, so a comment posted after the claim is never skipped, at the cost of re-showing one the run
already read. Rows of the old show-written ``live_comments_context`` event (t_b79643c0) still count.
A run with neither falls back to ``created_at > started_at`` (whole seconds). Only operator/human
authors count (:func:`hermes_cli.kanban_identity.is_operator_label`); bot, notifier and
``unverified:`` authors do not.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

DELIVERED_EVENT = "live_comments_delivered"
CONTEXT_EVENT = "live_comments_context"
_BODY_CAP = 4_000


def _counts(author: Optional[str]) -> bool:
    from hermes_cli.kanban_identity import is_operator_label

    return is_operator_label(author)


def live_run(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The card's running run id, or None."""
    row = conn.execute(
        "SELECT r.id FROM tasks t JOIN task_runs r ON r.id = t.current_run_id "
        "WHERE t.id = ? AND t.status = 'running' AND r.ended_at IS NULL",
        (task_id,),
    ).fetchone()
    return int(row[0]) if row else None


def _watermark(conn: sqlite3.Connection, task_id: str, run_id: int, kind: str = DELIVERED_EVENT) -> Optional[int]:
    row = conn.execute(
        "SELECT MAX(CAST(json_extract(payload, '$.through_comment_id') AS INTEGER)) "
        "FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ? AND json_valid(payload)",
        (task_id, run_id, kind),
    ).fetchone()
    return None if row[0] is None else int(row[0])


# This process's first-show boundary per run: {(board file, task id, run id): through_comment_id}.
_CONTEXT: dict[tuple[str, str, int], int] = {}


def _board_file(conn: sqlite3.Connection) -> str:
    for _seq, name, path in conn.execute("PRAGMA database_list").fetchall():
        if name == "main":
            return str(path or "")
    return ""


def record_context(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], through_comment_id: int) -> None:
    """Remember the newest comment id run ``run_id``'s context holds; the first snapshot of a run wins.
    In-process only: a card read writes nothing (t_5c9cda6b). Never raises."""
    if run_id is None:
        return
    try:
        _CONTEXT.setdefault((_board_file(conn), task_id, int(run_id)), int(through_comment_id))
    except Exception:  # noqa: BLE001 -- a card read must never fail on this
        return


def _context_boundary(conn: sqlite3.Connection, task_id: str, run_id: int) -> Optional[int]:
    """The run's context boundary: this process's first show, else a legacy show event, else the claim's."""
    try:
        seen = _CONTEXT.get((_board_file(conn), task_id, int(run_id)))
    except Exception:  # noqa: BLE001
        seen = None
    if seen is not None:
        return seen
    legacy = _watermark(conn, task_id, run_id, CONTEXT_EVENT)
    if legacy is not None:
        return legacy
    row = conn.execute(
        "SELECT MAX(CAST(json_extract(payload, '$.context_through_comment_id') AS INTEGER)) "
        "FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'claimed' AND json_valid(payload)",
        (task_id, run_id),
    ).fetchone()
    return None if row[0] is None else int(row[0])


def unread(conn: sqlite3.Connection, task_id: str, run_id: int) -> list[sqlite3.Row]:
    """Operator comments run ``run_id`` has not been shown: past its context snapshot (else posted after
    it started) and past its delivered watermark."""
    started = conn.execute(
        "SELECT started_at FROM task_runs WHERE id = ? AND task_id = ?", (run_id, task_id)
    ).fetchone()
    if started is None or started[0] is None:
        return []
    snapshot = _context_boundary(conn, task_id, run_id)
    after_id = max(snapshot or 0, _watermark(conn, task_id, run_id) or 0)
    # With a boundary the comment id alone decides; created_at is whole seconds (t_b79643c0).
    after_ts = -1 if snapshot is not None else int(started[0])
    prev = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, author, body, created_at FROM task_comments "
            "WHERE task_id = ? AND created_at > ? AND id > ? "
            "AND (run_id IS NULL OR run_id != ?) ORDER BY id",
            (task_id, after_ts, after_id, run_id),
        ).fetchall()
    finally:
        conn.row_factory = prev
    return [r for r in rows if _counts(r["author"]) and str(r["body"] or "").strip()]


def handback_refusal(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], verb: str) -> Optional[str]:
    """The refusal text for ``verb`` when run ``run_id`` has unread operator comments, else None.

    A refusal marks those comments delivered to the run (event ``live_comments_delivered``), so the
    worker's next attempt proceeds. Never raises: a read failure lets the handback through."""
    if run_id is None:
        return None
    try:
        rows = unread(conn, task_id, run_id)
        if not rows:
            return None
        from hermes_cli.kanban_db import _append_event
        from hermes_cli.kanban_db_connect import write_txn

        through = max(int(r["id"]) for r in rows)
        with write_txn(conn, allow_nested=True):
            _append_event(conn, task_id, DELIVERED_EVENT,
                          {"through_comment_id": through, "count": len(rows), "verb": verb},
                          run_id=run_id)
    except Exception:  # noqa: BLE001 -- the guarantee must never strand a handback
        return None
    lines = []
    for r in rows:
        body = str(r["body"]).strip()
        if len(body) > _BODY_CAP:
            body = body[:_BODY_CAP] + " [...]"
        lines.append(f"- comment {r['id']} by {r['author']}:\n{body}")
    n = len(rows)
    return (
        f"{verb} refused once: the operator posted {n} comment{'s' if n > 1 else ''} on {task_id} "
        f"after run {run_id} started, so {'they were' if n > 1 else 'it was'} not in your context. "
        f"Nothing changed on the card. Read {'them' if n > 1 else 'it'}, do what {'they ask' if n > 1 else 'it asks'} "
        f"(or say in your handoff why not), then call {verb} again; it will proceed.\n\n"
        + "\n\n".join(lines)
    )


def poster_receipt(conn: sqlite3.Connection, task_id: str, author: str) -> Optional[str]:
    """What the CLI tells the poster: whether a live run will read this comment before it hands back."""
    try:
        run_id = live_run(conn, task_id)
        counts = _counts(author)
    except Exception:  # noqa: BLE001
        return None
    if run_id is None:
        return f"no live run on {task_id}: the next run reads it in its context"
    if not counts:
        return (f"run {run_id} is live on {task_id}, but {author!r} is not an operator author: "
                f"the run is not held to read it before handback")
    return f"run {run_id} is live on {task_id}: it reads this comment before it can hand back"
