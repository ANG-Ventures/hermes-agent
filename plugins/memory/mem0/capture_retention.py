"""Retention for the mem0 capture queue: archive old done rows, read the archive back, then delete.

The capture queue (capture_queue.py) is a work queue. A row is useful while it is pending, inflight
or dead; once it is done, its turn has been extracted into mem0 and the raw text also lives in the
session store. Nothing in the plugin or the fleet scripts reads a done row's payload, and the
liveness check only reads the newest done row. Without retention the file grows ~50k rows / month.

Policy (default OFF, mem0.json ``capture_retention``):
    {"enabled": true, "keep_days": 14, "archive_dir": "<local dir>", "interval_h": 24,
     "max_rows_per_run": 5000, "archive_keep_days": 365}

One run (always on a background thread; the turn path does no retention I/O):
  1. take a non-blocking flock in archive_dir (every profile on the host shares the queue file;
     a second process skips instead of archiving the same rows twice)
  2. stream at most max_rows_per_run done rows of THIS target (the mem0 host the profile writes
     to) with updated_at older than keep_days; other targets' rows and pending/inflight/dead rows
     are never touched
  3. scrub each row (capture_scrub.redact) and write it to a new gzip JSONL file (0600, tmp name,
     fsync, rename, fsync the directory); a failed write removes the tmp file
  4. read the file back and check every row: same idem_key set, same updated_at, same payload hash
  5. only then delete, in batches, rows that are still done with the archived updated_at (a conclude
     row revived to pending after step 2 is kept)
  6. delete this target's archive files older than archive_keep_days (files carry a target key, so
     profiles sharing archive_dir never expire each other's archives)
  7. append one JSON line to archive_dir/retention-log.jsonl with the before/after counts; stamp the
     target as done for interval_h only when no eligible row is left (a capped run continues on the
     next hourly check)

A readback mismatch deletes nothing. Standard library plus the sibling capture_scrub.py, so the
CLI also runs from a copy of this directory on a host whose agent tree predates it:

    python3 capture_retention.py --db <queue.db> --archive-dir <dir> --target <mem0 host>
        [--keep-days 14] [--max-rows 5000] [--dry-run]
"""

from __future__ import annotations

import argparse
import errno
import gzip
import hashlib
import json
import logging
import math
import os
import secrets
import socket
import stat
import sqlite3
import sys
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

try:
    from .capture_scrub import redact as _redact
except ImportError:  # run as a script, or imported flat (tests)
    from capture_scrub import redact as _redact

DEFAULT_KEEP_DAYS = 14
DEFAULT_INTERVAL_H = 24.0
DEFAULT_MAX_ROWS = 5000
DEFAULT_ARCHIVE_KEEP_DAYS = 365
MIN_KEEP_DAYS = 1.0
DELETE_BATCH = 500
LOCK_NAME = ".retention.lock"
STAMP_PREFIX = ".retention.last"
LOG_NAME = "retention-log.jsonl"
ARCHIVE_PREFIX = "capture-done-"
ARCHIVE_SUFFIX = ".jsonl.gz"
_COLS = ("idem_key", "payload", "status", "attempts", "next_attempt_at", "leased_until",
         "model_verdict", "add_committed", "last_error", "kind", "target", "created_at",
         "updated_at")
_SCRUB_COLS = ("payload", "model_verdict", "last_error")


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


# Policies refused for an invalid or out-of-range value since process start (each also logged).
POLICY_REFUSALS = 0


def _days_ok(v: float) -> bool:
    """A day count retention may act on: finite and at least MIN_KEEP_DAYS (NaN fails both)."""
    return math.isfinite(v) and v >= MIN_KEEP_DAYS


def _refuse(why: str) -> None:
    global POLICY_REFUSALS
    POLICY_REFUSALS += 1
    logger.warning("mem0 capture retention: %s; retention off, archives untouched (refusal %d)",
                   why, POLICY_REFUSALS)


