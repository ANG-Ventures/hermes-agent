"""Profile-local durable audit ledger for cron execution attempts.

The ledger records what is known about each attempt; it is not a retry queue. Interrupted attempts
become ``unknown`` only after their owner process is proved gone — a start-time reading that fails
to match the claim-time fingerprint is not proof of death. Terminal states are immutable.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now
from cron.constants import CLAIM_TTL_INACTIVITY_HEADROOM
from cron import run_outcome
from hermes_cli.observability.shared_metrics_gateway import record_cron_finish

logger = logging.getLogger(__name__)

# Optional test override. Production resolves the path at transaction time so dashboard operations
# that temporarily enter another profile cannot leak that profile's records into the import-time
# home.
EXECUTIONS_FILE: Optional[Path] = None
MAX_TERMINAL_EXECUTIONS = 1000
# A failed run stays readable this long whatever the fleet-wide cap says: on a busy host the cap
# holds about 20 minutes of runs, so ``hermes cron runs`` had lost a morning's failures by mid-morning.
FAILED_EXECUTION_RETENTION = timedelta(days=1)
HANDOFF_ADOPTION_GRACE_SECONDS = 30.0
# Floor for the live-owner stale-claim bound (#115692); see _live_owner_stale_after_seconds.
LIVE_OWNER_STALE_CLAIM_FLOOR_SECONDS = 7200.0
# ``cancelled``: an operator stopped the run (``hermes cron cancel``, removing the job mid-run).
# ``missed``: never started — one row books every occurrence the scheduler skipped past.
_TERMINAL_STATES = ("completed", "failed", "unknown", "cancelled", "missed")
_STATUS_CHECK = "('claimed','running','completed','failed','unknown','cancelled','missed')"
# Outcomes the attempt's own firer booked: receipt recovery, the external-worker waiter and the
# dead-owner sweep must treat these as final, never replay or re-book them.
FIRER_FINISHED_STATES = frozenset({"completed", "failed", "cancelled"})
# Every write on this file waits out another writer this long before raising ``database is
# locked``. The gateway and each restart-safe worker share the file, and a burst of synchronous
# commits can hold the lock past ``open_db``'s 5 s default: the dispatch receipt then failed (the
# occurrence was not run that tick) and a finished run's receipt was booked ``failed``. One
# adoption grace, so gateway writes get the same budget as the worker's adoption retry.
LEDGER_BUSY_TIMEOUT_MS = int(HANDOFF_ADOPTION_GRACE_SECONDS * 1000)
_lock = threading.RLock()
_PROCESS_ID = uuid.uuid4().hex


# --- executions ledger --------------------------------------------------------------------------

def _ledger_path() -> Path:
    return EXECUTIONS_FILE or (get_hermes_home().resolve() / "cron" / "executions.db")


def ledger_path() -> Path:
    """Absolute, resolved path of this process's executions ledger."""
    return _ledger_path().resolve()


def _connect(*, path: Optional[Path] = None, shared: bool = False) -> sqlite3.Connection:
    # Late imports: a scheduler daemon that outlives an on-disk upgrade already has the OLD
    # ``hermes_cli.sqlite_util`` / ``cron.jobs`` cached, so new names must be resolved at call time,
    # not at import time (the guarantee cron/ledger.py used to carry, see e24c8499).
    from cron.jobs import _ensure_cron_dir
    from hermes_cli.sqlite_util import open_db

    path = path or _ledger_path()
    _ensure_cron_dir(path.parent)
    return open_db(path, db_label="cron/executions.db", busy_timeout_ms=LEDGER_BUSY_TIMEOUT_MS,
                   synchronous_full=True, check_same_thread=not shared, initialize=_initialize_schema)


# One long-lived connection per ledger file per process (t_e92870f8). Opening per call cost a
# connect + WAL probe + config deepcopy, and closing the last connection to a WAL database runs a
# checkpoint: ~50 ms of a ~80-100 ms claim, 4 ledger transactions per claim, all under ``_lock``.
# The connection is only used under ``_lock`` (so one thread at a time), keyed by path because one
# process ticks many profile homes, and re-opened when the file was replaced (a restore must not
# write into an unlinked inode), after a fork, or after any SQLite error.
# Bounded so homes that left the ticked set (and test tmp dirs) do not pin fds forever.
# path -> (connection, owning pid, (st_dev, st_ino) at open)
MAX_SHARED_CONNECTIONS = 16
_shared: dict[str, tuple] = {}
_depth = threading.local()


def _file_identity(path: Path) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _drop_shared(key: str) -> None:
    entry = _shared.pop(key, None)
    if entry is not None and entry[1] == os.getpid():
        try:
            entry[0].close()
        except sqlite3.Error:
            pass


def _shared_connection(path: Path) -> sqlite3.Connection:
    """The process's connection to *path* (caller holds ``_lock``)."""
    key = str(path)
    entry = _shared.get(key)
    if entry is not None:
        conn, pid, ident = entry
        if pid == os.getpid() and ident is not None and _file_identity(path) == ident:
            return conn
        if pid != os.getpid():
            _shared.pop(key, None)  # a forked child must never close or use its parent's handle
        else:
            _drop_shared(key)
    conn = _connect(path=path, shared=True)
    while len(_shared) >= MAX_SHARED_CONNECTIONS:  # oldest first: dicts keep insertion order
        _drop_shared(next(iter(_shared)))
    _shared[key] = (conn, os.getpid(), _file_identity(path))
    return conn


def close_shared_connections() -> None:
    """Close this process's cached ledger connections (tests, shutdown)."""
    with _lock:
        for key in list(_shared):
            _drop_shared(key)


