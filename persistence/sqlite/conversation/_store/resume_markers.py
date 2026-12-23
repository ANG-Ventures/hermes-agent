"""Fork: Desktop and TUI restart-resume markers, and the breaker that stops a replay loop."""

from __future__ import annotations

import time
from typing import Any, Optional

from persistence.sqlite._holder import ReadHolder, StoreHolder


def upsert_desktop_resume_marker(
    holder: StoreHolder,
    session_id: str,
    *,
    reason: str,
    prompt: str = "",
    created_at: float | None = None,
    ttl_seconds: float = 48 * 3600,
    reason_priority: int = 0,
) -> Optional[dict[str, Any]]:
    """Persist a desktop/TUI restart-resume marker.

    Repeated writers are monotonic toward non-continuation: callers pass a
    larger ``reason_priority`` for self/consumed reasons than for external
    auto-continue reasons.  A lower-priority later write cannot downgrade a
    consumed marker back into an auto-continuing marker.
    """
    if not session_id or not reason:
        return None
    now = float(created_at if created_at is not None else time.time())
    try:
        ttl = float(ttl_seconds)
    except (TypeError, ValueError):
        ttl = 48 * 3600
    ttl = max(1.0, ttl)
    priority = int(reason_priority or 0)

    def _do(conn):
        conn.execute(
            """
            INSERT INTO desktop_resume_markers (
                session_id, reason, reason_priority, prompt,
                created_at, expires_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                reason = CASE
                    WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                    THEN excluded.reason
                    ELSE desktop_resume_markers.reason
                END,
                reason_priority = MAX(
                    desktop_resume_markers.reason_priority,
                    excluded.reason_priority
                ),
                prompt = CASE
                    WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                    THEN excluded.prompt
                    ELSE desktop_resume_markers.prompt
                END,
                created_at = CASE
                    WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                    THEN excluded.created_at
                    ELSE desktop_resume_markers.created_at
                END,
                expires_at = CASE
                    WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                    THEN excluded.expires_at
                    ELSE desktop_resume_markers.expires_at
                END,
                updated_at = excluded.updated_at
            """,
            (session_id, reason, priority, prompt or "", now, now + ttl, now),
        )
        row = conn.execute(
            "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    return holder._execute_write(_do)


def get_desktop_resume_marker(holder: ReadHolder, session_id: str) -> Optional[dict[str, Any]]:
    if not session_id:
        return None
    with holder._read_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return dict(row) if row else None


def clear_desktop_resume_marker(
    holder: StoreHolder,
    session_id: str,
    *,
    marker_created_at: float | None = None,
) -> bool:
    if not session_id:
        return False

    def _do(conn):
        if marker_created_at is None:
            cur = conn.execute(
                "DELETE FROM desktop_resume_markers WHERE session_id = ?",
                (session_id,),
            )
        else:
            cur = conn.execute(
                """
                DELETE FROM desktop_resume_markers
                WHERE session_id = ? AND created_at = ?
                """,
                (session_id, float(marker_created_at)),
            )
        return cur.rowcount > 0

    return bool(holder._execute_write(_do))


def claim_desktop_auto_resume(
    holder: StoreHolder,
    session_id: str,
    *,
    marker_created_at: float,
    now: float | None = None,
    freshness_window_seconds: float = 3600,
    replay_window_seconds: float = 300,
    replay_threshold: int = 3,
) -> dict[str, Any]:
    """Atomically consume an eligible marker and record its replay mark.

    The durable breaker is checked before incrementing: threshold=3 allows
    three auto-continues inside the window and suspends the fourth.  The
    suspended marker is consumed so a reconnect loop cannot repeatedly try
    the same unsafe continuation.
    """
    if not session_id:
        return {"claimed": False, "reason": "missing_session"}
    timestamp = float(now if now is not None else time.time())
    try:
        freshness = float(freshness_window_seconds)
    except (TypeError, ValueError):
        freshness = 3600.0
    try:
        window = float(replay_window_seconds)
    except (TypeError, ValueError):
        window = 300.0
    window = max(1.0, window)
    try:
        threshold = int(replay_threshold)
    except (TypeError, ValueError):
        threshold = 3
    threshold = max(1, threshold)

    def _do(conn):
        marker = conn.execute(
            "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if marker is None:
            return {"claimed": False, "reason": "missing_marker"}
        marker_dict = dict(marker)
        if float(marker_dict.get("created_at") or 0.0) != float(marker_created_at):
            return {"claimed": False, "reason": "marker_changed", "marker": marker_dict}
        created = float(marker_dict.get("created_at") or 0.0)
        expires = float(marker_dict.get("expires_at") or 0.0)
        reason = str(marker_dict.get("reason") or "")
        if "consumed" in reason or "excluded" in reason:
            return {"claimed": False, "reason": reason, "marker": marker_dict}
        if (freshness > 0 and (timestamp - created) > freshness) or expires <= timestamp:
            return {"claimed": False, "reason": "stale", "stale": True, "marker": marker_dict}

        breaker = conn.execute(
            "SELECT * FROM desktop_resume_breakers WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if breaker is None:
            window_started = timestamp
            replay_count = 0
        else:
            b = dict(breaker)
            window_started = float(b.get("window_started_at") or timestamp)
            replay_count = int(b.get("replay_count") or 0)
            if (timestamp - window_started) > window:
                window_started = timestamp
                replay_count = 0

        if replay_count >= threshold:
            conn.execute(
                "DELETE FROM desktop_resume_markers WHERE session_id = ? AND created_at = ?",
                (session_id, float(marker_created_at)),
            )
            conn.execute(
                """
                INSERT INTO desktop_resume_breakers (
                    session_id, window_started_at, replay_count, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    window_started_at = excluded.window_started_at,
                    replay_count = excluded.replay_count,
                    updated_at = excluded.updated_at
                """,
                (session_id, window_started, replay_count, timestamp),
            )
            return {
                "claimed": False,
                "reason": "breaker_suspended",
                "suspended": True,
                "replay_count": replay_count,
                "marker": marker_dict,
            }

        cur = conn.execute(
            "DELETE FROM desktop_resume_markers WHERE session_id = ? AND created_at = ?",
            (session_id, float(marker_created_at)),
        )
        if cur.rowcount <= 0:
            return {"claimed": False, "reason": "marker_changed", "marker": marker_dict}
        replay_count += 1
        conn.execute(
            """
            INSERT INTO desktop_resume_breakers (
                session_id, window_started_at, replay_count, updated_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                window_started_at = excluded.window_started_at,
                replay_count = excluded.replay_count,
                updated_at = excluded.updated_at
            """,
            (session_id, window_started, replay_count, timestamp),
        )
        return {
            "claimed": True,
            "reason": "claimed",
            "replay_count": replay_count,
            "marker": marker_dict,
        }

    return holder._execute_write(_do)


def clear_desktop_auto_resume_breaker(holder: StoreHolder, session_id: str) -> bool:
    if not session_id:
        return False

    def _do(conn):
        cur = conn.execute(
            "DELETE FROM desktop_resume_breakers WHERE session_id = ?",
            (session_id,),
        )
        return cur.rowcount > 0

    return bool(holder._execute_write(_do))


def sweep_desktop_auto_resume_state(
    holder: StoreHolder,
    *,
    ttl_seconds: float = 48 * 3600,
    now: float | None = None,
) -> int:
    timestamp = float(now if now is not None else time.time())
    try:
        ttl = float(ttl_seconds)
    except (TypeError, ValueError):
        ttl = 48 * 3600
    cutoff = timestamp - max(1.0, ttl)

    def _do(conn):
        marker_cur = conn.execute(
            "DELETE FROM desktop_resume_markers WHERE expires_at <= ?",
            (timestamp,),
        )
        breaker_cur = conn.execute(
            "DELETE FROM desktop_resume_breakers WHERE updated_at <= ?",
            (cutoff,),
        )
        return int(marker_cur.rowcount or 0) + int(breaker_cur.rowcount or 0)

    return int(holder._execute_write(_do) or 0)
