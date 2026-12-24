"""Fork: the learned ratio between rough and real token counts, per session and per (provider, model)."""

from __future__ import annotations

import json
import logging
import sqlite3
import time

from persistence.sqlite._holder import ReadHolder, StoreHolder

logger = logging.getLogger("hermes_state")

_SKEW_RATIO_SANITY_MAX = 100.0


def _sane_skew_ratio(value: float) -> bool:
    """Whether a persisted ratio is structurally usable (not policy-accepted)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    if f != f or f in (float("inf"), float("-inf")):  # NaN / +-inf
        return False
    return 0.0 < f <= _SKEW_RATIO_SANITY_MAX


def _model_skew_key(provider: str, model: str):
    """Normalize a (provider, model) calibration key, or None if unusable."""
    try:
        p = (provider or "").strip()
        m = (model or "").strip()
    except (AttributeError, TypeError):
        return None
    if not m:
        return None
    return (p, m)


def record_compression_skew_history(
    holder: StoreHolder,
    session_id: str,
    skew_history: "list[float]",
) -> None:
    """Persist the P2 skew-calibration history for a session (JSON list).

    The skew median lives in process memory on the singleton engine; a
    gateway restart wipes it, so the first post-restart preflight ran with
    skew=1.0 (raw rough) and could false-fire compression on a large
    session whose rough estimate over-counts (2026-07-10 live incident:
    raw ~767k vs real ~476k on a 1M window, 750k threshold). Persisting
    the last-k ratios lets a resumed session seed its calibration instead
    of re-learning from scratch.
    """
    if not session_id:
        return
    try:
        payload = json.dumps([round(float(r), 6) for r in (skew_history or [])])
    except (TypeError, ValueError):
        return

    def _do(conn):
        conn.execute(
            "UPDATE sessions SET compression_skew_history = ? WHERE id = ?",
            (payload, session_id),
        )

    try:
        holder._execute_write(_do)
    except sqlite3.Error as exc:
        logger.debug(
            "record_compression_skew_history(%s) failed: %s", session_id, exc,
        )


def get_compression_skew_history(holder: ReadHolder, session_id: str) -> "list[float]":
    """Return the persisted skew history for ``session_id`` ([] if none)."""
    if not session_id:
        return []
    try:
        with holder._read_ctx() as conn:
            row = conn.execute(
                "SELECT compression_skew_history FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
    except sqlite3.Error:
        return []
    if row is None:
        return []
    raw = row["compression_skew_history"] if isinstance(row, sqlite3.Row) else row[0]
    if not raw:
        return []
    try:
        vals = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out = []
    for v in vals if isinstance(vals, list) else []:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if _sane_skew_ratio(f):
            out.append(f)
    return out


def clear_compression_skew_history(holder: StoreHolder, session_id: str) -> None:
    """Delete the persisted skew history (real session boundary)."""
    if not session_id:
        return

    def _do(conn):
        conn.execute(
            "UPDATE sessions SET compression_skew_history = NULL WHERE id = ?",
            (session_id,),
        )

    try:
        holder._execute_write(_do)
    except sqlite3.Error as exc:
        logger.debug(
            "clear_compression_skew_history(%s) failed: %s", session_id, exc,
        )


def record_model_skew_history(
    holder: StoreHolder,
    provider: str,
    model: str,
    skew_history: "list[float]",
) -> None:
    """Persist the skew history for one (provider, model) pair.

    Best-effort by contract: calibration is an optimization, never a
    correctness requirement, so every failure path is swallowed. An empty
    ``model`` is not a usable key (the ratio would be unattributable) and
    is dropped; an empty ``provider`` is legal and normalizes to "".
    """
    key = _model_skew_key(provider, model)
    if key is None:
        return
    try:
        payload = json.dumps(
            [round(float(r), 6) for r in (skew_history or [])]
        )
    except (TypeError, ValueError):
        return

    def _do(conn):
        conn.execute(
            "INSERT INTO compression_skew_calibration "
            "(provider, model, skew_history, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(provider, model) DO UPDATE SET "
            "skew_history = excluded.skew_history, "
            "updated_at = excluded.updated_at",
            (key[0], key[1], payload, time.time()),
        )

    try:
        holder._execute_write(_do)
    except sqlite3.Error as exc:
        logger.debug(
            "record_model_skew_history(%s/%s) failed: %s",
            provider, model, exc,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(
            "record_model_skew_history(%s/%s) failed (non-sqlite): %s",
            provider, model, exc,
        )


def get_model_skew_history(holder: ReadHolder, provider: str, model: str) -> "list[float]":
    """Return the learned skew history for ``(provider, model)``.

    Returns ``[]`` for an UNSEEN pair — the negative control that keeps a
    fresh session on a new model uncalibrated (1.0) instead of inheriting
    another model's tokenizer skew.

    Storage stays policy-free: it filters only structurally-impossible
    values and leaves the accept BAND (``_SKEW_SCALE_UP_MAX`` vs the 1.0
    ceiling when scale-up is disabled) to ``seed_skew_calibration``, which
    is the single place that knows the live config.
    """
    key = _model_skew_key(provider, model)
    if key is None:
        return []
    try:
        with holder._read_ctx() as conn:
            if conn is None:
                return []
            row = conn.execute(
                "SELECT skew_history FROM compression_skew_calibration "
                "WHERE provider = ? AND model = ?",
                key,
            ).fetchone()
    except sqlite3.Error:
        return []
    if row is None:
        return []
    raw = row["skew_history"] if isinstance(row, sqlite3.Row) else row[0]
    if not raw:
        return []
    try:
        vals = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out = []
    for v in vals if isinstance(vals, list) else []:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if _sane_skew_ratio(f):
            out.append(f)
    return out


def clear_model_skew_history(holder: StoreHolder, provider: str, model: str) -> None:
    """Drop the learned calibration for one (provider, model) pair."""
    key = _model_skew_key(provider, model)
    if key is None:
        return

    def _do(conn):
        conn.execute(
            "DELETE FROM compression_skew_calibration "
            "WHERE provider = ? AND model = ?",
            key,
        )

    try:
        holder._execute_write(_do)
    except sqlite3.Error as exc:
        logger.debug(
            "clear_model_skew_history(%s/%s) failed: %s", provider, model, exc,
        )