def _initialize_schema(conn: sqlite3.Connection) -> None:
    from hermes_cli.sqlite_util import add_column_if_missing

    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS executions (
             id TEXT PRIMARY KEY,
             job_id TEXT NOT NULL,
             source TEXT NOT NULL,
             process_id TEXT NOT NULL,
             pid INTEGER NOT NULL,
             process_started_at INTEGER,
             status TEXT NOT NULL CHECK(status IN
               {_STATUS_CHECK}),
             handoff_pending INTEGER NOT NULL DEFAULT 0,
             handoff_started_at REAL,
             claimed_at TEXT NOT NULL,
             started_at TEXT,
             finished_at TEXT,
             error TEXT
           )"""
    )
    _widen_status_check(conn)
    add_column_if_missing(
        conn, "executions", "handoff_pending",
        "handoff_pending INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "executions", "handoff_started_at", "handoff_started_at REAL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_job_claimed "
        "ON executions(job_id, claimed_at DESC, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_status_claimed "
        "ON executions(status, claimed_at DESC, id DESC)"
    )
    add_column_if_missing(conn, "executions", "delivery_outcome", "delivery_outcome TEXT")
    add_column_if_missing(conn, "executions", "scheduled_instant", "scheduled_instant TEXT")
    # Scheduler-owned script receipt (t_9a759526): the script child the scheduler spawned for this
    # attempt, its start fingerprint, and sha256 of its run token (the raw token stays in the
    # child's env only). Read by kanban_identity.cron_comment_receipt; NULL for every job that
    # does not opt in with ``kanban_comment_receipt: true``.
    add_column_if_missing(conn, "executions", "script_pid", "script_pid INTEGER")
    add_column_if_missing(conn, "executions", "script_started_at", "script_started_at INTEGER")
    add_column_if_missing(conn, "executions", "script_token_sha256", "script_token_sha256 TEXT")
    add_column_if_missing(conn, "executions", "progress_at", "progress_at TEXT")
    # How the attempt's script ended (cron/run_outcome.py); NULL for an attempt that ran no no_agent script.
    add_column_if_missing(conn, "executions", "outcome_kind", "outcome_kind TEXT")
    add_column_if_missing(conn, "executions", "exit_code", "exit_code INTEGER")
    add_column_if_missing(conn, "executions", "cut_by", "cut_by TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_occurrence "
        "ON executions(job_id, scheduled_instant) WHERE status='completed'"
    )

    # Older processes may still finish attempts during a rolling upgrade. Queue their writes
    # in SQLite too; the next pruning transaction consumes only these newly completed ids.
    conn.execute("CREATE TABLE IF NOT EXISTS execution_proof_pending (id TEXT PRIMARY KEY)")
    for event in ("INSERT", "UPDATE OF status"):
        name = "insert" if event == "INSERT" else "update"
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS execution_proof_{name} AFTER {event} ON executions "
            "WHEN NEW.status='completed' BEGIN "
            "INSERT OR IGNORE INTO execution_proof_pending(id) VALUES (NEW.id); END"
        )
    # Publish the exemption column and its backfill atomically across process openers.
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if add_column_if_missing(conn, "executions", "rewind_proof",
                                 "rewind_proof INTEGER NOT NULL DEFAULT 0"):
            conn.executemany("UPDATE executions SET rewind_proof=1 WHERE id=?",
                             [(i,) for i in _rewind_proof_ids(conn)])
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_executions_rewind_proof "
        "ON executions(job_id) WHERE rewind_proof=1"
    )
    # ``_v2``: the predicates cover ``cancelled``/``missed``. SQLite only uses a partial index whose
    # predicate the query repeats, so a process still running the older code keeps creating and
    # reading its own three-status pair under the old names instead of failing on these.
    # ``prunable`` is ``_v3``: failed rows left it for an index of their own, so pruning never walks
    # the day of failures it keeps. ``_v2`` stays in a ledger that has it, for the same reason.
    for name, predicate in (
        ("terminal_finish_v2", "status IN ('completed','failed','unknown','cancelled','missed')"),
        ("prunable_finish_v3", "status IN ('completed','unknown','cancelled','missed') AND rewind_proof=0"),
    ):
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_executions_{name} ON executions "
            "(julianday(finished_at) DESC, finished_at DESC, julianday(claimed_at) DESC, "
            f"claimed_at DESC, id DESC) WHERE {predicate}"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_failed_finish "
        "ON executions(coalesce(julianday(finished_at), 0)) WHERE status='failed'"
    )


# What each thread's ledger transaction is doing right now, and who holds ``_lock``: the script
# runner's watchdog reads both when a tick trips (t_302ab1e8). Four trips in 36 h all stopped in
# this function with nothing saying whether the tick waited on ``_lock`` or on SQLite.
# thread ident -> [caller label, stage, tx start (monotonic), stage start (monotonic)].
_inflight: dict[int, list[Any]] = {}
# (thread name, caller label, held since (monotonic)) of the ``_lock`` owner, or None.
_lock_holder: Optional[tuple] = None
LEDGER_LOCK_WAIT_NOTE_S = 0.1


def ledger_activity() -> dict[str, Any]:
    """Snapshot of ``_inflight`` and ``_lock_holder`` with ages in seconds. Never raises."""
    now = time.monotonic()
    names = {t.ident: t.name for t in threading.enumerate()}
    holder = _lock_holder
    return {
        "inflight": {
            names.get(ident, f"thread-{ident}"): {
                "label": s[0], "stage": s[1], "tx_s": round(now - s[2], 3),
                "stage_s": round(now - s[3], 3)}
            for ident, s in _inflight.copy().items()},  # dict.copy is atomic under the GIL
        "lock_holder": None if holder is None else {
            "thread": holder[0], "label": holder[1], "held_s": round(now - holder[2], 3)},
    }


def _stage(state: list[Any], stage: str) -> None:
    state[1], state[3] = stage, time.monotonic()


def _widen_status_check(conn: sqlite3.Connection) -> None:
    """Rebuild a ledger created before ``cancelled``/``missed`` existed: SQLite cannot alter a
    CHECK constraint in place. Copies every column the old table has; runs once per file, and
    re-reads the schema under the write lock so two processes opening it together rebuild once."""
    def current_sql() -> Optional[str]:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='executions'").fetchone()
        return row[0] if row is not None else None

    if "'missed'" in (current_sql() or "'missed'"):
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        old_sql = current_sql() or "'missed'"
        if "'missed'" not in old_sql:
            columns = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(executions)"))
            # Fork: DROP TABLE takes the indexes with it, and a process still running the older code
            # names its own (``INDEXED BY idx_executions_prunable_finish``) in every finish_execution.
            indexes = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='executions' "
                "AND sql IS NOT NULL")]
            conn.execute("ALTER TABLE executions RENAME TO executions_pre_widen")
            conn.execute(old_sql.replace("'unknown')", "'unknown','cancelled','missed')", 1))
            conn.execute(
                f"INSERT INTO executions ({columns}) SELECT {columns} FROM executions_pre_widen")
            conn.execute("DROP TABLE executions_pre_widen")
            for index_sql in indexes:
                conn.execute(index_sql)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    global _lock_holder
    from cron.lanes import caller_section_label, record_lock_wait
    from hermes_cli.sqlite_util import transaction

    label = caller_section_label(sys._getframe(1))
    ident = threading.get_ident()
    started = time.monotonic()
    state = _inflight[ident] = [label, "lock_wait", started, started]
    try:
        with _lock:
            waited = time.monotonic() - started
            if waited >= LEDGER_LOCK_WAIT_NOTE_S:
                record_lock_wait(f"ledger_lock:{label}", waited)
            prev, _lock_holder = _lock_holder, (threading.current_thread().name, label,
                                                time.monotonic())
            depth = getattr(_depth, "n", 0)
            _depth.n = depth + 1
            try:
                _stage(state, "connect")
                if depth:
                    # Re-entered from inside a ledger transaction on this thread: the shared
                    # connection's transaction belongs to the outer caller, so use a private one.
                    with transaction(_connect()) as conn:
                        _stage(state, "body")
                        yield conn
                        _stage(state, "commit")
                else:
                    path = _ledger_path()
                    conn = _shared_connection(path)
                    try:
                        with conn:  # commit on success, roll back on error; stays open
                            _stage(state, "body")
                            yield conn
                            _stage(state, "commit")
                    except sqlite3.Error:
                        _drop_shared(str(path))
                        raise
            finally:
                _depth.n = depth
                _lock_holder = prev
    finally:
        if _inflight.get(ident) is state:
            _inflight.pop(ident, None)


def _fetch(conn: sqlite3.Connection, execution_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
    return _public_record(row) if row is not None else None


def _public_record(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record.pop("rewind_proof", None)  # retention bookkeeping is not part of the audit API
    return record


def _emit_execution_state(
    record: Optional[dict[str, Any]], *, delivery_outcome: Optional[str] = None
) -> None:
    """Project durable state to monitoring without affecting ledger behavior."""
    try:
        from agent.monitoring.cron_health import emit_execution_state

        emit_execution_state(record, delivery_outcome=delivery_outcome)
    except Exception:
        pass


def _process_start_time(pid: int) -> Optional[int]:
    try:
        from gateway.status import get_process_start_time
        return get_process_start_time(pid)
    except Exception:
        return None


def _owner_is_live(pid: int, started_at: Optional[int]) -> bool:
    try:
        from gateway.status import _pid_exists
        if not _pid_exists(pid):
            return False
    except Exception:
        return True  # fail safe: inability to prove death must not rewrite state
    if started_at is None:
        return pid == os.getpid()
    current = _process_start_time(pid)
    if current is None:
        return True  # cannot compare -> cannot prove death; a misread must not rewrite state
    # Drifted same-host readings (#117505) are not proof of death; a live misread is still
    # bounded by the stale-claim sweep below.
    from gateway.status import start_time_fingerprints_match
    return start_time_fingerprints_match(started_at, current)


def _lane_peer(pid: int, started_at: Optional[int]) -> bool:
    """``cron.lanes.lane_peer`` for the home that owns this ledger; any failure is False."""
    try:
        from cron.lanes import lane_peer

        path = EXECUTIONS_FILE or (get_hermes_home().resolve() / "cron" / "executions.db")
        return lane_peer(pid, started_at, Path(path).parent.parent)
    except Exception:
        return False


def _live_owner_stale_after_seconds() -> Optional[float]:
    """Age past which a claimed/running row with a LIVE owner is treated as wedged.

    Derived from the existing knobs, never a bare wall-clock constant:
    ``max(3 × HERMES_CRON_TIMEOUT, cron script timeout, 7200)``. Returns ``None`` (never reclaim
    live owners — today's behaviour) when the inactivity timeout is 0/unlimited or not a finite
    positive number: with no bound to derive from, fail closed.
    """
    from cron.scheduler import _cron_inactivity_seconds
    from cron.scheduler_script import _get_script_timeout

    inactivity = float(_cron_inactivity_seconds())
    if not math.isfinite(inactivity) or inactivity <= 0:
        return None
    return max(
        inactivity * CLAIM_TTL_INACTIVITY_HEADROOM,
        float(_get_script_timeout()),
        LIVE_OWNER_STALE_CLAIM_FLOOR_SECONDS,
    )


def _claim_age_seconds(claimed_at: str) -> float:
    """Seconds since ``claimed_at`` (NOT NULL, always the aware ISO string from hermes_time.now)."""
    return (_hermes_now() - datetime.fromisoformat(claimed_at)).total_seconds()


def _stale_age_seconds(claimed_at: str, progress_at: Optional[str]) -> float:
    """Seconds since the owner last proved it was making progress.

    A wedged worker (#115692) stops stamping ``progress_at``; a long but healthy run keeps
    stamping it, so the derived stale bound measures silence, not run length. Rows written
    before the column existed have no stamp and fall back to claim age.
    """
    return _claim_age_seconds(progress_at or claimed_at)


def touch_execution_progress(execution_id: str) -> bool:
    """Stamp ``progress_at`` on a running attempt this process owns. Returns False when the row
    is no longer ours or no longer running (the caller treats that as informational only)."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET progress_at=?
               WHERE id=? AND status IN ('claimed','running') AND process_id=? AND pid=?""",
            (now, execution_id, _PROCESS_ID, os.getpid()),
        )
        return cur.rowcount == 1


def _rewind_proof_ids(conn: sqlite3.Connection) -> list[str]:
    """Per job, the newest completion the occurrence readers accept as proof (``proves_slot``).

    Chosen with the readers' own predicate, not by ``scheduled_instant`` alone: a poisoned
    completion (recorded long before the future slot it claims) would otherwise hold the
    exemption while the valid watermark for today's slot aged out, and a rewound store would then
    re-run work that genuinely completed."""
    from cron.occurrences import proves_slot, scheduled_instant

    keep: dict[str, str] = {}
    rows = conn.execute(
        "SELECT id, job_id, scheduled_instant, finished_at, claimed_at FROM executions "
        "WHERE status='completed' AND scheduled_instant IS NOT NULL "
        "ORDER BY job_id, julianday(scheduled_instant) DESC, id DESC"
    ).fetchall()
    for row in rows:
        if row["job_id"] in keep:
            continue
        slot = scheduled_instant(row["scheduled_instant"])
        if slot is not None and proves_slot(row["finished_at"] or row["claimed_at"], slot):
            keep[row["job_id"]] = row["id"]
    return list(keep.values())


def _advance_rewind_proof(conn: sqlite3.Connection, execution_id: str) -> None:
    from cron.occurrences import proves_slot, scheduled_instant

    row = _fetch(conn, execution_id)
    if row is None:  # an older process may already have pruned this pending completion
        return
    slot = scheduled_instant(row["scheduled_instant"])
    if slot is None or not proves_slot(row["finished_at"] or row["claimed_at"], slot):
        return
    incumbent = conn.execute(
        "SELECT id FROM executions WHERE job_id=? AND rewind_proof=1", (row["job_id"],)
    ).fetchone()
    if incumbent is not None:
        winner = conn.execute(
            "SELECT id FROM executions WHERE id IN (?,?) "
            "ORDER BY julianday(scheduled_instant) DESC, id DESC LIMIT 1",
            (execution_id, incumbent["id"]),
        ).fetchone()
        if winner["id"] != execution_id:
            return
        conn.execute("UPDATE executions SET rewind_proof=0 WHERE id=?", (incumbent["id"],))
    conn.execute("UPDATE executions SET rewind_proof=1 WHERE id=?", (execution_id,))


def _prune_unlocked(conn: sqlite3.Connection) -> None:
    # Each job's newest VALID completed occurrence survives the cap: it is the proof
    # completed_occurrence()/rewound_watermark() read when jobs.json is rewound to an older
    # snapshot. The cap is fleet-wide (~1.5 h of history on a busy host), so without this a daily
    # job's morning run was gone by evening and a rewound store re-fired it (2026-10-05 22:44,
    # 402 catch-ups).
    pending = conn.execute("SELECT id FROM execution_proof_pending ORDER BY id").fetchall()
    for row in pending:
        _advance_rewind_proof(conn, row["id"])
    conn.execute("DELETE FROM execution_proof_pending")
    cap = max(0, int(MAX_TERMINAL_EXECUTIONS))
    # In UTC: subtracting from a local time counts wall-clock hours, 23 real ones across a DST start.
    cutoff = (_hermes_now().astimezone(timezone.utc) - FAILED_EXECUTION_RETENTION).isoformat()
    outside_cap = (
        "id NOT IN (SELECT id FROM executions "
        "WHERE status IN ('completed','failed','unknown','cancelled','missed') "
        "ORDER BY julianday(finished_at) DESC, finished_at DESC, "
        "julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT ?)"
    )
    # Indexed scans visit at most cap retained rows plus non-proof rows actually deleted,
    # even when thousands of old per-job proofs survive outside the history cap.
    conn.execute(
        "DELETE FROM executions WHERE id IN ("
        "SELECT id FROM executions INDEXED BY idx_executions_failed_finish "
        "WHERE status='failed' AND coalesce(julianday(finished_at), 0) < julianday(?) "
        f"AND {outside_cap})", (cutoff, cap),
    )
    # The newest attempt of a job whose failure is kept stays with it: without it a later good run
    # aged out first and ``latest_execution`` called the job failed.
    conn.execute(
        "DELETE FROM executions WHERE id IN ("
        "SELECT id FROM executions AS e INDEXED BY idx_executions_prunable_finish_v3 "
        "WHERE status IN ('completed','unknown','cancelled','missed') AND rewind_proof=0 "
        f"AND {outside_cap} "
        "AND (NOT EXISTS (SELECT 1 FROM executions f WHERE f.job_id=e.job_id AND f.status='failed') "
        "OR EXISTS (SELECT 1 FROM executions n WHERE n.job_id=e.job_id "
        "AND (julianday(n.claimed_at), n.claimed_at, n.id) "
        "> (julianday(e.claimed_at), e.claimed_at, e.id))))", (cap,),
    )


# ``hermes cron run --wait``: runs in the CLI, holds no fire claim and takes no scheduled slot. Its own source, because
# a ``direct`` row can be a claimed fire that recovery must still book.
HAND_RUN_SOURCE = "hand"


def is_hand_run(record: Optional[dict[str, Any]]) -> bool:
    """A hand run that did not finish keeps its ledger row and changes nothing on the job: the schedule is still owed."""
    return record is not None and record.get("source") == HAND_RUN_SOURCE


def receipt_identity(execution_id: str) -> dict[str, Any]:
    """What a receipt about to be written keeps of its ledger row, as retention can prune the row first: who started
    the run, and the slot it is for. Best-effort: a ledger that cannot be read must not cost the run its receipt."""
    try:
        row = get_execution(execution_id) or {}
    except (sqlite3.Error, OSError):
        row = {}
    return {"hand_run": is_hand_run(row), **{key: row.get(key) for key in ("claimed_at", "scheduled_instant")}}


def started_by_hand(execution_id: str) -> bool:
    return receipt_identity(execution_id)["hand_run"]


# A fire that lost the claim to a live run: its receipt says that it was asked for, not that it ran.
CLAIM_NOT_ACQUIRED = "Fire claim was not acquired"
CLAIM_LOST = "Fire claim lost; execution was not started."
# Parameters: HAND_RUN_SOURCE, CLAIM_NOT_ACQUIRED, CLAIM_LOST.
_HELD_A_CLAIM = "source != ? AND NOT (status='failed' AND coalesce(error, '') IN (?, ?))"


def is_refused(record: dict[str, Any]) -> bool:
    return record.get("status") == "failed" and record.get("error") in (CLAIM_NOT_ACQUIRED, CLAIM_LOST)


def create_execution(
    job_id: str, *, source: str, scheduled_instant: Optional[str] = None,
) -> dict[str, Any]:
    """Persist a claimed attempt before executor/provider dispatch."""
    from cron.occurrences import scheduled_instant as canonical_instant

    now = _hermes_now().isoformat()
    execution_id = uuid.uuid4().hex
    pid = os.getpid()
    with _transaction() as conn:
        conn.execute(
            """INSERT INTO executions
               (id, job_id, source, process_id, pid, process_started_at,
                status, claimed_at, scheduled_instant)
               VALUES (?, ?, ?, ?, ?, ?, 'claimed', ?, ?)""",
            (execution_id, str(job_id), str(source), _PROCESS_ID, pid,
             _process_start_time(pid), now, canonical_instant(scheduled_instant)),
        )
        record = _fetch(conn, execution_id)
    assert record is not None
    _emit_execution_state(record)
    return record


def set_execution_occurrence(execution_id: str, instant: Optional[str]) -> None:
    """Bind the store-claimed snapshot before a provider hands it to a worker."""
    from cron.occurrences import scheduled_instant

    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE executions SET scheduled_instant=? WHERE id=? AND status='claimed' "
            "AND handoff_pending=0 AND process_id=? AND pid=?",
            (scheduled_instant(instant), execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Cron occurrence could not be bound before dispatch")


def mark_execution_handoff_pending(execution_id: str) -> Optional[dict[str, Any]]:
    """Fence restart recovery while an external worker is adopting a claim."""
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET handoff_pending=1, handoff_started_at=?
               WHERE id=? AND status='claimed'
                 AND process_id=? AND pid=?""",
            (time.time(), execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def adopt_claimed_execution(execution_id: str) -> Optional[dict[str, Any]]:
    """Atomically transfer and start an attempt in its worker process.

    The dispatching gateway creates the row before spawning a restart-safe
    worker.  Adoption is the single ``claimed`` → ``running`` gate: only the
    winner may acknowledge ownership or run side effects.
    """
    pid = os.getpid()
    process_started_at = _process_start_time(pid)
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET process_id=?, pid=?, process_started_at=?,
                   status='running', started_at=?, handoff_pending=0,
                   handoff_started_at=NULL
               WHERE id=? AND status='claimed' AND handoff_pending=1""",
            (_PROCESS_ID, pid, process_started_at, now, execution_id),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def mark_execution_running(execution_id: str) -> Optional[dict[str, Any]]:
    """Transition one claimed attempt to running exactly once."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET status='running', started_at=?, handoff_pending=0,
                   handoff_started_at=NULL
               WHERE id=? AND status='claimed' AND handoff_pending=0
                 AND process_id=? AND pid=?""",
            (now, execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def begin_script_receipt(execution_id: str, job_id: str, *, token_sha256: str) -> bool:
    """Announce a script receipt BEFORE the child is spawned (Prism dc3374f870f1).

    Stores only sha256(run token) on this job's ``running`` attempt, so a comment the child posts
    before :func:`record_script_receipt` lands can find the attempt and wait for the pid
    (:func:`find_script_receipt` ``wait_seconds``) instead of reading as unverified. A pending
    row (pid NULL) proves nothing on its own. Written once; False when the row does not qualify.
    """
    if not token_sha256:
        return False
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET script_token_sha256=?
               WHERE id=? AND job_id=? AND status='running'
                 AND script_token_sha256 IS NULL AND script_pid IS NULL""",
            (str(token_sha256), str(execution_id), str(job_id)),
        )
        return cur.rowcount == 1


def record_script_receipt(
    execution_id: str, job_id: str, *, pid: int, token_sha256: str,
) -> bool:
    """Bind the script child the scheduler just spawned to its running attempt, once.

    Written only by the scheduler right after ``Popen`` (cron/scheduler_script.py), for a job
    that opts in. The row must be this job's ``running`` attempt with no child recorded yet and no
    other token announced (:func:`begin_script_receipt`), so a receipt is never rebound to another
    child or written onto a finished attempt. Returns False (no receipt; the script still runs)
    when the row does not qualify or the child's start time cannot be read; in the latter case
    the pending row is closed with ``script_pid=0`` so a waiting comment stops at once.
    """
    if not token_sha256:
        return False
    started = _process_start_time(int(pid))
    with _transaction() as conn:
        if started is None:
            conn.execute(
                """UPDATE executions SET script_pid=0
                   WHERE id=? AND job_id=? AND script_token_sha256=? AND script_pid IS NULL""",
                (str(execution_id), str(job_id), str(token_sha256)),
            )
            return False
        cur = conn.execute(
            """UPDATE executions
               SET script_pid=?, script_started_at=?, script_token_sha256=?
               WHERE id=? AND job_id=? AND status='running' AND script_pid IS NULL
                 AND (script_token_sha256 IS NULL OR script_token_sha256=?)""",
            (int(pid), int(started), str(token_sha256), str(execution_id), str(job_id),
             str(token_sha256)),
        )
        return cur.rowcount == 1


SCRIPT_RECEIPT_POLL_S = 0.05


def find_script_receipt(
    token_sha256: str, *, wait_seconds: float = 0.0, path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Read-only: the one attempt whose recorded script token digest is ``token_sha256``.

    Returns ``{id, job_id, status, script_pid, script_started_at}`` or None (no ledger, a ledger
    without the receipt columns, no row, or more than one). Never creates or migrates the
    ledger. With ``wait_seconds`` it keeps reading while the row is ``running`` with its child
    not recorded yet (announced by :func:`begin_script_receipt`, Prism dc3374f870f1), up to that
    bound, and returns the last row read. ``path`` reads that ledger instead of this process's
    own (the scheduler's ledger pinned for an opted-in child). Proves nothing: the caller checks
    the row.
    """
    from hermes_cli.sqlite_safe_read import connect_tracked

    path = path or _ledger_path()
    if not token_sha256 or not path.is_file():
        return None
    resolved = path.resolve()
    # Tracked: a raw close() in a process that also holds the ledger must not cancel its locks.
    conn = connect_tracked(f"{resolved.as_uri()}?mode=ro", tracking_path=resolved,
                           uri=True, timeout=2.0)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(executions)")}
        if "script_token_sha256" not in cols:
            return None
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            rows = conn.execute(
                "SELECT id, job_id, status, script_pid, script_started_at FROM executions "
                "WHERE script_token_sha256 = ?", (str(token_sha256),),
            ).fetchall()
            if len(rows) != 1:
                return None
            exec_id, job_id, status, pid, started = rows[0]
            row = {"id": exec_id, "job_id": job_id, "status": status, "script_pid": pid,
                   "script_started_at": started}
            if pid is not None or status != "running" or time.monotonic() >= deadline:
                return row
            time.sleep(SCRIPT_RECEIPT_POLL_S)
    finally:
        conn.close()


def finish_execution(
    execution_id: str, *, success: bool, error: Optional[str] = None,
    delivery_outcome: Optional[str] = None, cancelled: bool = False, findings: bool = False,
) -> Optional[dict[str, Any]]:
    """Write a terminal result once; terminal attempts cannot be rewritten.

    Only the owning process may finish its attempt; receipt recovery for a departed owner
    settles through ``recover_receipted_execution``.

    ``findings``: the script ended on its row's declared ``findings_rc``
    (``jobs.is_declared_findings_exit``). The run did its work, so the row is ``completed``; its
    ``error`` keeps the exit line behind ``findings: `` (t_6dd0fb05).
    """
    now = _hermes_now().isoformat()
    status = "cancelled" if cancelled else ("completed" if success or findings else "failed")
    detail = None if success else (str(error) if error else "unknown failure")
    if findings and detail is not None:
        detail = f"findings: {detail}"
    if detail is not None:
        # executions.db is durable like jobs.json: scrub raw error text before it lands on disk.
        from cron.jobs_error_text import sanitize_persisted_error
        detail = sanitize_persisted_error(detail)
    with _transaction() as conn:
        owner = (_PROCESS_ID, os.getpid())
        cur = conn.execute(
            """UPDATE executions
               SET status=?, finished_at=?, error=?, handoff_pending=0,
                   handoff_started_at=NULL, delivery_outcome=?,
                   outcome_kind=?, exit_code=?, cut_by=?
               WHERE id=? AND status IN ('claimed','running')
                 AND process_id=? AND pid=?""",
            (status, now, detail, delivery_outcome, *run_outcome.execution_columns(execution_id),
             execution_id, *owner),
        )
        if cur.rowcount != 1:
            return None
        _prune_unlocked(conn)
        record = _fetch(conn, execution_id)
    # The attempt is durably recorded: a no_agent script's outcome record is no longer the only
    # evidence of how it ended (cron/script_outcome_records.py, t_854cd586).
    from cron.script_outcome_records import discard_execution

    discard_execution(execution_id)
    _emit_execution_state(record, delivery_outcome=delivery_outcome)
    record_cron_finish(record, delivery_outcome)
    return record


def record_settled_outcome(execution_id: str) -> None:
    """Add the outcome of a script that outlived its owner to the attempt's row, whose status stays what
    recovery wrote. The row may be pruned already. Raises when the ledger cannot be written."""
    with _transaction() as conn:
        conn.execute("UPDATE executions SET outcome_kind=?, exit_code=?, cut_by=? WHERE id=?",
                     (*run_outcome.execution_columns(execution_id), execution_id))


def record_missed_occurrences(
    job_id: str, *, count: int, first_instant: Optional[str], detail: str,
) -> Optional[dict[str, Any]]:
    """Book occurrences the scheduler passed over without running as ONE terminal ``missed`` row
    (``missed ×N``), so run history shows the gap instead of nothing. Never started, so no
    owner fencing applies; ``first_instant`` is the earliest skipped slot."""
    from cron.occurrences import scheduled_instant as canonical_instant

    if count < 1:
        return None
    now = _hermes_now().isoformat()
    execution_id = uuid.uuid4().hex
    pid = os.getpid()
    with _transaction() as conn:
        conn.execute(
            """INSERT INTO executions
               (id, job_id, source, process_id, pid, process_started_at,
                status, claimed_at, finished_at, error, scheduled_instant)
               VALUES (?, ?, 'scheduler', ?, ?, ?, 'missed', ?, ?, ?, ?)""",
            (execution_id, str(job_id), _PROCESS_ID, pid, _process_start_time(pid), now, now,
             f"missed \u00d7{count} ({detail})", canonical_instant(first_instant)),
        )
        _prune_unlocked(conn)
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def recover_receipted_execution(execution_id, job_id, *, success, error=None, delivery_outcome=None, cancelled=False):
    """Settle a verified canonical receipt after owner loss, including its unknown audit row.

    Terminal verdicts stay immutable. A live firer still owns its bookkeeping
    (``execution_owner_live``).
    """
    from cron.jobs_error_text import sanitize_persisted_error

    now = _hermes_now().isoformat()
    detail = None if success else sanitize_persisted_error(str(error) if error else 'unknown failure')
    with _transaction() as conn:
        row = _recoverable_row(conn, execution_id, job_id)
        if row is None or _row_owner_live(row):
            return None
        conn.execute(
            """UPDATE executions SET status=?, finished_at=?, error=?, handoff_pending=0,
               handoff_started_at=NULL, delivery_outcome=? WHERE id=?""",
            ('cancelled' if cancelled else 'completed' if success else 'failed', now, detail, delivery_outcome,
             execution_id))
        _prune_unlocked(conn)
        record = _fetch(conn, execution_id)
    _emit_execution_state(record, delivery_outcome=delivery_outcome)
    record_cron_finish(record, delivery_outcome)
    return record


def _recoverable_row(conn, execution_id, job_id):
    return conn.execute(
        """SELECT status, process_id, pid, process_started_at FROM executions
           WHERE id=? AND job_id=? AND status IN ('claimed','running','unknown')""",
        (str(execution_id), str(job_id))).fetchone()


def _row_owner_live(row) -> bool:
    if row['process_id'] == _PROCESS_ID:
        # The in-gateway ticker fires on pool threads: a claimed/running row of THIS process is
        # still in flight here. Only an unknown row was given up by its own firer.
        return row['status'] != 'unknown'
    return _owner_is_live(int(row['pid']), row['process_started_at'])


def execution_owner_live(execution_id: str, job_id: str) -> bool:
    """True while the attempt's own firer (this process included) can still finish it, so receipt
    recovery must not act for it: no output re-save, no job mark, no ledger write."""
    with _transaction() as conn:
        row = _recoverable_row(conn, execution_id, job_id)
    return row is not None and _row_owner_live(row)


def settle_delivery_outcome(execution_id: str, outcome: str) -> bool:
    """Replace a terminal attempt's ``queued`` delivery outcome with the drain's real one.

    The only post-terminal rewrite the ledger allows: the attempt's status is untouched and
    only a ``queued`` handoff can settle, so a replay or a late caller is a no-op.
    """
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET delivery_outcome=?
               WHERE id=? AND delivery_outcome='queued'
                 AND status IN ('completed','failed','unknown')""",
            (outcome, execution_id),
        )
    return cur.rowcount == 1


_OWNER_GONE_REASON = (
    "Scheduler restarted after this execution's owner exited before a durable "
    "terminal state; whether side effects ran is unknown."
)
_OWNER_WEDGED_REASON = (
    "Owner process is still alive but the claim outlived the derived stale bound; "
    "treated as wedged (#115692). The process was not terminated; whether side effects "
    "ran is unknown."
)


def _orphan_session_window(conn: sqlite3.Connection, record: dict[str, Any]) -> tuple:
    """Epoch window from this claim to the next claim or this locked recovery snapshot.

    Parse claim instants in Python: SQLite julianday() rounds away sub-millisecond
    distinctions. The snapshot caps cleanup after the transaction releases its lock.
    """
    snapshot = _hermes_now()
    start = datetime.fromisoformat(record["claimed_at"])
    claims = conn.execute(
        "SELECT claimed_at FROM executions WHERE job_id=? AND id<>?",
        (record["job_id"], record["id"]),
    ).fetchall()
    later = (datetime.fromisoformat(row["claimed_at"]) for row in claims)
    end = min((instant for instant in later if instant > start), default=snapshot)
    return str(record["job_id"]), start.timestamp(), min(end, snapshot).timestamp()


def _end_orphaned_cron_sessions(windows: list[tuple]) -> int:
    """Close the state.db cron session rows of attempts just recovered as ``unknown``.

    ``_finalize_cron_session`` never runs for an attempt whose owner died (kill, restart), so its
    ``cron_<job>_*`` row kept ``ended_at IS NULL`` forever and read as live (t_fd68626f).
    Best-effort: session bookkeeping must never fail ledger recovery."""
    if not windows:
        return 0
    ended = 0
    try:
        from persistence_assembly import open_persistence, profile_scope

        with open_persistence(profile_scope()) as store:
            for job_id, start, end in windows:
                ended += len(store.maintenance.end_orphaned_cron_sessions(
                    job_id, started_since=start, started_before=end))
    except Exception as exc:
        import logging
        logging.getLogger(__name__).debug("Ending orphaned cron sessions failed: %s", exc)
    return ended


def settle_unstarted_execution(execution_id: str, job_id: str, error: str) -> None:
    """Close the receipt of a run that never started: a ``claimed`` row never resolves. Best-effort
    so a ledger write cannot mask the failure the caller logs or re-raises."""
    try:
        finish_execution(execution_id, success=False, error=error)
    except (sqlite3.Error, OSError) as record_err:
        logger.error("Job '%s': failed to close execution receipt %s (%s): %s",
                     job_id, execution_id, error, record_err)


def recover_interrupted_executions() -> int:
    """Mark abandoned attempts unknown without scheduling retries: rows whose owner is provably
    dead, plus rows whose live owner holds a claim older than the derived stale bound (the
    process is not killed). A hand run whose cancel stopped it but could not be booked is ``cancelled``."""
    from cron.cancellation import clear_cancel, stopped_reason
    from cron.jobs_error_text import sanitize_persisted_error

    now = _hermes_now().isoformat()
    changed = 0
    recovered: list[dict[str, Any]] = []
    orphan_windows: list[tuple] = []
    # Derived on the first live-owned row only: the bound reads config, and the idle gateway
    # tick must stay config-free (tests/cron/test_idle_tick_config_skip.py).
    stale_after: Optional[float] = None
    stale_after_resolved = False
    with _transaction() as conn:
        rows = conn.execute(
            """SELECT id, status, process_id, pid, process_started_at,
                      handoff_pending, handoff_started_at, claimed_at, progress_at
               FROM executions
               WHERE status IN ('claimed','running')"""
        ).fetchall()
        for row in rows:
            if row["process_id"] == _PROCESS_ID:
                continue
            reason = _OWNER_GONE_REASON
            if _owner_is_live(int(row["pid"]), row["process_started_at"]):
                # A progressing script runner of this home owns the row: its run may legitimately
                # reach the script timeout and then deliver (cron/lanes.py ``lane_peer``, spec
                # §5.2a). Gateway-owned rows keep the bound below.
                if _lane_peer(int(row["pid"]), row["process_started_at"]):
                    continue
                # A live owner is normally a legitimately running job. A worker permanently
                # deadlocked (e.g. futex_wait behind a route/proxy flip, #115692) also passes
                # this check, so a claim SILENT for longer than the derived bound is treated
                # as wedged and released — the external-worker wait loop polls this ledger
                # for a terminal status, so the job can fire again. Silence is measured from
                # the owner's last ``progress_at`` stamp (the run monitor refreshes it while
                # the agent is active), so a healthy multi-hour run is never reclaimed while
                # it is still working. The wedged worker PROCESS is NOT terminated here
                # (leaked until host restart); rows owned by this process (process_id ==
                # _PROCESS_ID, in-process runs) are skipped above and remain out of scope.
                if not stale_after_resolved:
                    stale_after = _live_owner_stale_after_seconds()
                    stale_after_resolved = True
                if (
                    stale_after is None
                    or _stale_age_seconds(row["claimed_at"], row["progress_at"]) <= stale_after
                ):
                    continue
                reason = _OWNER_WEDGED_REASON
            handoff_started_at = row["handoff_started_at"]
            if (
                row["handoff_pending"]
                and handoff_started_at is not None
                and time.time() - float(handoff_started_at)
                < HANDOFF_ADOPTION_GRACE_SECONDS
            ):
                continue
            stopped = stopped_reason(row["id"])
            status = "unknown" if stopped is None else "cancelled"
            detail = reason if stopped is None else sanitize_persisted_error(stopped)
            # The SELECT ran outside a write transaction and the liveness probe takes time: the
            # owner may have stamped progress since, so act only on the snapshot that was judged.
            cur = conn.execute(
                """UPDATE executions
                   SET status=?, finished_at=?, error=?,
                       handoff_pending=0, handoff_started_at=NULL
                   WHERE id=? AND status=? AND process_id=? AND pid=?
                     AND handoff_pending=?
                     AND handoff_started_at IS ?
                     AND claimed_at=? AND progress_at IS ?""",
                (status, now, detail, row["id"], row["status"], row["process_id"], row["pid"],
                 row["handoff_pending"], row["handoff_started_at"],
                 row["claimed_at"], row["progress_at"]),
            )
            changed += cur.rowcount
            if cur.rowcount:
                record = _fetch(conn, row["id"])
                if record is not None:
                    recovered.append(record)
                    # Only a provably dead owner: a wedged live owner may still finalize its own row.
                    if reason == _OWNER_GONE_REASON:
                        orphan_windows.append(_orphan_session_window(conn, record))
        if changed:
            _prune_unlocked(conn)
    for record in recovered:
        if record["status"] == "cancelled":
            clear_cancel(record["id"])
        _emit_execution_state(record)
    _end_orphaned_cron_sessions(orphan_windows)
    return changed


def terminalize_dead_owner(execution_id: str, *, reason: str) -> bool:
    """Record one attempt as ``unknown`` with a cause this process actually observed.

    ``recover_interrupted_executions`` sweeps every attempt whose owner is provably
    dead, and knows nothing but that absence — so all it can write is
    ``_OWNER_GONE_REASON``, which asserts a scheduler restart. A waiter that held the
    worker's ``Popen`` knows more: the owner was that external worker, and it exited
    with a known status. Without this, a manual run whose worker dies is filed as
    "Scheduler restarted ..." (a restart that never happened) and, because the sweep
    leaves the row terminal, the waiter reports success and never records the run —
    the job's ``fire_claim`` then blocks the next manual fire for the whole lease
    (#128509).

    The attempt stays ``unknown``, not ``failed``: whether side effects ran is still
    unknown. Only the CAUSE becomes truthful. Returns False — leaving the caller to
    fall back to the generic sweep — when the row is absent, already terminal, owned by
    this process, inside the handoff adoption grace, or owned by a live process: a
    worker that is still running must never be terminalized out from under itself.
    """
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        row = conn.execute(
            """SELECT id, status, process_id, pid, process_started_at,
                      handoff_pending, handoff_started_at
               FROM executions WHERE id=?""",
            (execution_id,),
        ).fetchone()
        if row is None or row["status"] not in ("claimed", "running"):
            return False
        if row["process_id"] == _PROCESS_ID:
            return False
        if _owner_is_live(int(row["pid"]), row["process_started_at"]):
            return False
        handoff_started_at = row["handoff_started_at"]
        if (
            row["handoff_pending"]
            and handoff_started_at is not None
            and time.time() - float(handoff_started_at) < HANDOFF_ADOPTION_GRACE_SECONDS
        ):
            return False
        cur = conn.execute(
            """UPDATE executions
               SET status='unknown', finished_at=?, error=?,
                   handoff_pending=0, handoff_started_at=NULL
               WHERE id=? AND status=? AND process_id=? AND pid=?""",
            (now, reason, row["id"], row["status"], row["process_id"], row["pid"]),
        )
        if cur.rowcount != 1:
            return False
        record = _fetch(conn, execution_id)
        window = _orphan_session_window(conn, record) if record is not None else None
        _prune_unlocked(conn)
    _emit_execution_state(record)
    _end_orphaned_cron_sessions([window] if window else [])
    return True


def give_up_execution(execution_id: str, *, reason: str) -> bool:
    """The firer itself gave up on its in-flight attempt (``CronExecutionUnknown``): record it
    ``unknown`` now, owner-fenced to this process, instead of leaving it ``running`` until a
    restart's dead-owner sweep. Receipt recovery never acts for a same-process running row, so
    the owner's later terminal receipt can settle it only once it is marked given up."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET status='unknown', finished_at=?, error=?,
                   handoff_pending=0, handoff_started_at=NULL
               WHERE id=? AND status IN ('claimed','running') AND process_id=? AND pid=?""",
            (now, reason, str(execution_id), _PROCESS_ID, os.getpid()))
        if cur.rowcount != 1:
            return False
        record = _fetch(conn, str(execution_id))
        _prune_unlocked(conn)
    _emit_execution_state(record)
    return True


def list_executions(
    *, job_id: Optional[str] = None, limit: int = 50, before_claimed_at: Optional[str] = None,
    attempts_only: bool = False,
) -> list[dict[str, Any]]:
    """Return indexed, newest-first execution history with cursor pagination. ``attempts_only``: without the rows that
    never held a fire claim, as in ``latest_attempt``, so that *limit* of those cannot crowd out a run."""
    clauses: list[str] = []
    params: list[Any] = []
    if attempts_only:
        clauses.append(_HELD_A_CLAIM)
        params.extend((HAND_RUN_SOURCE, CLAIM_NOT_ACQUIRED, CLAIM_LOST))
    if job_id is not None:
        clauses.append("job_id=?")
        params.append(str(job_id))
    if before_claimed_at is not None:
        # Same (instant, text) key as the ORDER BY, so a page never skips or repeats a row.
        clauses.append("(julianday(claimed_at), claimed_at) < (julianday(?), ?)")
        params.extend([str(before_claimed_at)] * 2)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    # Stamps carry the local offset, which changes at DST and on a timezone change, so text order
    # is not time order. julianday() compares instants (ms); the text breaks same-ms ties.
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM executions" + where
            + " ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_public_record(row) for row in rows]


def get_execution(execution_id: str) -> Optional[dict[str, Any]]:
    """Return one exact execution attempt, or ``None`` when it is absent."""
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM executions WHERE id=?",
            (str(execution_id),),
        ).fetchone()
    return _public_record(row) if row is not None else None


def latest_execution(job_id: str) -> Optional[dict[str, Any]]:
    rows = list_executions(job_id=job_id, limit=1)
    return rows[0] if rows else None


def latest_attempt(job_id: str) -> Optional[dict[str, Any]]:
    """The newest run that can have held the job's fire claim: a refused fire and a hand run never do, and their newer
    rows must not stand for the run that did."""
    with _transaction() as conn:
        row = conn.execute(
            f"""SELECT * FROM executions WHERE job_id=? AND {_HELD_A_CLAIM}
               ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT 1""",
            (str(job_id), HAND_RUN_SOURCE, CLAIM_NOT_ACQUIRED, CLAIM_LOST)).fetchone()
    return _public_record(row) if row is not None else None


def live_inflight_execution(job_id: str) -> Optional[dict[str, Any]]:
    """The job's latest attempt while it is still claimed/running under a LIVE owner, else ``None``.

    This is scheduler OWNERSHIP, not recent activity: a run inside a long tool call writes no
    heartbeat yet stays owned, while a run whose process died (watchdog kill, crash) does not.
    Read-only — unlike ``recover_interrupted_executions`` it never rewrites a row.
    """
    # A ``missed`` row is the due scan's note about skipped slots, not an attempt: one booked while
    # a long run is still live (machine slept through its next slots) must not hide that run.
    with _transaction() as conn:
        row = conn.execute(
            """SELECT * FROM executions WHERE job_id=? AND status != 'missed'
               ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
    record = _public_record(row) if row is not None else None
    if not record or record.get("status") not in ("claimed", "running"):
        return None
    if not _owner_is_live(int(record["pid"]), record.get("process_started_at")):
        return None
    return record


def cancellable_execution(job_id: str) -> Optional[dict[str, Any]]:
    """The job's newest claimed/running attempt under a LIVE owner, even when it is not the latest row.

    A Run-now refused while a run is live books its own newer ``failed`` row ("Fire claim was not
    acquired"), so ``live_inflight_execution`` (latest row only) would call the live run idle and a
    cancel would never reach it.
    """
    return live_executions([job_id]).get(str(job_id))


def live_executions(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Each job's newest claimed/running attempt under a live owner, in one query (see
    ``cancellable_execution``). The job list carries it as ``live_execution`` so a Stop button
    still finds a run that a refused Run-now's newer row hides from ``latest_execution``."""
    clean = [str(job_id) for job_id in dict.fromkeys(job_ids) if job_id]
    if not clean:
        return {}
    placeholders = ",".join("?" for _ in clean)
    with _transaction() as conn:
        rows = conn.execute(
            f"""SELECT * FROM executions WHERE job_id IN ({placeholders}) AND status IN ('claimed', 'running')
               ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC""",
            clean,
        ).fetchall()
    live: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["job_id"] not in live and _row_owner_live(row):
            live[row["job_id"]] = _public_record(row)
    return live


def latest_executions(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Load latest execution for many jobs in one query."""
    clean = [str(job_id) for job_id in dict.fromkeys(job_ids) if job_id]
    if not clean:
        return {}
    placeholders = ",".join("?" for _ in clean)
    # One windowed sort: a per-row correlated ORDER BY julianday() cannot use the index and
    # grows quadratically with history (~90 ms at 1000 rows).
    with _transaction() as conn:
        rows = conn.execute(
            f"""SELECT e.* FROM executions e WHERE e.id IN (
                  SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                             PARTITION BY job_id
                             ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC
                           ) AS rn
                    FROM executions WHERE job_id IN ({placeholders}))
                  WHERE rn=1)""",
            clean,
        ).fetchall()
    return {row["job_id"]: _public_record(row) for row in rows}