def resolve_policy(cfg: Any, queue_path: str) -> Optional[Dict[str, Any]]:
    """mem0.json ``capture_retention`` block -> policy dict, or None when retention is off.
    An invalid or out-of-range keep_days / archive_keep_days (non-numeric, bool, NaN, inf, below
    MIN_KEEP_DAYS) refuses the whole policy (counted in POLICY_REFUSALS, logged): it is never
    clamped, so a typo can not become a 1-day archive expiry.
    Pure: touches no filesystem (it runs while the pipeline is built)."""
    if not isinstance(cfg, dict) or not _truthy(cfg.get("enabled", False)):
        return None
    days = {}
    for key, default in (("keep_days", DEFAULT_KEEP_DAYS),
                         ("archive_keep_days", DEFAULT_ARCHIVE_KEEP_DAYS)):
        raw = cfg.get(key, default)
        try:
            if isinstance(raw, bool):
                raise ValueError("bool")
            days[key] = float(raw)
        except (TypeError, ValueError):
            _refuse(f"{key}={raw!r} is not a number")
            return None
        if not _days_ok(days[key]):
            _refuse(f"{key}={raw!r} is out of range (finite, >= {MIN_KEEP_DAYS})")
            return None
    try:
        interval_h = float(cfg.get("interval_h", DEFAULT_INTERVAL_H))
        max_rows = int(cfg.get("max_rows_per_run", DEFAULT_MAX_ROWS))
    except (TypeError, ValueError, OverflowError):
        _refuse("interval_h or max_rows_per_run is not a number")
        return None
    if not math.isfinite(interval_h):
        _refuse(f"interval_h={interval_h!r} is not finite")
        return None
    # The default archive is a local folder next to the queue file, never a network mount.
    archive_dir = cfg.get("archive_dir") or os.path.join(
        os.path.dirname(os.path.abspath(queue_path)), "archive")
    return {"keep_days": days["keep_days"], "interval_s": max(1.0, interval_h) * 3600.0,
            "archive_dir": os.path.expanduser(str(archive_dir)), "max_rows": max(1, max_rows),
            "archive_keep_days": days["archive_keep_days"]}


def _target_key(target: str) -> str:
    return hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]


def _stamp_name(target: str) -> str:
    # one stamp per target: profiles writing to different mem0 hosts share the archive dir
    return f"{STAMP_PREFIX}-{_target_key(target)}"


def is_due(archive_dir: str, interval_s: float, now: Optional[float] = None, *,
           target: str = "") -> bool:
    now = time.time() if now is None else now
    try:
        return now - os.stat(os.path.join(archive_dir, _stamp_name(target))).st_mtime >= interval_s
    except FileNotFoundError:
        return True


def _counts(conn: sqlite3.Connection, target: str) -> Dict[str, int]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM capture_queue WHERE target=? GROUP BY status", (target,))}


def _row_digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _scrub_value(v: Any, hits: list) -> Any:
    if isinstance(v, str):
        out, h = _redact(v)
        hits.extend(h)
        return out
    if isinstance(v, list):
        return [_scrub_value(x, hits) for x in v]
    if isinstance(v, dict):
        return {k: _scrub_value(x, hits) for k, x in v.items()}
    return v


def _scrub_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Redact secrets from the row's text columns. A JSON payload is scrubbed value by value so
    the archived payload stays valid JSON."""
    hits: list = []
    for col in _SCRUB_COLS:
        v = rec.get(col)
        if not isinstance(v, str) or not v:
            continue
        if col == "payload":
            try:
                rec[col] = json.dumps(_scrub_value(json.loads(v), hits), ensure_ascii=False)
                continue
            except ValueError:
                pass
        rec[col] = _scrub_value(v, hits)
    if hits:
        rec["scrubbed"] = sorted(set(hits))
    return rec


def _lock(archive_dir: str):
    """Non-blocking exclusive lock, or None when another process holds it."""
    import fcntl
    fd = os.open(os.path.join(archive_dir, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    return fd


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_back(path: str) -> Dict[str, tuple]:
    out: Dict[str, tuple] = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            out[rec["idem_key"]] = (rec["updated_at"], _row_digest(rec["payload"]))
    return out


def prune_archives(archive_dir: str, keep_days: float, now: Optional[float] = None, *,
                   target: str) -> int:
    """Delete ``target``'s archive files older than keep_days (by mtime). Returns the count.
    Other targets' archives in the same directory are never touched."""
    if not _days_ok(keep_days):
        raise ValueError(f"archive_keep_days must be finite and >= {MIN_KEEP_DAYS}")
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400.0
    prefix = f"{ARCHIVE_PREFIX}{_target_key(target)}-"
    removed = 0
    for name in os.listdir(archive_dir):
        if not (name.startswith(prefix) and name.endswith(ARCHIVE_SUFFIX)):
            continue
        path = os.path.join(archive_dir, name)
        try:
            st = os.stat(path)
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                os.unlink(path)
                removed += 1
        except FileNotFoundError:
            pass
    return removed


