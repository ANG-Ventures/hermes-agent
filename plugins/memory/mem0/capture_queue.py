"""Durable capture queue for mem0 salient auto-capture (Track A-lite).

A small, dependency-free SQLite-backed work queue that lives PLUGIN-SIDE on the gateway host
(the mem0 plugin reaches the store only over HTTP — it has no direct Postgres access — so the
queue cannot live in the mem0 Postgres for A-lite; local SQLite gives real transactions + a
lease lock via BEGIN IMMEDIATE).

Design (spec D-5/D-8/D-10/D-13):
- One row per accepted turn: {idem_key, payload(json), status, attempts, next_attempt_at,
  leased_until, model_verdict, created_at}.
- status: pending -> inflight (leased) -> done | dead. A reaper returns an expired-lease
  inflight row to pending; it increments attempts ONLY if a model_verdict=fault was recorded
  (an environmental/no-verdict crash does NOT burn the retry budget — D-10).
- A row that a delete holds is inflight too, with model_verdict = held_by_delete(...). Only that
  delete gives it back; when its lease expires the reaper removes it and writes a ledger line.
- Idempotency: enqueue of a duplicate idem_key is a no-op (INV-5); the WRITE path (the drain
  worker) is responsible for the exactly-once reconcile against the store by idem_key.
- Durability: WAL mode + synchronous=NORMAL; a committed enqueue survives a process crash
  (INV-1). Postgres-down at the mem0 side is irrelevant here — this queue is the local spool
  itself, so D-13's "spool fallback" is the queue's own durability (no separate spool needed
  when the queue IS local-durable).

This module is pure/unit-testable: it takes a db path, opens its own connection, and never
imports the mem0 client. The drain worker (capture_drain.py) composes it with the HTTP client.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from typing import Any, Callable, Collection, Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_queue (
    idem_key        TEXT PRIMARY KEY,
    payload         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    leased_until    REAL,
    model_verdict   TEXT,
    add_committed   INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    kind            TEXT NOT NULL DEFAULT 'turn',
    target          TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cq_status_due ON capture_queue(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_cq_lease ON capture_queue(status, leased_until);
"""

_VALID_STATUS = ("pending", "inflight", "done", "dead")

# Row kinds. 'turn' = a per-turn auto-capture (server-side extraction behind the certified gate).
# 'conclude' = a foreground memory_conclude whose POST failed at the connection level; it lands
# verbatim (infer=false), never through extraction.
KIND_TURN = "turn"
KIND_CONCLUDE = "conclude"


def normalize_turn(user: str, assistant: str) -> str:
    """Normalization used for the idempotency hash: lowercase, collapse whitespace, strip.
    Kept deliberately simple + stable so the same turn always maps to the same key."""
    j = (user or "") + "\x00" + (assistant or "")
    return re.sub(r"\s+", " ", j).strip().lower()


def idem_key(session_id: str, turn_ordinal: int, user: str, assistant: str, host: str = "") -> str:
    """sha256([host +] session_id + turn_ordinal + normalized(user+assistant)) — spec D-8. The
    target host is mixed in when given: profiles on different mem0 hosts share the queue file."""
    h = hashlib.sha256()
    if host:
        h.update(b"host\x1f")
        h.update(str(host).encode("utf-8"))
        h.update(b"\x1f")
    h.update(str(session_id or "").encode("utf-8"))
    h.update(b"\x1f")
    h.update(str(int(turn_ordinal)).encode("utf-8"))
    h.update(b"\x1f")
    h.update(normalize_turn(user, assistant).encode("utf-8"))
    return h.hexdigest()


def conclude_idem_key(user_id: str, agent_id: str, text: str, host: str = "") -> str:
    """Key for a queued memory_conclude: the same fact re-issued while the store is down maps to one
    row. Whitespace-collapsed, case kept (paths/hostnames are case-sensitive). The target host is
    part of the key: the queue file is shared by every profile on the machine, and two profiles
    pointed at different mem0 hosts concluding the same fact are two writes, not one."""
    h = hashlib.sha256()
    h.update(b"conclude\x1f")
    if host:
        h.update(str(host).encode("utf-8"))
        h.update(b"\x1f")
    h.update(str(user_id or "").encode("utf-8"))
    h.update(b"\x1f")
    h.update(str(agent_id or "").encode("utf-8"))
    h.update(b"\x1f")
    h.update(" ".join((text or "").split()).encode("utf-8"))
    return h.hexdigest()