def run_retention(db_path: str, archive_dir: str, *, keep_days: float, target: str,
                  max_rows: int = DEFAULT_MAX_ROWS,
                  archive_keep_days: float = DEFAULT_ARCHIVE_KEEP_DAYS,
                  now: Optional[float] = None, dry_run: bool = False) -> Dict[str, Any]:
    """One archive-verify-delete pass over the done rows of ``target`` (the mem0 host the calling
    profile writes to; rows of other targets are never selected). Returns a summary dict (also
    logged to retention-log.jsonl unless dry_run). Raises on an I/O error before any delete;
    never deletes an unverified row."""
    if not _days_ok(keep_days):
        raise ValueError(f"keep_days must be finite and >= {MIN_KEEP_DAYS}")
    if target is None:
        raise ValueError("target is required (retention never sweeps the whole shared queue)")
    if not _days_ok(archive_keep_days):  # checked before any write: a bad value would
        raise ValueError(f"archive_keep_days must be finite and >= {MIN_KEEP_DAYS}")  # expire it
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400.0
    os.makedirs(archive_dir, mode=0o700, exist_ok=True)
    fd = _lock(archive_dir)
    if fd is None:
        return {"skipped": "locked", "db": db_path, "target": target}
    try:
        summary = _run_locked(db_path, archive_dir, keep_days=keep_days, target=target,
                              max_rows=max(1, int(max_rows)), now=now, cutoff=cutoff,
                              dry_run=dry_run)
        if not dry_run:
            if not summary.get("error"):
                summary["archives_pruned"] = prune_archives(archive_dir, archive_keep_days, now,
                                                           target=target)
            _finish(archive_dir, summary, target)
        return summary
    finally:
        os.close(fd)