_DELETE = "delete:"  # how the model_verdict of a row that a delete holds starts


def held_by_delete(ledger: Any, agent_id: str) -> str:
    """The model_verdict of a row that a delete holds, with what the reaper needs if that process dies:
    the file is shared by every profile, so the reaper may be another one than the caller's."""
    return _DELETE + json.dumps({"ledger": str(ledger), "agent_id": agent_id})


def poll_lock(attempt: Callable[[], bool], stop: Callable[[], bool]) -> None:
    """Take a lock without blocking on its holder. At least one try, then until ``stop``."""
    while not attempt():
        if stop():
            raise TimeoutError("lock wait ended")
        time.sleep(0.02)


def lock_file(f: Any, stop: Optional[Callable[[], bool]] = None) -> None:
    """Exclusive lock on an open file; with ``stop`` the wait can end (TimeoutError)."""
    if os.name == "nt":
        import msvcrt

        def take(wait: bool) -> None:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        busy: Any = PermissionError
    else:
        import fcntl

        def take(wait: bool) -> None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        busy = BlockingIOError

    def attempt() -> bool:
        try:
            take(False)
        except busy:
            return False
        return True

    if stop is None:
        take(True)
    else:
        poll_lock(attempt, stop)


def append_ledger(path: Any, record: Dict[str, Any], stop: Optional[Callable[[], bool]] = None,
                  *, before_write: Optional[Callable[[], None]] = None) -> None:
    """Append one JSONL record to a destructive ledger (0o600) and fsync."""
    # Lock a sidecar across short writes by every writer, including the reaper.
    # Windows byte-range locks on the ledger itself would block cap readers.
    sidecar = f"{path}.lock"
    with open(sidecar, "a+b") as lock:
        lock_file(lock, stop)
        if before_write is not None:
            # Admission and the append are one critical section, even across processes.
            before_write()
        _append_locked(path, record)