def _run_locked(db_path: str, archive_dir: str, *, keep_days: float, target: str, max_rows: int,
                now: float, cutoff: float, dry_run: bool) -> Dict[str, Any]:
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        before = _counts(conn, target)
        summary: Dict[str, Any] = {
            "at": now, "db": db_path, "target": target, "keep_days": keep_days, "cutoff": cutoff,
            "max_rows": max_rows, "before": before, "selected": 0, "archived": 0, "deleted": 0,
            "redacted_rows": 0, "archive": None, "dry_run": dry_run, "more": False}
        # No ORDER BY: the status index serves the scan and rows stream one at a time (a sort
        # would buffer every payload). LIMIT caps one run; the next run continues.
        sql = (f"SELECT {','.join(_COLS)} FROM capture_queue "
               "WHERE status='done' AND target=? AND updated_at<? LIMIT ?")
        args = (target, cutoff, max_rows)
        if dry_run:
            summary["selected"] = conn.execute(
                "SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]
            summary["more"] = summary["selected"] >= max_rows
            summary["after"] = before
            return summary

        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
        # random part: two runs in one second (a capped CLI loop) must never share a name, or
        # the rename would replace an archive whose rows are already deleted
        name = (f"{ARCHIVE_PREFIX}{_target_key(target)}-{stamp}-"
                f"{socket.gethostname().split('.')[0]}-{os.getpid()}-{secrets.token_hex(4)}"
                f"{ARCHIVE_SUFFIX}")
        final = os.path.join(archive_dir, name)
        tmp = final + ".tmp"
        expected: Dict[str, tuple] = {}
        redacted = 0
        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(wfd, "wb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6) as gz:
                    for r in conn.execute(sql, args):
                        rec = _scrub_record(dict(zip(_COLS, r)))
                        redacted += 1 if rec.get("scrubbed") else 0
                        gz.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
                        expected[rec["idem_key"]] = (rec["updated_at"],
                                                     _row_digest(rec["payload"]))
                raw.flush()
                os.fsync(raw.fileno())
            if not expected:
                os.unlink(tmp)
            else:
                os.replace(tmp, final)
                _fsync_dir(archive_dir)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        summary["selected"] = len(expected)
        summary["redacted_rows"] = redacted
        summary["more"] = len(expected) >= max_rows
        if not expected:
            summary["after"] = before
            return summary
        summary["archive"] = final

        got = _read_back(final)
        if got != expected:
            bad = len(set(expected) ^ set(got)) + sum(
                1 for k in set(expected) & set(got) if expected[k] != got[k])
            summary["error"] = f"archive readback mismatch on {bad} rows; nothing deleted"
            summary["after"] = before
            logger.error("mem0 capture retention: %s (%s)", summary["error"], final)
            return summary
        summary["archived"] = len(got)

        deleted = 0
        items = list(expected.items())
        for i in range(0, len(items), DELETE_BATCH):
            batch = items[i:i + DELETE_BATCH]
            conn.execute("BEGIN IMMEDIATE")
            try:
                for key, (updated_at, _) in batch:
                    deleted += conn.execute(
                        "DELETE FROM capture_queue WHERE idem_key=? AND status='done' "
                        "AND target=? AND updated_at=?", (key, target, updated_at)).rowcount
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        summary["deleted"] = deleted
        summary["after"] = _counts(conn, target)
        return summary
    finally:
        conn.close()


def _finish(archive_dir: str, summary: Dict[str, Any], target: str) -> None:
    """Append the run's summary line; stamp the target only when its backlog is cleared (a capped
    run leaves it due, so the next hourly check continues). Best-effort: never undoes work."""
    try:
        if not summary.get("more") and not summary.get("error"):
            stamp_path = os.path.join(archive_dir, _stamp_name(target))
            with open(stamp_path, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        fd = os.open(os.path.join(archive_dir, LOG_NAME),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(summary, sort_keys=True) + "\n")
    except Exception as e:
        logger.warning("mem0 capture retention: could not record the run: %s", e)


def run_if_due(db_path: str, policy: Dict[str, Any], target: str) -> Optional[Dict[str, Any]]:
    """The background-thread entry: every filesystem touch of the archive happens here."""
    if not is_due(policy["archive_dir"], policy["interval_s"], target=target):
        return None
    return run_retention(db_path, policy["archive_dir"], keep_days=policy["keep_days"],
                         target=target, max_rows=policy["max_rows"],
                         archive_keep_days=policy["archive_keep_days"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--archive-dir", required=True)
    ap.add_argument("--target", required=True,
                    help="the mem0 host whose rows to prune (the queue's target column); "
                         "pass '' for rows queued before targets were recorded")
    ap.add_argument("--keep-days", type=float, default=DEFAULT_KEEP_DAYS)
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    ap.add_argument("--archive-keep-days", type=float, default=DEFAULT_ARCHIVE_KEEP_DAYS)
    ap.add_argument("--dry-run", action="store_true", help="count only; write and delete nothing")
    ap.add_argument("--vacuum", action="store_true",
                    help="VACUUM after the run to return freed pages to the OS (locks the queue "
                         "for the duration; run in a quiet window)")
    a = ap.parse_args(argv)
    s = run_retention(os.path.expanduser(a.db), os.path.expanduser(a.archive_dir),
                      keep_days=a.keep_days, target=a.target, max_rows=a.max_rows,
                      archive_keep_days=a.archive_keep_days, dry_run=a.dry_run)
    if a.vacuum and not a.dry_run and s.get("deleted"):
        size0 = os.path.getsize(a.db)
        c = sqlite3.connect(os.path.expanduser(a.db), timeout=30.0, isolation_level=None)
        try:
            c.execute("VACUUM")
        finally:
            c.close()
        s["vacuum_bytes"] = [size0, os.path.getsize(a.db)]
    print(json.dumps(s, sort_keys=True))
    return 1 if s.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