def _append_locked(path: Any, record: dict[str, Any]) -> None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        # Never truncate a crashed writer's tail or join the next attempt to it.
        if os.lseek(fd, 0, os.SEEK_END):
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b"\n":
                data = b"\n" + data
        while data:
            written = os.write(fd, data)
            if not written:
                raise OSError("short ledger write")
            data = data[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    # A previous writer may have created the file but died before syncing
    # its directory entry. Existence alone is not evidence of durability.
    if os.name == "posix":
        directory = os.open(os.path.dirname(path) or ".", os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def count_attempts(path: Any, op: str, agent_id: str) -> tuple[int, int]:
    """(attempts of ``op`` by this agent in the last hour, records that could not be read) in a destructive ledger. A restore
    that found the store's restore switched off (``restore_off``) gives its attempt back."""
    cutoff, n, malformed, attempts = time.time() - 3600.0, 0, 0, {}
    # A crash can split even a UTF-8 character. Decode one record at a time.
    with open(path, "rb") as fh:
        for line in filter(bytes.strip, fh):
            try:
                rec = json.loads(line.decode("utf-8-sig"))
                if not isinstance(rec, dict):
                    raise ValueError("expected a ledger record")
                rows, outcome = rec.get("rows", 1), rec.get("outcome")
                if type(rows) is not int or rows < 0:
                    raise ValueError("invalid ledger count")
                if rec.get("budget", rec.get("op")) != op or rec.get("agent_id") != agent_id or not float(rec.get("ts", 0)) >= cutoff:   # NaN: no
                    continue
                if outcome == "restore_off":
                    n -= attempts.pop(rec["attempt"], 0)
                elif outcome in ("sent", "ok", "partial"):
                    if "attempt" in rec:
                        attempts[rec["attempt"]] = rows + attempts.get(rec["attempt"], 0)
                    n += rows
            except (LookupError, ValueError, TypeError, OverflowError, RecursionError):
                malformed += 1
    return n, malformed


class CaptureQueue:
    def __init__(self, db_path: str):
        self.db_path = db_path
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        # A fresh connection per op keeps it thread-safe (the drain worker + the enqueue path
        # run on different threads). WAL lets readers not block the single writer.
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            # Idempotent migration for DBs created before add_committed existed.
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(capture_queue)")}
            if "add_committed" not in cols:
                conn.execute("ALTER TABLE capture_queue ADD COLUMN add_committed INTEGER NOT NULL DEFAULT 0")
            if "kind" not in cols:
                conn.execute("ALTER TABLE capture_queue ADD COLUMN kind TEXT NOT NULL DEFAULT 'turn'")
            if "target" not in cols:
                conn.execute("ALTER TABLE capture_queue ADD COLUMN target TEXT NOT NULL DEFAULT ''")
                # Conclude rows queued before the column existed carry their host in the payload.
                conn.execute(
                    "UPDATE capture_queue SET target=COALESCE(json_extract(payload,'$.host'),'') "
                    "WHERE kind='conclude' AND json_valid(payload)")
        finally:
            conn.close()

    # ---- enqueue (the durability boundary, INV-1) --------------------------
    def enqueue(self, key: str, payload: Dict[str, Any], *, kind: str = KIND_TURN,
                delay_s: float = 0.0, now: Optional[float] = None, target: str = "") -> bool:
        """Insert a pending row. Duplicate idem_key -> no-op (returns False). INV-5.
        Returns True if a new row was inserted.

        kind='conclude': a duplicate of a row still pending/inflight stays a no-op (no double
        write), but a done/dead row with the same key is revived. Done rows are not purged, so
        without this a fact concluded, later forgotten, then re-concluded during an outage would
        be silently dropped while the caller was told it was queued. The drain's dedup_hash check
        still skips it if the fact is live in the store.

        target: the mem0 host the row must land in ('' = any). Only a worker for that host leases
        or counts the row (see _scope_clause)."""
        now = time.time() if now is None else now
        due = now + max(0.0, float(delay_s))
        conn = self._connect()
        try:
            if kind == KIND_CONCLUDE:
                cur = conn.execute(
                    "INSERT INTO capture_queue "
                    "(idem_key,payload,status,attempts,next_attempt_at,kind,target,created_at,"
                    "updated_at) VALUES (?,?,'pending',0,?,?,?,?,?) "
                    "ON CONFLICT(idem_key) DO UPDATE SET status='pending', attempts=0, "
                    "next_attempt_at=excluded.next_attempt_at, payload=excluded.payload, "
                    "leased_until=NULL, model_verdict=NULL, last_error=NULL, "
                    "updated_at=excluded.updated_at "
                    "WHERE capture_queue.status IN ('done','dead')",
                    (key, json.dumps(payload), due, kind, target or "", now, now),
                )
            else:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO capture_queue "
                    "(idem_key,payload,status,attempts,next_attempt_at,kind,target,created_at,"
                    "updated_at) VALUES (?,?,'pending',0,?,?,?,?,?)",
                    (key, json.dumps(payload), due, kind, target or "", now, now),
                )
            return cur.rowcount > 0
        finally:
            conn.close()

    # ---- lease (drain worker claims due rows, D-10) ------------------------
    def lease_one(self, *, lease_s: float = 120.0, now: Optional[float] = None,
                  kinds: Optional[tuple] = None,
                  target: Optional[str] = None,
                  one_per_session: bool = False) -> Optional[Dict[str, Any]]:
        """Atomically claim ONE due pending row -> inflight with a lease. Returns the row dict
        or None. Uses BEGIN IMMEDIATE so two concurrent drainers never claim the same row
        (the SQLite equivalent of FOR UPDATE SKIP LOCKED for a single-writer-at-a-time claim).
        kinds: restrict the claim to these row kinds (None = any).
        target: restrict the claim to rows for this mem0 host (None = any host).
        one_per_session: pass over a turn while another turn of its session is inflight for the
        same host, so parallel workers send one session's turns one after the other."""
        now = time.time() if now is None else now
        kind_sql, kind_args = self._scope_clause(kinds, target)
        if one_per_session:
            kind_sql += (
                " AND NOT (kind='turn' AND EXISTS (SELECT 1 FROM capture_queue b WHERE "
                "b.status='inflight' AND b.kind='turn' AND b.target=capture_queue.target AND "
                "json_extract(b.payload,'$.session_id') IS "
                "json_extract(capture_queue.payload,'$.session_id')))")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM capture_queue WHERE status='pending' AND next_attempt_at<=?"
                f"{kind_sql} ORDER BY next_attempt_at ASC LIMIT 1",
                (now, *kind_args),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            conn.execute(
                "UPDATE capture_queue SET status='inflight', leased_until=?, model_verdict=NULL, updated_at=? "
                "WHERE idem_key=?",
                (now + lease_s, now, row["idem_key"]),
            )
            conn.execute("COMMIT")
            d = dict(row)
            d["status"] = "inflight"
            d["leased_until"] = now + lease_s
            d["payload"] = json.loads(d["payload"])
            return d
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def record_verdict(self, key: str, verdict: str, *, now: Optional[float] = None) -> None:
        """Stamp the durable model_verdict ('ok'|'fault') the moment a model call returns,
        BEFORE anything else (D-10). A crash after this but before mark_done is caught by the
        reaper as a model-fault (attempts++); a crash BEFORE this is environmental (no ++)."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE capture_queue SET model_verdict=?, updated_at=? WHERE idem_key=?",
                (verdict, now, key),
            )
        finally:
            conn.close()

    def mark_add_committed(self, key: str, *, now: Optional[float] = None) -> None:
        """Set a STICKY flag (survives re-leasing, unlike model_verdict which lease_one clears) the
        instant a server add() has committed. The drainer uses it to know a remote row may exist even
        after a crash+reap reset attempts to 0, so an idem-check failure on a later lease never
        dead-letters and abandons a possibly-secret-bearing written row."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE capture_queue SET add_committed=1, updated_at=? WHERE idem_key=?",
                (now, key),
            )
        finally:
            conn.close()

    def mark_done(self, key: str, *, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE capture_queue SET status='done', leased_until=NULL, updated_at=? WHERE idem_key=?",
                (now, key),
            )
        finally:
            conn.close()

    def mark_retry(self, key: str, *, backoff_s: float, error: str = "", max_attempts: int = 5,
                   now: Optional[float] = None) -> str:
        """A real model-fault outcome: ++attempts, schedule a retry, or dead-letter at the cap.
        Returns the new status ('pending'|'dead')."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT attempts FROM capture_queue WHERE idem_key=?", (key,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            if attempts >= max_attempts:
                conn.execute(
                    "UPDATE capture_queue SET status='dead', attempts=?, leased_until=NULL, "
                    "last_error=?, updated_at=? WHERE idem_key=?",
                    (attempts, error[:500], now, key),
                )
                conn.execute("COMMIT")
                return "dead"
            conn.execute(
                "UPDATE capture_queue SET status='pending', attempts=?, next_attempt_at=?, "
                "leased_until=NULL, last_error=?, updated_at=? WHERE idem_key=?",
                (attempts, now + backoff_s, error[:500], now, key),
            )
            conn.execute("COMMIT")
            return "pending"
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def mark_outage_retry(self, key: str, *, backoff_s: float, error: str = "",
                          now: Optional[float] = None) -> str:
        """The store answered 502/503 (its embedder or another upstream is down): requeue WITHOUT
        ++attempts, so an outage cannot spend the budget a later pre-send failure dead-letters on.
        Sets the sticky add_committed (the add may have partly committed), so a later idem-check
        failure never treats the row as unwritten. Always returns 'pending'."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE capture_queue SET status='pending', next_attempt_at=?, leased_until=NULL, "
                "add_committed=1, last_error=?, updated_at=? WHERE idem_key=?",
                (now + backoff_s, error[:500], now, key),
            )
        finally:
            conn.close()
        return "pending"

    def mark_scrub_retry(self, key: str, *, backoff_s: float, error: str = "",
                         now: Optional[float] = None) -> str:
        """A POST-WRITE SCRUB failure: the add already succeeded but the row's scrub couldn't be
        proven clean. Unlike mark_retry, this NEVER dead-letters — abandoning the row would leave a
        secret-bearing memory live/recallable with no automatic scrub path (a scrub is cheap +
        idempotent, so retrying forever is safe). ++attempts and reschedule as pending. Always
        returns 'pending'."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT attempts FROM capture_queue WHERE idem_key=?", (key,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            conn.execute(
                "UPDATE capture_queue SET status='pending', attempts=?, next_attempt_at=?, "
                "leased_until=NULL, last_error=?, updated_at=? WHERE idem_key=?",
                (attempts, now + backoff_s, error[:500], now, key),
            )
            conn.execute("COMMIT")
            return "pending"
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # ---- reaper (D-10): expired-lease inflight rows -> pending -------------
    def reap(self, *, now: Optional[float] = None, backoff_s: float = 30.0,
             max_attempts: int = 5, exclude: Collection[str] = ()) -> Dict[str, int]:
        """Sweep inflight rows whose lease expired. If a model_verdict='fault' is recorded, it
        was a real model fault -> treat as a retry (++attempts, may dead-letter). If NO verdict
        (or 'ok' with no mark_done -> shouldn't happen but treat safe), it's an environmental
        orphan (crash before/at the model call) -> back to pending WITHOUT ++attempts (no
        poison-loop). A row that a delete held is removed: its process died, the store may have
        deleted the memory, and sending the row would bring it back. exclude: keys a live worker of
        this process still holds. Returns counts."""
        now = time.time() if now is None else now
        counts = {"requeued_env": 0, "requeued_fault": 0, "dead": 0, "dropped": 0}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT idem_key, attempts, model_verdict FROM capture_queue "
                "WHERE status='inflight' AND leased_until IS NOT NULL AND leased_until<?",
                (now,),
            ).fetchall()
            for r in rows:
                if r["idem_key"] in exclude:
                    continue
                if (r["model_verdict"] or "").startswith(_DELETE):
                    self._drop_held(conn, r["idem_key"], r["model_verdict"], now)
                    counts["dropped"] += 1
                elif r["model_verdict"] == "fault":
                    attempts = r["attempts"] + 1
                    if attempts >= max_attempts:
                        conn.execute(
                            "UPDATE capture_queue SET status='dead', attempts=?, leased_until=NULL, "
                            "last_error='reaped: model fault, budget exhausted', updated_at=? WHERE idem_key=?",
                            (attempts, now, r["idem_key"]),
                        )
                        counts["dead"] += 1
                    else:
                        conn.execute(
                            "UPDATE capture_queue SET status='pending', attempts=?, next_attempt_at=?, "
                            "leased_until=NULL, updated_at=? WHERE idem_key=?",
                            (attempts, now + backoff_s, now, r["idem_key"]),
                        )
                        counts["requeued_fault"] += 1
                else:
                    # environmental orphan: no model verdict -> attempts NOT incremented
                    conn.execute(
                        "UPDATE capture_queue SET status='pending', next_attempt_at=?, "
                        "leased_until=NULL, updated_at=? WHERE idem_key=?",
                        (now, now, r["idem_key"]),
                    )
                    counts["requeued_env"] += 1
            conn.execute("COMMIT")
            return counts
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _drop_held(conn: sqlite3.Connection, key: str, held: str, now: float) -> None:
        """Ledger line first: a crash in between writes it twice, never not at all."""
        by = json.loads(held[len(_DELETE):])
        logger.error("a delete of %s died before its answer; the queued save of it is dropped", key)
        try:
            append_ledger(by["ledger"], {"ts": now, "agent_id": by["agent_id"], "op": "delete", "mode": "id", "id": key,
                                         "queued_save_dropped": True, "outcome": "unknown",
                                         "error": "the process died before the store's answer"})
        except OSError as e:  # e.g. that profile is gone; the row must still never be sent
            logger.error("no ledger line for the dropped save of %s: %s", key, e)
        conn.execute("DELETE FROM capture_queue WHERE idem_key=?", (key,))

    @staticmethod
    def _scope_clause(kinds: Optional[tuple], target: Optional[str] = None):
        """SQL restricting rows to the given kinds and to one target mem0 host. The queue file is
        shared by every profile on the machine, and a worker can only land a row in its own host.
        A row with no target (queued before targets were recorded) is any host's."""
        sql, args = "", ()
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += tuple(kinds)
        if target is not None:
            sql += " AND (target='' OR target=?)"
            args += (target,)
        return sql, args

    # ---- observability -----------------------------------------------------
    def counts(self, *, kinds: Optional[tuple] = None,
               target: Optional[str] = None) -> Dict[str, int]:
        kind_sql, kind_args = self._scope_clause(kinds, target)
        where = f" WHERE 1=1{kind_sql}" if kind_sql else ""
        conn = self._connect()
        try:
            out = {s: 0 for s in _VALID_STATUS}
            for r in conn.execute(
                    f"SELECT status, COUNT(*) c FROM capture_queue{where} GROUP BY status", kind_args):
                out[r["status"]] = r["c"]
            return out
        finally:
            conn.close()

    def purge_done(self, *, older_than_s: float = 86400.0, now: Optional[float] = None) -> int:
        """TTL cleanup of completed rows (D-15: the raw payload should not linger)."""
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM capture_queue WHERE status='done' AND updated_at<?",
                (now - older_than_s,),
            )
            return cur.rowcount
        finally:
            conn.close()
