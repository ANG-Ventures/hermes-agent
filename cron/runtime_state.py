"""Per-profile SQLite store for the hot RUNTIME fields of cron jobs (t_94e91559).

WHY: ``cron/jobs.json`` holds 600+ job DEFINITIONS (1.4 MB at indent=2). Before this module every
runtime touch (a 60 s ``fire_claim`` heartbeat per running job, every ``mark_job_run``, every
pending-slot stamp) was a whole-file read + deepcopy + json.dump + fsync + rename: 107 rewrites in
30 s on the live gateway, ~45% of the process's GIL time. Runtime fields now live one row per job in
``<cron dir>/runtime_state.db`` (WAL); a runtime touch is one row write and never touches
``jobs.json``. ``cron.jobs.load_jobs`` merges the rows back onto the definitions, so every reader
sees the same dict shape it saw before.

Row shape: ``job_runtime(job_id PK, fields TEXT, fire_claim_owner, run_claim_owner, updated_at)``.
``fields`` is a JSON object holding ONLY the runtime keys the job actually carries (absent stays
absent, ``None`` stays ``None``: several readers distinguish the two, e.g. ``run_claim``). The two
owner columns are derived from ``fields`` on every write and exist so the claim heartbeats are a
single compare-and-refresh ``UPDATE ... WHERE job_id=? AND <claim>_owner=?`` (rowcount 0 = lost).

Kill switch: ``HERMES_CRON_RUNTIME_STATE=json`` restores the pre-split behaviour; the first load in
json mode folds any rows back into ``jobs.json`` and removes the database, unless it holds what jobs.json has no
place for, such as the occurrences that are over (see ``cron.jobs.export_runtime_to_json``).

``jobs.json`` stays a COALESCED, READ-ONLY MIRROR of the merged view (definitions + the current
row of every job). The database is the source of truth: no reader inside hermes-agent takes a
runtime value from the file once the job has a row, and the claim CAS reads only the row. Every row
write sets ``mirror_state.dirty_since`` (same transaction); ``cron.jobs.maybe_flush_runtime_mirror``
rewrites the file at most once per ``HERMES_CRON_MIRROR_INTERVAL_S`` (default 30 s) when it is set,
from the scheduler tick and after a write section; ``0`` = flush on every touch (the pre-split I/O
shape, for debugging). Definition saves write the merged view at once and clear the flag.

Definitions-only mode (OFF by default; ``HERMES_CRON_DEFINITIONS_ONLY=1`` arms it, t_3c8fa4d6):
the coalesced flush writes the merged view to the UNTRACKED ``<cron dir>/jobs.runtime.json`` instead,
and ``jobs.json`` is written only by definition saves, with RUNTIME_FIELDS, ``repeat.completed`` and
FILE_RUNTIME_KEYS stripped, so it is byte-stable across scheduler ticks (no git churn). A legacy
merged ``jobs.json`` is stripped once by the first flush whose rows cover its runtime. Any merged
write to ``jobs.json`` (switch off, json mode, runtime-export) removes ``jobs.runtime.json`` so an
out-of-process reader falls back to ``jobs.json`` instead of a stale mirror.
Arming is an operator step, not a deploy side effect (Apollo ruling, Prism 652540f2640c): the
operator sets the env on a gateway only once the hermes-home reader lib (B1, t_9bb92ff0) is live on
every host that reads that profile's jobs.json; the kill switch is unsetting it (the next flush
writes jobs.json merged again and removes the mirror).

DO NOT REMOVE THE MIRROR as an optimisation. These consumers read runtime fields (last_run_at,
next_run_at, last_status, last_error, ...) straight out of jobs.json with json.load, and would see
every job as never-run without it (hermes-home, census 2026-10-24, PR #2287 review):
  scripts/cron-health.py, scripts/cron-status-sweep.py, scripts/live_evidence_recheck.py,
  scripts/cron-registry-deadman.py, scripts/cron-config-lint.py, scripts/cachehop-deadman.py,
  scripts/cron-dashboard-refresh.py,
  skills-shared/devops/handle-alerts-and-logs/scripts/crons-down-detail.py,
  scripts/home-reconcile-origin.py, scripts/cron-jobs-runtime-committer.py.

Callers hold ``cron.jobs._jobs_lock()`` around every write, exactly as they did for jobs.json, so
the SQLite transaction only has to be atomic, not the serialization point.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
from datetime import datetime, timezone
from functools import lru_cache
import os
import shlex
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Collection, Dict, Iterable, Iterator, List, Optional

# stdlib-only at import time: out-of-process readers (monitors, dashboards) import this module
# by path to merge runtime rows onto a raw jobs.json read (see ``merged_jobs``).

DB_NAME = "runtime_state.db"
# The database file and every side file SQLite may leave next to it (WAL mode: -wal/-shm; a
# configured ``journal_mode: delete``: -journal).
SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")
ENV_MODE = "HERMES_CRON_RUNTIME_STATE"
ENV_MIRROR_INTERVAL = "HERMES_CRON_MIRROR_INTERVAL_S"
DEFAULT_MIRROR_INTERVAL_S = 30.0

# Every runtime key a job record carries, enumerated from the writers (cron/jobs.py unless noted):
#   heartbeat_fire_claim / claim_job_for_fire / mark_job_run     fire_claim
#   heartbeat_run_claim / clear_run_claim / due scan             run_claim
#   claim_job_for_fire / due scan / _restore_unclaimed_slot      pending_slot, last_dispatch
#   mark_job_run (_record_run_outcome + _advance_after_run)      last_run_at, next_run_at,
#       last_status, last_error, last_failure, last_delivery_error, failure_streak, error_repeat_streak,
#       last_outcome, canonical_completions, manual_run_at, manual_run_prompt, preflight_alerted, last_fire_error,
#       restart_requeue_count, interval_fire_at, interval_fire_tick, repeat.completed
#   cron/unreachable_retry.py plan_retry / clear_state           unreachable_retry
#   cron/quota_hold.py plan_hold / clear_state                   quota_hold_until, quota_hold_cron_expr,
#                                                                quota_hold_deadline
#   request_restart_requeue / _apply_restart_requeue             restart_requeue, restart_requeue_count
#   trigger_job                                                  manual_run_at, manual_run_prompt
#   cron/scheduler_delivery.py (update_job per delivery)         last_delivery_unverified,
#                                                                last_delivery_queued
#   cron/monitor.py check_monitor                                monitor_state
#   cron/shutdown_replay.py mark_replay_pending / consume_replay_markers  replay_pending
#   due scan (_reanchor_changed_cron_expr)                       next_run_expr
#   note_fire_forward_failure                                    last_fire_error
# ``repeat.completed`` is the one nested key: ``repeat.times`` is definition, ``completed`` is
# bumped on every recurring run. ``state``/``enabled``/``paused_*`` stay definitions: they are
# operator-controlled and change only on pause/resume/terminal completion.
RUNTIME_FIELDS = frozenset({
    "fire_claim", "run_claim", "pending_slot", "last_dispatch",
    "last_run_at", "next_run_at", "last_status", "last_error", "last_failure", "last_delivery_error",
    "last_delivery_unverified", "last_delivery_queued", "last_fire_error",
    "failure_streak", "error_repeat_streak", "manual_run_at", "manual_run_prompt",
    "preflight_alerted", "restart_requeue", "restart_requeue_count", "interval_fire_at",
    "interval_fire_tick",
    "unreachable_retry", "quota_hold_until", "quota_hold_cron_expr", "monitor_state",
    "replay_pending", "next_run_expr",
    # per-run fields of the merged upstream scheduler (hermes-home 19632)
    "last_run_silent", "last_delivery_reached_none", "last_delivery_reached_none_execution_id",
    # execution ids of recorded runs, appended by mark_job_run on every agent fire (hermes-home 19951)
    "canonical_completions",
    # cron/run_outcome.py to_row: how the last run's script ended (hermes-home 20467)
    "last_outcome",
    # cron/quota_hold.py plan_hold: when the provider's closed window ends (hermes-home 23588)
    "quota_hold_deadline",
})
REPEAT_COMPLETED = "repeat.completed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_runtime (
    job_id TEXT PRIMARY KEY,
    fields TEXT NOT NULL,
    fire_claim_owner TEXT,
    run_claim_owner TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_runtime (
    gen TEXT NOT NULL,
    job_id TEXT NOT NULL,
    fields TEXT,
    staged_at REAL,
    base TEXT,
    published_at REAL,
    PRIMARY KEY (gen, job_id)
);
CREATE TABLE IF NOT EXISTS mirror_state (
    k TEXT PRIMARY KEY,
    v REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_override (
    job_id TEXT NOT NULL,
    "group" TEXT NOT NULL,
    value_json TEXT NOT NULL,
    actor TEXT,
    reason TEXT,
    at TEXT NOT NULL,
    base_digest TEXT NOT NULL,
    PRIMARY KEY (job_id, "group")
);
CREATE TABLE IF NOT EXISTS job_local (
    job_id TEXT PRIMARY KEY,
    definition_json TEXT NOT NULL,
    actor TEXT,
    at TEXT NOT NULL,
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS job_retired (
    job_id TEXT NOT NULL,
    name TEXT,
    actor TEXT,
    reason TEXT,
    at TEXT NOT NULL,
    cleared_at TEXT,
    cleared_by TEXT,
    cleared_why TEXT,
    PRIMARY KEY (job_id, at)
);
-- cron/occurrence_store.py; instants are UTC ISO text
CREATE TABLE IF NOT EXISTS occurrences (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    cause TEXT NOT NULL CHECK (cause IN ('schedule','manual','catch_up','retry','requeue','replay')),
    state TEXT NOT NULL CHECK (state IN
        ('due','claimed','running','held','interrupted','done','missed','cancelled')),
    not_before TEXT,
    hold_reason TEXT CHECK (hold_reason IN ('quota','unreachable','spread','dispatch')),
    owner TEXT,
    lease_until TEXT,
    attempt INTEGER NOT NULL DEFAULT 1,
    retry_of TEXT,
    execution_id TEXT,
    prompt TEXT,
    schedule_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_occ_slot ON occurrences(job_id, due_at) WHERE cause = 'schedule';
CREATE INDEX IF NOT EXISTS idx_occ_open ON occurrences(job_id, due_at)
    WHERE state IN ('due','claimed','running','held','interrupted');
CREATE TABLE IF NOT EXISTS occurrence_stats (
    id INTEGER PRIMARY KEY,
    writes INTEGER NOT NULL,
    mismatches INTEGER NOT NULL,
    last_write TEXT NOT NULL
)
"""

# Top-level jobs.json keys a mirror write embeds (first, so a 256-byte peek reads them): the seq
# of the row snapshot it reflects, and the database epoch that seq belongs to.
MIRROR_EPOCH_KEY = "_mirror_epoch"
MIRROR_SEQ_KEY = "_mirror_seq"
# Top-level keys only a merged/mirror write carries (hermes-home scripts/lib/cron_runtime_fields.py
# FILE_RUNTIME_KEYS, same set): a definitions-only jobs.json never holds them.
FILE_RUNTIME_KEYS = frozenset({"updated_at", MIRROR_EPOCH_KEY, MIRROR_SEQ_KEY})
# Fixed temp name ``fold_staged_copy`` writes next to a staged jobs.json (profile export refuses a
# symlink at it).
FOLD_TMP_NAME = "jobs.json.fold-tmp"
# Definitions-only mode (t_3c8fa4d6, LTWC A): the coalesced merged view goes to this UNTRACKED file
# next to jobs.json, and jobs.json carries definitions only (byte-stable across scheduler ticks).
# Off unless ``HERMES_CRON_DEFINITIONS_ONLY`` is set truthy; unset/``0`` = the merged write to jobs.json.
RUNTIME_MIRROR_NAME = "jobs.runtime.json"
ENV_DEFINITIONS_ONLY = "HERMES_CRON_DEFINITIONS_ONLY"

# The definition fields the cron API changes live, grouped because a group only means something whole.
# Same groups and reasons as hermes-home scripts/lib/cron_runtime_fields.py LIVE_GROUPS / LIVE_REASONS
# (pinned by tests/cron/test_override_records.py). ``runs_on`` is a definition, not an override.
LIVE_GROUPS: Dict[str, tuple] = {
    "route": ("model", "provider", "base_url"),
    "fallback": ("fallback", "allow_cross_provider_fallback"),
    "pause": ("enabled", "state", "paused_at", "paused_reason"),
    "deliver": ("deliver",),
}
# Reason key -> the groups it can travel with; a change of the reason alone goes to the first.
LIVE_REASONS: Dict[str, tuple] = {
    "model_repin_reason": ("route", "fallback"),
    "allow_flagship_reason": ("route",),
    "disabled_reason": ("pause",),
}
RETIRED_NAME = "retired.json"  # the removals by PR, beside jobs.json
_LIVE_KEYS = frozenset(k for keys in LIVE_GROUPS.values() for k in keys) | frozenset(LIVE_REASONS)
# In-memory mark for overrides made against a different definition value.
STALE_KEY = "override_stale"

# Statement counter for tests/bench (done-when 1): one per row INSERT/UPDATE that changed a row.
UPSERT_COUNT = 0
# jobs.json mirror rewrites performed by this process (tests/bench).
MIRROR_WRITES = 0


def _store_setting(name: str) -> str:
    """Setting *name* for the ACTIVE store. ``ENV_OVERRIDES`` is always the store owner's. Once the owner
    turns it on, the two settings it builds on are too, and one the owner leaves out has its default,
    never this process's value. Else they are read as before."""
    from cron.env_settings import cron_env_setting, foreign_store_env
    from cron.jobs import _current_cron_store

    env = foreign_store_env(_current_cron_store().cron_dir.parent)
    if env is None:
        return cron_env_setting(name)
    # Foreign settings are literal. Treating a template as 0 would fold away the owner's records.
    active = (env.get(ENV_OVERRIDES) or "").strip().lower() in ("both", "only")
    for key in ((ENV_OVERRIDES, ENV_DEFINITIONS_ONLY, ENV_MODE) if active else (ENV_OVERRIDES,)):
        if "${" in (env.get(key) or ""):
            raise OverridesModeRefused(f"Foreign cron store needs a literal {key}; nothing changed")
    owners = name == ENV_OVERRIDES or active
    return (env.get(name) or "") if owners else cron_env_setting(name)


def mode() -> str:
    """``sqlite`` (default) or ``json`` (the kill switch). Anything else reads as ``sqlite``."""
    return "json" if _store_setting(ENV_MODE).strip().lower() == "json" else "sqlite"


def enabled() -> bool:
    return mode() == "sqlite"


def definitions_only() -> bool:
    """sqlite mode and ``HERMES_CRON_DEFINITIONS_ONLY`` set truthy (``1``/``true``/``yes``/``on``;
    OFF when unset, see the module docstring for who arms it): jobs.json holds definitions only and
    the merged view is mirrored to ``RUNTIME_MIRROR_NAME``. json mode keeps runtime in jobs.json, so
    it is never definitions-only."""
    return enabled() and _store_setting(ENV_DEFINITIONS_ONLY).strip().lower() in (
        "1", "true", "yes", "on")


def file_has_runtime(data: Any) -> bool:
    """True when a parsed jobs.json payload carries any runtime key (top-level or per job)."""
    if isinstance(data, dict):
        if any(key in FILE_RUNTIME_KEYS for key in data):
            return True
        jobs = data.get("jobs")
    else:
        jobs = data
    return isinstance(jobs, list) and any(isinstance(j, dict) and has_runtime(j) for j in jobs)


def mirror_interval() -> float:
    """Seconds between jobs.json mirror rewrites (``0`` = every touch). Unset, unparsable or
    negative reads as the default."""
    from cron.env_settings import cron_env_setting

    raw = cron_env_setting(ENV_MIRROR_INTERVAL).strip()
    try:
        value = float(raw) if raw else DEFAULT_MIRROR_INTERVAL_S
    except ValueError:
        return DEFAULT_MIRROR_INTERVAL_S
    return value if value >= 0 else DEFAULT_MIRROR_INTERVAL_S


def _now() -> float:
    """Wall clock for the mirror window (indirection so tests can move it)."""
    return time.time()


# mirror_state keys: ``seq`` counts row writes, ``flushed`` is the seq the last jobs.json mirror
# write reflected, ``dirty_since`` is when seq first got ahead of ``flushed`` (the window start:
# touches inside the window coalesce into one rewrite).

def _state(conn: sqlite3.Connection, key: str) -> Optional[float]:
    row = conn.execute("SELECT v FROM mirror_state WHERE k=?", (key,)).fetchone()
    return float(row[0]) if row is not None else None


def _ensure_epoch(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR IGNORE INTO mirror_state(k, v) VALUES ('epoch', ?)",
                 (float(int.from_bytes(os.urandom(6), "big")),))


def mirror_epoch(conn: sqlite3.Connection) -> Optional[float]:
    """Random id of THIS database's seq counter (a recreated db restarts seq at 0): a ``seq``
    embedded in jobs.json is only comparable when its epoch matches."""
    return _state(conn, "epoch")


def mark_dirty(conn: sqlite3.Connection) -> None:
    """The jobs.json mirror lags the rows from now on (caller owns the transaction)."""
    _ensure_epoch(conn)
    conn.execute("INSERT INTO mirror_state(k, v) VALUES ('seq', 1) "
                 "ON CONFLICT(k) DO UPDATE SET v = v + 1")
    conn.execute("INSERT OR IGNORE INTO mirror_state(k, v) VALUES ('dirty_since', ?)", (_now(),))


def mark_due(conn: sqlite3.Connection) -> None:
    """The mirror lags AND its coalescing window is already over (a definitions-only save: the
    runtime mirror must pick the new definitions up on the next flush, not 30 s later)."""
    mark_dirty(conn)
    conn.execute("INSERT OR REPLACE INTO mirror_state(k, v) VALUES ('dirty_since', 0)")


def mirror_seq(conn: sqlite3.Connection) -> float:
    return _state(conn, "seq") or 0.0


def dirty_since(conn: sqlite3.Connection) -> Optional[float]:
    """Window start, or ``None`` when the mirror reflects every row write."""
    if mirror_seq(conn) <= (_state(conn, "flushed") or 0.0):
        return None
    return _state(conn, "dirty_since") or 0.0


def mark_flushed(conn: sqlite3.Connection, seq: float) -> None:
    """A jobs.json write reflected every row write up to *seq* (read in the same snapshot as the
    rows it wrote). A row write that landed after that snapshot keeps the mirror dirty."""
    _ensure_epoch(conn)
    conn.execute("INSERT INTO mirror_state(k, v) VALUES ('flushed', ?) "
                 "ON CONFLICT(k) DO UPDATE SET v = max(v, excluded.v)", (seq,))
    if mirror_seq(conn) <= seq:
        conn.execute("DELETE FROM mirror_state WHERE k='dirty_since'")


def db_path(cron_dir: Path) -> Path:
    return Path(cron_dir) / DB_NAME


def split_job(job: Dict[str, Any]) -> tuple:
    """``(definition, runtime)`` for one job record. Neither input nor output share mutable
    containers with each other except untouched definition values."""
    definition: Dict[str, Any] = {}
    runtime: Dict[str, Any] = {}
    for key, value in job.items():
        if key in RUNTIME_FIELDS:
            runtime[key] = value
        elif key == "repeat" and isinstance(value, dict) and "completed" in value:
            runtime[REPEAT_COMPLETED] = value["completed"]
            definition[key] = {k: v for k, v in value.items() if k != "completed"}
        else:
            definition[key] = value
    return definition, runtime


def strip_runtime(job: Dict[str, Any]) -> Dict[str, Any]:
    return split_job(job)[0]


def has_runtime(job: Dict[str, Any]) -> bool:
    if any(key in RUNTIME_FIELDS for key in job):
        return True
    rep = job.get("repeat")
    return isinstance(rep, dict) and "completed" in rep


def apply_runtime(job: Dict[str, Any], runtime: Dict[str, Any]) -> None:
    """Overlay *runtime* onto *job* in place (the inverse of ``split_job``)."""
    for key, value in runtime.items():
        if key == REPEAT_COMPLETED:
            rep = job.get("repeat")
            if isinstance(rep, dict):
                rep["completed"] = value
            elif rep is None:
                job["repeat"] = {"completed": value}
        else:
            job[key] = value


def _owner(claim: Any) -> Optional[str]:
    if isinstance(claim, dict) and claim.get("by") is not None:
        return str(claim["by"])
    return None


# One idle connection per database file per process (t_e92870f8). Closing the LAST connection to
# a WAL database checkpoints the WAL into the main file (with checkpoint_fullfsync on macOS), and
# every ``connect`` here is the last one: measured on a copy of the live store, close() was ~57 ms
# of a ~95 ms row write, paid under ``_jobs_lock``. An anchor that has read once keeps the WAL
# index open, so close() is a plain close and SQLite's ordinary auto-checkpoint (on commit, past
# 1000 pages) does the folding instead. The anchor never runs a transaction or holds a lock. It is
# re-opened when the file was replaced or after a fork, and closed before the database is dropped.
# path -> (connection, owning pid, (st_dev, st_ino))
_anchors: Dict[str, tuple] = {}
_anchors_lock = threading.Lock()
# path -> held while this process opens that database, see ``_open_unchanged``
_opening: Dict[str, threading.Lock] = {}
_MAX_ANCHORS = 16

BUSY_TIMEOUT_S = 30.0  # how long a connection to the database waits for another one's lock


def _file_identity(path: Path) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _close_anchor(key: str) -> None:
    entry = _anchors.pop(key, None)
    if entry is not None and entry[1] == os.getpid():
        with contextlib.suppress(sqlite3.Error):
            entry[0].close()


def release_anchor(cron_dir: Path) -> None:
    """Close this process's anchor on *cron_dir*'s database before the file is unlinked (Windows
    refuses to unlink a file SQLite holds open)."""
    _close_kept(str(db_path(cron_dir)))
    with _anchors_lock:
        _close_anchor(str(db_path(cron_dir)))


def _ensure_anchor(path: Path) -> None:
    with _anchors_lock:
        _ensure_anchor_locked(path)


def _ensure_anchor_locked(path: Path) -> None:
    key = str(path)
    ident = _file_identity(path)
    entry = _anchors.get(key)
    if entry is not None and entry[1] == os.getpid() and ident is not None and entry[2] == ident:
        return
    if entry is not None and entry[1] != os.getpid():
        _anchors.pop(key, None)  # a forked child never closes its parent's handle
    else:
        _close_anchor(key)
    try:
        anchor = sqlite3.connect(str(path), timeout=0, check_same_thread=False)
        anchor.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error:
        return  # an optimisation only: a busy or odd file just pays the close checkpoint
    while len(_anchors) >= _MAX_ANCHORS:
        _close_anchor(next(iter(_anchors)))
    _anchors[key] = (anchor, os.getpid(), ident)


# Inside ``one_connection`` (a ``_jobs_lock`` section) this thread's ``connect`` calls share one
# connection. Each open costs the journal-mode check, a config read and the schema pass, a section
# made 3 to 5 of them, and all of it was paid under the global lock (t_43654652).
_kept = threading.local()


def _close_kept(key: Optional[str] = None) -> None:
    """Close this thread's kept connection (only the one to *key*, when given). One in use is its
    user's to close: ``connect`` takes it out of ``_kept`` while it is lent."""
    entry = getattr(_kept, "entry", None)
    if entry is None or (key is not None and entry[1] != key):
        return
    _kept.entry = None
    if entry[2] == os.getpid():  # a forked child never closes its parent's handle
        with contextlib.suppress(sqlite3.Error):
            entry[0].close()


@contextlib.contextmanager
def one_connection() -> Iterator[None]:
    """Until exit, ``connect`` in this thread keeps its connection for the next call instead of
    closing it. A nested ``connect`` still gets its own."""
    _kept.active = True
    try:
        yield
    finally:
        _kept.active = False
        _close_kept()


def _take_kept(path: Path, busy_ms: int) -> Optional[sqlite3.Connection]:
    """The kept connection when it is still to the file at *path*, else None (and it is closed)."""
    entry = getattr(_kept, "entry", None)
    if entry is None:
        return None
    if entry[1:] != (str(path), os.getpid(), _file_identity(path)):
        _close_kept()
        return None
    _kept.entry = None
    entry[0].execute(f"PRAGMA busy_timeout={busy_ms}")  # its last user may have asked for another
    return entry[0]


@contextlib.contextmanager
def connect(cron_dir: Path, *, create: bool = True,
            busy_timeout_s: Optional[float] = None) -> Iterator[Optional[sqlite3.Connection]]:
    """Short-lived connection (open per operation: no per-thread fd caches in a long-lived
    gateway). Yields ``None`` when ``create`` is False and the database does not exist.
    *busy_timeout_s* (default ``BUSY_TIMEOUT_S``): how long each statement waits for another one's lock.

    The database file is pre-created 0600 with O_EXCL before SQLite opens it, on EVERY path: SQLite
    would otherwise create it with the process umask (0644 under umask 022), and it holds the same
    private prompt/error text as the 0600 jobs.json. SQLite creates its -wal/-shm sidecars with the
    main file's mode, so they inherit 0600. ``synchronous=FULL``: a committed row is what callers
    treat as persisted (claims, completion counters, a migration that already stripped jobs.json).

    Opened through ``hermes_cli.sqlite_util.open_db`` (Prism 173ea387a852), the policy every other
    Hermes database takes: the configured ``database.journal_mode`` (``delete`` is honoured on a
    new database), the WAL-reset-bug gate, the cross-VM filesystem guard, never a live downgrade.
    Late import: this module stays stdlib-only at import time for out-of-process readers.

    Inside ``one_connection`` the connection is kept for this thread's next call; one whose user
    raised or left a transaction open is closed as before."""
    from hermes_cli.sqlite_util import open_db

    path = db_path(cron_dir)
    if not path.exists():
        if not create:
            yield None
            return
        Path(cron_dir).mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    busy_ms = int((BUSY_TIMEOUT_S if busy_timeout_s is None else busy_timeout_s) * 1000)
    conn = _take_kept(path, busy_ms)
    fresh = conn is None
    if conn is None:
        with _opening.setdefault(str(path), threading.Lock()):
            conn = open_db(path, db_label=f"cron/{DB_NAME}", busy_timeout_ms=busy_ms,
                           synchronous_full=True, row_factory=None)
            _ensure_anchor(path)
    keep = False
    try:
        if fresh:
            conn.isolation_level = None  # explicit BEGIN/COMMIT only (see ``transaction``)
            _bring_up_schema(conn)
        ident = _file_identity(path)
        yield conn
        keep = (getattr(_kept, "active", False) and getattr(_kept, "entry", None) is None
                and not conn.in_transaction and ident is not None and _file_identity(path) == ident)
    finally:
        if keep:
            _kept.entry = (conn, str(path), os.getpid(), ident)
        else:
            conn.close()


# A database created before these existed lacks them.
_LATER_PENDING_COLUMNS = (("staged_at", "REAL"), ("base", "TEXT"), ("published_at", "REAL"))


def _bring_up_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    for col, decl in _LATER_PENDING_COLUMNS:
        if col not in cols:
            with contextlib.suppress(sqlite3.OperationalError):  # a sibling added it first
                conn.execute(f"ALTER TABLE pending_runtime ADD COLUMN {col} {decl}")


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    wanted = {line.split()[5] for line in _SCHEMA.splitlines() if line.startswith("CREATE TABLE")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    return wanted <= tables and {col for col, _ in _LATER_PENDING_COLUMNS} <= cols


def _open_uri(path: Path, query: str) -> sqlite3.Connection:
    """A connection that has read once: SQLite opens the file, its journal and its shared memory only then."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?{query}", uri=True, timeout=30.0, isolation_level=None)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except BaseException:
        conn.close()
        raise
    return conn


def _in_memory(source: sqlite3.Connection) -> sqlite3.Connection:
    """*source* (closed here) as a private copy."""
    copied = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with contextlib.closing(source):
            source.backup(copied)
    except BaseException:
        copied.close()
        raise
    return copied


def _open_copy(path: Path) -> Optional[sqlite3.Connection]:
    """The database at *path* from a copy of its files: SQLite recovers those instead.
    None when somebody opened or changed it meanwhile."""
    files = [path, *(Path(f"{path}{end}") for end in ("-wal", "-journal"))]

    def seen() -> list:
        stats = [f.stat() if f.exists() else None for f in files]
        return [Path(f"{path}-shm").exists(), *(st and (st.st_ino, st.st_size, st.st_mtime_ns) for st in stats)]

    before = seen()
    with tempfile.TemporaryDirectory(prefix="cron-read-") as tmp:
        for f in files:
            if f.exists():
                shutil.copyfile(f, Path(tmp) / f.name)
        if seen() != before:
            return None
        return _in_memory(_open_uri(Path(tmp) / path.name, "mode=rw"))


def _open_traceless(path: Path) -> Optional[sqlite3.Connection]:
    """``_open_unchanged`` without a trace, or None when the files changed under it."""
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    if wal.exists() and shm.exists():  # open in another process, or left by a killed one
        try:
            return _in_memory(_open_uri(path, "mode=ro&readonly_shm=1"))
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_PROTOCOL:
                raise  # a copy could open without the rows this error is about: a log cut short under its writer
            return _open_copy(path)  # a damaged header in a log nobody has open: empty to any reader
    try:  # fails before it creates anything: a WAL database cannot be read without locks, nor one to recover
        _open_uri(path, "mode=ro&nolock=1").close()
    except sqlite3.OperationalError:
        return _open_copy(path)
    return _open_uri(path, "mode=ro")


def _open_unchanged(path: Path) -> sqlite3.Connection:
    """Read-only, and no file beside *path* appears or changes: a plain read-only connection to a WAL database nobody
    has open creates its -wal and -shm, and rebuilds the -shm a killed process left. Once this process has the
    database open (``_anchors``), its shared memory is in use anyway and a plain connection is the cheap one.
    ``_opening``: a writer that opens the file while this process has the shared memory read-only could not write."""
    with _opening.setdefault(str(path), threading.Lock()):
        with _anchors_lock:
            entry = _anchors.get(str(path))
        if entry is None or entry[1:] != (os.getpid(), _file_identity(path)):
            for _ in range(3):
                try:
                    if (conn := _open_traceless(path)) is not None:
                        return conn
                except (OSError, sqlite3.OperationalError) as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                        raise  # it has waited its 30 s
    # ``rw`` only when SQLite must first recover the file (a hot journal), which ``ro`` cannot.
    for mode in ("ro", "rw"):
        try:
            return _open_uri(path, f"mode={mode}")
        except sqlite3.Error as exc:
            if mode == "rw" or not isinstance(exc, sqlite3.OperationalError):
                raise
    raise AssertionError("unreachable")


@contextlib.contextmanager
def reading(cron_dir: Path, *, settle: bool = False, file_gen: Optional[str] = None,
            drop_unreadable: bool = False) -> Iterator[Optional[sqlite3.Connection]]:
    """``connect`` for a decision that may be a refusal: the database is not created, migrated or recovered.
    ``None`` when there is none. An older schema is brought up in an in-memory copy, and so, with *settle*, is
    every committed generation (published, or *file_gen*, the one jobs.json names) applied; *drop_unreadable*:
    without the staged entries nobody can read (``drop_unreadable_pending``, in that copy only)."""
    path = db_path(cron_dir)
    if not path.exists():
        yield None
        return
    with contextlib.closing(_open_unchanged(path)) as conn:
        current = _schema_is_current(conn)
        # Not pending_gens: a generation id can be the unreadable part.
        if current and not (settle and conn.execute("SELECT 1 FROM pending_runtime LIMIT 1").fetchone()):
            yield conn
            return
        with contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)) as copied:
            conn.backup(copied)
            _bring_up_schema(copied)
            if settle:
                if drop_unreadable:
                    drop_unreadable_pending(copied)
                for gen in dict.fromkeys([*published_gens(copied), *([file_gen] if file_gen else [])]):
                    apply_pending(copied, gen)
            yield copied


@contextlib.contextmanager
def transaction(cron_dir: Path, *, busy_timeout_s: Optional[float] = None) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` .. ``COMMIT`` (``ROLLBACK`` on any exception). A caller that must publish
    a second artifact atomically with the rows (the definitions file) does it INSIDE this block,
    so a failed SQLite write never leaves new definitions behind and a crash leaves at most the
    microseconds between the file rename and the COMMIT."""
    with connect(cron_dir, busy_timeout_s=busy_timeout_s) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def _rows_of(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    return _rows_and_unreadable(conn)[0]


def _stored_fields(conn: sqlite3.Connection, where: str = "", args: tuple = ()) -> List[tuple]:
    """``[(job_id, fields)]`` of job_runtime; fields None: not a JSON object, or a text that is not UTF-8, which would
    otherwise fail the read of every row."""
    conn.text_factory = _text_or_bytes
    try:
        stored = conn.execute(f"SELECT job_id, fields FROM job_runtime {where}", args).fetchall()
    finally:
        conn.text_factory = str
    out = []
    for job_id, text in stored:
        if isinstance(job_id, _NotUtf8):
            raise sqlite3.OperationalError("Could not decode to UTF-8 column 'job_id' of job_runtime")
        try:  # not the bytes: json.loads guesses their encoding
            value = None if isinstance(text, _NotUtf8) else json.loads(text)
        except (TypeError, ValueError):
            value = None
        out.append((str(job_id), value if isinstance(value, dict) else None))
    return out


def _rows_and_unreadable(conn: sqlite3.Connection) -> tuple:
    """``(rows, unreadable_ids)``: every row that parses to a JSON object, and the ids of the rows
    that do not (counted, never silently dropped by a caller that deletes afterwards)."""
    stored = _stored_fields(conn)
    return {jid: row for jid, row in stored if row is not None}, sorted(jid for jid, row in stored if row is None)


def row_texts(conn: sqlite3.Connection) -> Dict[str, str]:
    """``{job_id: stored fields text}``: the compare token for ``delete_rows_if_unchanged``."""
    return {str(jid): text for jid, text in
            conn.execute("SELECT job_id, fields FROM job_runtime").fetchall()}


def delete_rows_if_unchanged(conn: sqlite3.Connection, expected: Dict[str, str]) -> List[str]:
    """Compare-and-delete (caller owns the transaction, Prism c10b8ca4d934/fb81a100b27c): delete
    each row only while its stored text still equals *expected[job_id]* (the text an export folded
    into jobs.json). Returns the ids that were NOT deleted because a writer changed (or removed)
    the row since: their newer value is not in the file, so the caller must keep the database."""
    changed: List[str] = []
    for job_id, text in expected.items():
        if not conn.execute("DELETE FROM job_runtime WHERE job_id=? AND fields=?",
                            (str(job_id), text)).rowcount:
            changed.append(str(job_id))
    return sorted(changed)


def published_token(conn: sqlite3.Connection) -> Optional[int]:
    """``max(rowid)`` of the published pending generations (None = none): one indexed read the
    single-job definition cache keys on, so a generation published without the rename that
    names it (crash between mark and rename, ruling R2) invalidates the cache (Prism
    f92e5396970e). Tolerates a database without the column."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    if "published_at" not in cols:
        return None
    row = conn.execute(
        "SELECT max(rowid) FROM pending_runtime WHERE published_at IS NOT NULL").fetchone()
    return row[0] if row else None


def read_row(conn: sqlite3.Connection, job_id: str) -> Optional[Dict[str, Any]]:
    return next((row for _, row in _stored_fields(conn, "WHERE job_id=?", (str(job_id),))), None)


def read_all(cron_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Every row as ``{job_id: runtime_fields}``; creates the database when absent."""
    with connect(cron_dir) as conn:
        return _rows_of(conn)


def _canonical(fields: Dict[str, Any]) -> str:
    return json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def upsert_rows(
    conn: sqlite3.Connection,
    rows: Dict[str, Dict[str, Any]],
    *,
    delete_ids: Iterable[str] = (),
    current: Optional[Dict[str, Dict[str, Any]]] = None,
    dirty: bool = True,
) -> int:
    """Upsert *rows* and delete *delete_ids* on *conn* (caller owns the transaction). Rows equal to
    *current* (when given) are skipped. Returns the number of rows written. Any write marks the
    jobs.json mirror dirty unless *dirty* is False (rows adopted FROM the file)."""
    global UPSERT_COUNT
    now = time.time()
    written = 0
    for job_id, fields in rows.items():
        if current is not None and job_id in current and \
                _canonical(current[job_id]) == _canonical(fields):
            continue
        conn.execute(
            "INSERT INTO job_runtime(job_id, fields, fire_claim_owner, run_claim_owner,"
            " updated_at) VALUES (?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET"
            " fields=excluded.fields, fire_claim_owner=excluded.fire_claim_owner,"
            " run_claim_owner=excluded.run_claim_owner, updated_at=excluded.updated_at",
            (str(job_id), _canonical(fields), _owner(fields.get("fire_claim")),
             _owner(fields.get("run_claim")), now))
        written += 1
    deleted = 0
    for job_id in (str(i) for i in delete_ids if i):
        deleted += conn.execute("DELETE FROM job_runtime WHERE job_id=?", (job_id,)).rowcount
    if dirty and (written or deleted):
        mark_dirty(conn)
    UPSERT_COUNT += written
    return written


def write_rows(
    cron_dir: Path,
    rows: Dict[str, Dict[str, Any]],
    *,
    delete_ids: Iterable[str] = (),
    current: Optional[Dict[str, Dict[str, Any]]] = None,
) -> int:
    """``upsert_rows`` in its own transaction."""
    with transaction(cron_dir) as conn:
        return upsert_rows(conn, rows, delete_ids=delete_ids, current=current)


def refresh_claim(cron_dir: Path, job_id: str, claim_key: str, expected_owner: str,
                  at: str) -> Optional[bool]:
    """``refresh_claim_conn`` in its own transaction."""
    with transaction(cron_dir) as conn:
        return refresh_claim_conn(conn, job_id, claim_key, expected_owner, at)


def refresh_claim_conn(conn: sqlite3.Connection, job_id: str, claim_key: str,
                       expected_owner: str, at: str) -> Optional[bool]:
    """Compare-and-refresh ``fields[claim_key].at`` for *expected_owner* (``fire_claim`` or
    ``run_claim``) on *conn* (caller owns the IMMEDIATE transaction): one UPDATE guarded by the
    owner column; rowcount 0 means the claim is gone or held by someone else. ``None`` = the job
    has no row yet (not adopted from jobs.json): the caller must take the full load path, never
    read that as a lost claim."""
    global UPSERT_COUNT
    column = {"fire_claim": "fire_claim_owner", "run_claim": "run_claim_owner"}[claim_key]
    row = conn.execute(
        f"SELECT fields FROM job_runtime WHERE job_id=? AND {column}=?",
        (str(job_id), str(expected_owner))).fetchone()
    if row is None:
        exists = conn.execute("SELECT 1 FROM job_runtime WHERE job_id=?",
                              (str(job_id),)).fetchone()
        return False if exists else None
    fields = json.loads(row[0])
    claim = fields.get(claim_key)
    if not isinstance(claim, dict) or claim.get("by") != expected_owner:
        return False
    claim["at"] = at
    cur = conn.execute(
        f"UPDATE job_runtime SET fields=?, updated_at=? WHERE job_id=? AND {column}=?",
        (_canonical(fields), time.time(), str(job_id), str(expected_owner)))
    if cur.rowcount:
        mark_dirty(conn)
        UPSERT_COUNT += 1
    return bool(cur.rowcount)


# --- two-phase commit for saves that change BOTH halves ---------------------------------------
# 1. stage_pending: the new rows go into pending_runtime under a fresh generation id, each with
#    the row it was computed from (``base``); COMMIT.
# 2. mark_published (own transaction, right BEFORE the rename): pending_runtime.published_at is
#    the generation's commit marker (Apollo ruling R2). The file name is no longer the only one:
#    a sibling's rename can erase "runtime_gen" from the file, never the row in the database.
# 3. jobs.json is renamed into place carrying the same id as top-level "runtime_gen".
# 4. apply_pending: pending rows move into job_runtime, three-way merged against ``base`` so a
#    row write that landed between 1 and 3 (a degraded-lock sibling) survives; COMMIT.
# recover_pending (every load): a gen that is published OR named by the file's "runtime_gen" is
# rolled forward (merge3 makes a replay harmless; a crash between 2 and 3 applies rows the file
# never named, accepted as the lesser evil versus losing a committed update). An unpublished gen
# is discarded only when its owner is provably dead, and never under a degraded jobs lock (R1).

def merge3(ours: Dict[str, Any], current: Dict[str, Any],
           base: Dict[str, Any]) -> Dict[str, Any]:
    """Per-key three-way merge base -> (ours, current), the same rule as
    ``cron.jobs._reconcile_job_fields``: a key *ours* changed wins, a key it left alone takes
    *current* (absent stays absent). Stdlib-only so out-of-process readers resolve a pending
    generation exactly the way ``apply_pending`` will."""
    merged = dict(ours)
    for key in set(current) | set(base):
        in_ours = key in ours
        ours_changed = (key in base) != in_ours or (in_ours and ours[key] != base.get(key))
        if ours_changed:
            continue
        if key in current:
            merged[key] = current[key]
        else:
            merged.pop(key, None)
    return merged


_NO_ROW = "null"  # pending_runtime.base for a job that had no row at stage time
_RECORDS_ENTRY = ""  # pending_runtime.job_id of a generation's record changes (no job has this id)


def _resolve_pending(staged: Dict[str, Any], base_text: Optional[str],
                     current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The row a staged entry becomes on apply. ``base_text`` NULL = staged by an earlier PR
    head with no base recorded: the staged row wins as it did then."""
    if base_text is None:
        return staged
    base = json.loads(base_text)
    base = base if isinstance(base, dict) else {}
    if current is None or current == base:
        return staged
    return merge3(staged, current, base)


def stage_pending(conn: sqlite3.Connection, gen: str, rows: Dict[str, Dict[str, Any]],
                  delete_ids: Iterable[str] = (),
                  bases: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
                  records: Optional[Dict[str, Any]] = None) -> None:
    """Stage generation *gen*. ``bases[job_id]`` is the row each staged row was computed from
    (``None`` = the job had no row); read in this same transaction by the caller. ``records``: the
    ``plan_replacement`` that commits with the rename of jobs.json, and only with it."""
    # Only THIS generation: under a degraded jobs lock a sibling save may have its own staged.
    conn.execute("DELETE FROM pending_runtime WHERE gen=?", (gen,))
    at = _now()
    for job_id, fields in rows.items():
        if bases is None:
            base_text = None  # no base known: the staged row wins on apply
        else:
            base = bases.get(str(job_id))
            base_text = _canonical(base) if base is not None else _NO_ROW
        conn.execute("INSERT INTO pending_runtime(gen, job_id, fields, staged_at, base)"
                     " VALUES (?,?,?,?,?)", (gen, str(job_id), _canonical(fields), at, base_text))
    for job_id in delete_ids:
        if job_id:
            conn.execute("INSERT OR REPLACE INTO pending_runtime(gen, job_id, fields, staged_at)"
                         " VALUES (?,?,NULL,?)", (gen, str(job_id), at))
    if records:
        conn.execute("INSERT INTO pending_runtime(gen, job_id, fields, staged_at) VALUES (?,?,?,?)",
                     (gen, _RECORDS_ENTRY, _canonical(records), at))


def pending_gens(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT gen FROM pending_runtime").fetchall()]


# What reading a damaged value raises.
UNREADABLE = (sqlite3.Error, ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError)


class _NotUtf8(bytes):
    """A TEXT value SQLite cannot return as ``str``."""


def _text_or_bytes(raw: bytes) -> Any:
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return _NotUtf8(raw)


def _unreadable_pending(conn: sqlite3.Connection) -> List[tuple]:
    """``(rowid, entry)`` of every staged entry a load cannot apply, found by recovering each one alone in an empty
    in-memory store; *entry* is whole, for ``put_unreadable_entries``. The key can be the unreadable part: act on the
    rowid. A database without the table has none to name."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    if not cols:
        return []
    wanted = ", ".join(c if c in cols else "NULL"
                       for c in ("gen", "job_id", "fields", "staged_at", "base", "published_at"))
    conn.text_factory = _text_or_bytes  # one text that is not UTF-8 would otherwise fail the whole read
    try:
        entries = conn.execute(f"SELECT rowid, {wanted} FROM pending_runtime").fetchall()
    finally:
        conn.text_factory = str
    bad = []
    with contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)) as scratch:
        _bring_up_schema(scratch)
        for rowid, *entry in entries:
            scratch.execute("BEGIN")
            try:
                put_unreadable_entries(scratch, [entry])
                for gen in pending_gen_ages(scratch):
                    apply_pending(scratch, gen)
            except UNREADABLE:
                bad.append((rowid, entry))
            scratch.execute("ROLLBACK")
    return bad


def has_unreadable_pending(db_file: Path) -> bool:
    """Whether a staged entry in *db_file* cannot be read. Never waits; False when the file itself cannot be."""
    try:
        with contextlib.closing(sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True, timeout=0)) as conn:
            return bool(_unreadable_pending(conn))
    except sqlite3.Error:
        return False


def warn_unreadable_pending(conn: sqlite3.Connection, where: Path) -> None:
    for _, (gen, job_id, *_rest) in _unreadable_pending(conn):
        records = job_id == _RECORDS_ENTRY
        gen, job_id = (v.decode(errors="replace") if isinstance(v, bytes) else v for v in (gen, job_id))
        logging.getLogger(__name__).warning(
            "%s: left out the unreadable staged %s (save %s)%s", where,
            "record changes" if records else f"row of cron job {job_id}", gen,
            ": removed jobs may come back" if records else "")


def drop_unreadable_pending(conn: sqlite3.Connection) -> None:
    """Delete the staged entries nobody can read, so the rest of their generation still applies (caller owns the
    transaction). For a restore or removal only: a load refuses such a store, because record changes (a pause, a
    removal) can be behind the text."""
    for rowid, entry in _unreadable_pending(conn):
        if entry[1] == _RECORDS_ENTRY:
            # Without this entry the commit marker would count again (``published_gens``); only jobs.json commits it.
            conn.execute("UPDATE pending_runtime SET published_at=NULL"
                         " WHERE gen=(SELECT gen FROM pending_runtime WHERE rowid=?)", (rowid,))
        else:  # one marker commits the whole generation, and this entry can be the one that has it
            conn.execute("UPDATE pending_runtime SET published_at=coalesce(published_at,"
                         " (SELECT published_at FROM pending_runtime WHERE rowid=?))"
                         " WHERE gen=(SELECT gen FROM pending_runtime WHERE rowid=?)", (rowid, rowid))
        conn.execute("DELETE FROM pending_runtime WHERE rowid=?", (rowid,))


def settle_around_unreadable(conn: sqlite3.Connection, file_gen: Optional[str]) -> None:
    """Apply every committed generation except its unreadable entries, which stay (caller owns the transaction):
    until another jobs.json is in place a load refuses the store as before. Those of *file_gen* lose the commit
    marker, so that the file's name alone commits them and they are void once it is replaced."""
    kept = unreadable_entries(conn)
    drop_unreadable_pending(conn)
    for gen in dict.fromkeys([*published_gens(conn), *([file_gen] if file_gen else [])]):
        apply_pending(conn, gen)
    put_unreadable_entries(conn, kept)
    conn.execute("UPDATE pending_runtime SET published_at=NULL WHERE gen=?", (file_gen,))


def unreadable_entries(conn: sqlite3.Connection) -> List[Any]:
    """Every staged entry nobody can read, whole, for ``put_unreadable_entries``."""
    return [entry for _, entry in _unreadable_pending(conn)]


def put_unreadable_entries(conn: sqlite3.Connection, entries: List[Any]) -> None:
    """Put them back so that a load still refuses them. A text stays a TEXT: as a BLOB a load could take it,
    ``json.loads`` guesses the encoding of bytes. In a UTF-16 database (a restore takes the backup's encoding)
    SQLite replaces the bytes that are not UTF-8, which can make the text readable: there the entry gets ``fields``
    that are not JSON."""
    utf8 = conn.execute("PRAGMA encoding").fetchone()[0] == "UTF-8"
    for entry in entries:
        if not utf8 and any(isinstance(v, _NotUtf8) for v in entry):
            entry = [v.decode(errors="backslashreplace") if isinstance(v, _NotUtf8) else v for v in entry]
            entry[2] = f"unreadable: {entry[2]}"
        values = ",".join("CAST(? AS TEXT)" if isinstance(v, _NotUtf8) else "?" for v in entry)
        conn.execute("INSERT OR REPLACE INTO pending_runtime(gen, job_id, fields, staged_at, base, published_at)"
                     f" VALUES ({values})", entry)


def pending_discard_after() -> float:
    """Age (seconds, by ``staged_at``) past which a generation the file does NOT name is provably
    dead: ``max(2 x mirror interval, 60)``. A younger one may belong to a sibling save still in
    flight under a degraded jobs lock (between its stage and its rename)."""
    return max(2.0 * mirror_interval(), 60.0)


def pending_gen_ages(conn: sqlite3.Connection) -> Dict[str, Optional[float]]:
    """``{gen: newest staged_at}`` (``None`` = a row staged before the column existed)."""
    return {gen: (float(at) if at is not None else None) for gen, at in conn.execute(
        "SELECT gen, max(staged_at) FROM pending_runtime GROUP BY gen").fetchall()}


def mark_published(conn: sqlite3.Connection, gen: str) -> None:
    """Commit marker of generation *gen* (caller owns the transaction; call right BEFORE the rename
    that publishes it, ruling R2): from here on recovery rolls it forward whatever the file names."""
    conn.execute("UPDATE pending_runtime SET published_at=? WHERE gen=?", (_now(), gen))


def published_gens(conn: sqlite3.Connection) -> List[str]:
    """Pending generations whose commit marker is set, oldest publication first. Tolerates a
    database from an earlier PR head without the column (read-only callers cannot add it).
    Not one that carries record changes: only the file naming it commits that (the marker precedes the
    rename, and its records must never meet the old jobs.json). It is saved under the cross-process
    lock only, so no sibling's rename can have erased its name."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    if "published_at" not in cols:
        return []
    return [r[0] for r in conn.execute(
        "SELECT gen, max(published_at) AS p FROM pending_runtime WHERE published_at IS NOT NULL"
        " AND gen NOT IN (SELECT gen FROM pending_runtime WHERE job_id=?)"
        " GROUP BY gen ORDER BY p, gen", (_RECORDS_ENTRY,)).fetchall()]


def _pending_entries(conn: sqlite3.Connection, gen: str) -> List[tuple]:
    """``[(job_id, fields_text_or_None, base_text_or_None)]`` for generation *gen* (a database
    from an earlier PR head may lack the ``base`` column; read-only callers cannot add it)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_runtime)")}
    base_col = "base" if "base" in cols else "NULL"
    return conn.execute(f"SELECT job_id, fields, {base_col} FROM pending_runtime WHERE gen=?"
                        " AND job_id<>?", (gen, _RECORDS_ENTRY)).fetchall()


def _apply_entries(rows: Dict[str, Dict[str, Any]], entries: List[tuple]) -> Dict[str, Any]:
    """Resolve pending *entries* onto *rows* (``{job_id: row}``) in place, exactly as
    ``apply_pending`` persists them. Returns ``{"upsert": {...}, "delete": [...]}``."""
    upsert: Dict[str, Dict[str, Any]] = {}
    deletes: List[str] = []
    for job_id, fields, base_text in entries:
        job_id = str(job_id)
        if fields is None:
            deletes.append(job_id)
            rows.pop(job_id, None)
            continue
        resolved = _resolve_pending(json.loads(fields), base_text, rows.get(job_id))
        upsert[job_id] = resolved
        rows[job_id] = resolved
    return {"upsert": upsert, "delete": deletes}


def apply_pending(conn: sqlite3.Connection, gen: str) -> int:
    """Move generation *gen* into job_runtime (NULL fields = delete) and clear its journal rows.
    Each staged row is three-way merged against the row it was computed from and the row as it is
    NOW (same IMMEDIATE transaction), so a key a degraded-lock sibling wrote between the stage and
    this apply (a manual-run request, a heartbeat) survives unless this save changed that key.
    Bumps the mirror seq on any write (Prism 8f09e01d8cd4): a concurrent save that read seq before
    this apply wrote a mirror without these rows, so it must not be able to mark the mirror clean.
    The cost is at most one coalesced mirror rewrite per definition save."""
    entries = _pending_entries(conn, gen)
    current = {jid: row for jid, row in ((str(e[0]), read_row(conn, str(e[0]))) for e in entries)
               if row is not None}
    plan = _apply_entries(current, entries)
    # Recovery has no occurrence notes. The committed generation's runtime
    # must seed these slots again, not be overwritten by the pre-rename rows.
    conn.executemany("DELETE FROM mirror_state WHERE k=?", [('occ:' + str(e[0]),) for e in entries])
    written = upsert_rows(conn, plan["upsert"], delete_ids=plan["delete"])  # dirty=True
    for text, staged_at in conn.execute("SELECT fields, staged_at FROM pending_runtime WHERE gen=? AND job_id=?",
                                        (gen, _RECORDS_ENTRY)).fetchall():
        # A capture and the original can replay independently. Both must name the same retirement.
        _apply_replacement(conn, json.loads(text), datetime.fromtimestamp(staged_at, timezone.utc).isoformat())
    conn.execute("DELETE FROM pending_runtime WHERE gen=?", (gen,))
    return written


def resolve_committed_in_memory(conn: sqlite3.Connection, rows: Dict[str, Dict[str, Any]],
                                file_gen: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """Apply every COMMITTED pending generation (published, R2, or named by the file) onto
    *rows* in memory, in recovery order, WITHOUT writing: the view a reader gets when it may not
    resolve the journal itself (read-only callers, a contended section under R4)."""
    committed = published_gens(conn)
    if isinstance(file_gen, str) and file_gen and file_gen not in committed:
        committed.append(file_gen)
    for gen in committed:
        _apply_entries(rows, _pending_entries(conn, gen))
    return rows


# Plain classes: a reader that loads this file by path is not in sys.modules, which dataclasses need.

class Records:
    def __init__(self) -> None:
        self.overrides: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.local: Dict[str, Dict[str, Any]] = {}  # without the retired ones
        self.local_at: Dict[str, str] = {}  # when each of those was last written
        self.standing: set = set()  # ids with a retirement that is not cleared
        self.removed: set = set()  # those of them someone removed: not only a one-shot the scheduler finished
        self.retired: set = set()  # the standing ones, and the ids a read hides because their override is unreadable
        self.unreadable: set = set()  # not retired, but a record of theirs cannot be read
        self.torn: set = set()  # every (job_id, group) whose override cannot be read, retired or not
        self.retirements: set = set()  # every (job_id, at), cleared or not
        self.cleared: Dict[str, str] = {}  # job_id -> its last clear
        self.live = False


def group_value(definition: Dict[str, Any], group: str) -> Dict[str, Any]:
    return {k: definition[k] for k in LIVE_GROUPS[group] if k in definition}


def group_digest(definition: Dict[str, Any], group: str) -> str:
    """sha256 of the canonical JSON of the group's keys the definition has (reasons not included)."""
    return hashlib.sha256(_canonical(group_value(definition, group)).encode("utf-8")).hexdigest()


# The jobs whose retirement is not cleared.
STANDING = "(SELECT job_id FROM job_retired WHERE cleared_at IS NULL)"


def _json_object(text: Any, what: str) -> Dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError(f"{what} is not a JSON object")
    return value


def mirror_overrides_mode(mirror_file: Path) -> Optional[str]:
    """``_overrides`` of jobs.runtime.json (right after the mirror mark: a short prefix is enough), or None."""
    try:
        with open(mirror_file, encoding="utf-8-sig") as fh:
            head = fh.read(512)
    except (OSError, UnicodeDecodeError):
        return None
    before, found, rest = head.partition('"_overrides": "')
    return rest.partition('"')[0] if found and '"jobs"' not in before else None


ENV_OVERRIDES = "HERMES_CRON_OVERRIDES"


class OverridesModeRefused(RuntimeError):
    """``HERMES_CRON_OVERRIDES`` cannot be honoured (``only`` without the definitions-only mirror, or a setting that
    is not in the profile's ``.env``): nothing is read or written."""


_BAD_MODE_WARNED: set = set()


def _use_0(key: Any, why: str) -> str:
    if key not in _BAD_MODE_WARNED:
        _BAD_MODE_WARNED.add(key)
        logging.getLogger(__name__).error("cron: %s; using 0", why)
    return "0"


def overrides_mode() -> str:
    """``0`` (default), ``both`` or ``only``. The json kill switch folds outstanding records first. ``only``
    without definitions-only mode refuses in the owner's process; another profile's process takes the
    store as switched off. The owner's process also refuses ``both`` or ``only`` when its ``.env`` does not carry
    the setting (or the definitions-only one): any other process would read the store as ``0`` and fold the
    records away."""
    raw = _store_setting(ENV_OVERRIDES).strip().lower()
    if raw in ("", "0"):
        return "0"
    if raw in ("both", "only") and enabled():  # not under the json kill switch, which folds them anyway
        from cron.env_settings import launch_only_settings
        from cron.jobs import _current_cron_store

        home = _current_cron_store().cron_dir.parent
        if missing := launch_only_settings(home, (ENV_OVERRIDES, ENV_DEFINITIONS_ONLY)):
            raise OverridesModeRefused(
                f"{ENV_OVERRIDES}={raw} needs {' and '.join(missing)} in {home}/.env with the value this process has; "
                "another process reads them only there. Nothing was read or written")
    if raw == "both":
        return raw
    if raw == "only":
        if enabled() and not definitions_only():
            from hermes_constants import get_routing_process_hermes_home, hermes_home_key
            from cron.jobs import _current_cron_store

            home = _current_cron_store().cron_dir.parent
            if hermes_home_key(home) != hermes_home_key(get_routing_process_hermes_home()):
                return _use_0(home, f"{home}/.env sets {ENV_OVERRIDES}=only without {ENV_DEFINITIONS_ONLY}=1")
            raise OverridesModeRefused(
                f"{ENV_OVERRIDES}=only needs {ENV_DEFINITIONS_ONLY}=1: without {RUNTIME_MIRROR_NAME} no "
                "reader outside this database could see an override. Nothing was read or written")
        return raw
    return _use_0(raw, f"{ENV_OVERRIDES}={raw!r} is not 0, both or only")


@lru_cache(maxsize=512)
def _report_bad_record(table, jid, text):
    logging.getLogger(__name__).error("Unreadable %s for cron job %s; skipping record", table, jid)


def read_records(conn: sqlite3.Connection, *, isolate=False, job_id: Optional[str] = None) -> Records:
    """Every record (with *job_id*, only that job's). Raises (``sqlite3.Error`` / ``ValueError``) when one cannot
    be read: a caller must never take an unreadable pause for "no pause". A database without the tables has no
    records."""
    out = Records()
    if conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN"
                    " ('job_override', 'job_local', 'job_retired')").fetchone()[0] == 0:
        return out
    out.live = bool(_state(conn, "overrides_live"))
    only, args = ("1", ()) if job_id is None else ("job_id=?", (job_id,))
    for jid, at, cleared, reason in conn.execute(
            f"SELECT job_id, at, cleared_at, reason FROM job_retired WHERE {only}", args):
        out.retirements.add((jid, at))
        if cleared is None:
            out.standing.add(jid)
            if reason != "finished":
                out.removed.add(jid)
            out.retired.add(jid)
        else:
            out.cleared[jid] = max(cleared, out.cleared.get(jid, ""))
    for jid, group, value, reason, at, digest in conn.execute(
            f'SELECT job_id, "group", value_json, reason, at, base_digest FROM job_override WHERE {only}', args):
        try:
            if group not in LIVE_GROUPS:
                raise ValueError(f"job_override {jid!r} has an unknown group {group!r}")
            parsed = _json_object(value, f"job_override {jid!r}/{group}")
            if group == "pause" and not isinstance(parsed.get("enabled"), bool):
                raise ValueError("invalid pause")
        except (ValueError, TypeError):
            if not isolate:
                raise
            _report_bad_record("job_override", jid, value)
            out.torn.add((jid, group))
            if jid not in out.standing:
                out.unreadable.add(jid)
            out.retired.add(jid)  # quarantine for this read only, never run through a bad pause
            continue
        out.overrides.setdefault(jid, {})[group] = {
            "value": parsed,
            "reason": reason, "at": at, "base_digest": digest}
    for jid, text, at in conn.execute(
            "SELECT job_id, definition_json, at FROM job_local WHERE job_id NOT IN"
            f" {STANDING} AND {only} ORDER BY rowid", args):
        try:
            definition = _json_object(text, f"job_local {jid!r}")
            if not jid or definition.get("id") != jid:
                raise ValueError(f"job_local {jid!r} does not match its definition id")
        except (ValueError, TypeError):
            if not isolate:
                raise
            _report_bad_record("job_local", jid, text)
            out.unreadable.add(jid)
            continue
        out.local[jid], out.local_at[jid] = definition, at
    return out


def _apply_overrides(job: Dict[str, Any], groups: Dict[str, Dict[str, Any]]) -> tuple:
    """``(effective copy, changed)``. Oldest record first, so the newest reason wins.
    Keys the job already has keep their place: an equal value never reorders the file."""
    out = dict(job)
    stale = []
    for group, rec in sorted(groups.items(), key=lambda kv: (kv[1]["at"], kv[0])):
        # Completion is terminal, even when a standing resume predates the last run.
        if group == "pause" and job.get("state") == "completed" and job.get("enabled") is False:
            continue
        value = rec["value"]
        now = group_value(job, group)
        want = {k: v for k, v in value.items() if k in LIVE_GROUPS[group]}
        if now != want and group_digest(job, group) != rec["base_digest"]:
            stale.append(group)
        for key in LIVE_GROUPS[group]:
            if key in value:
                out[key] = copy.deepcopy(value[key])
            else:
                out.pop(key, None)
        for key in LIVE_REASONS:
            if key in value:
                out[key] = value[key]
    changed = out != job
    if stale:
        out[STALE_KEY] = sorted(stale)
    return out, changed


def effective_jobs(file_jobs: Optional[List[Any]], records: Records) -> tuple:
    """``(jobs, unshown)``: the definitions of *file_jobs* with the records applied (retired jobs out,
    overrides on, local jobs the file lacks at the end). ``unshown``: the file differs from that (a job
    hidden by an unreadable override does not count: nothing may be written for it)."""
    # None means missing, not a valid empty file. Only local definitions can stand alone.
    if file_jobs is None:
        if not records.local:
            raise FileNotFoundError("jobs.json")
        file_jobs = []
    jobs: List[Any] = []
    unshown = False
    seen = set()
    for job in file_jobs:
        jid = str(job.get("id") or "") if isinstance(job, dict) else ""
        if jid in records.retired:
            unshown = unshown or jid in records.standing
            continue
        seen.add(jid)
        if jid in records.overrides:
            job, changed = _apply_overrides(job, records.overrides[jid])
            unshown = unshown or changed
        jobs.append(job)
    for jid, definition in records.local.items():
        if jid in seen or jid in records.retired:
            continue
        unshown = True
        jobs.append(_apply_overrides(definition, records.overrides.get(jid, {}))[0])
    return jobs, unshown


class RecordPlan:
    """The records one save writes. ``file_defs`` (mode ``only``): what jobs.json must hold."""

    def __init__(self) -> None:
        self.overrides: Dict[tuple, Dict[str, Any]] = {}  # (job_id, group) -> row
        self.local: Dict[str, Dict[str, Any]] = {}
        self.retire: Dict[str, Optional[str]] = {}  # job_id -> name
        self.forget: set = set()  # finished ids: no definition is kept
        self.file_defs: List[Any] = []
        self.file_changed = False

    def ids(self) -> set:
        return {jid for jid, _ in self.overrides} | set(self.local) | set(self.retire) | self.forget


def _edited(target: Dict[str, Any], base: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """*target* with the edit base -> new applied, override groups and reasons left alone."""
    out = dict(target)
    for key in list(new) + [k for k in base if k not in new]:
        if key == STALE_KEY or key in _LIVE_KEYS or ((key in base) == (key in new) and base.get(key) == new.get(key)):
            continue
        if key in new:
            out[key] = new[key]
        else:
            out.pop(key, None)
    return out


def _changed_groups(base: Dict[str, Any], new: Dict[str, Any]) -> tuple:
    """``(groups, reasons per group)`` the edit base -> new touches."""
    groups = [g for g in LIVE_GROUPS if group_value(base, g) != group_value(new, g)]
    reasons: Dict[str, set] = {}
    for key, owners in LIVE_REASONS.items():
        if base.get(key) == new.get(key) and (
                (key in base) == (key in new) or not any(g in groups for g in owners)):
            continue
        hit = [g for g in owners if g in groups] or [owners[0]]
        for g in hit:
            reasons.setdefault(g, set()).add(key)
    return list(dict.fromkeys(groups + list(reasons))), reasons


def plan_records(file_jobs: List[Any], records: Records, defs: List[Any],
                 base: Optional[Dict[str, Dict[str, Any]]], *, removed: Collection[str] = (),
                 finished: bool = False) -> RecordPlan:
    """What saving *defs* (effective definitions) changes, measured from *base* (the effective
    definitions the caller loaded; ``None`` = the store as it is now)."""
    plan = RecordPlan()
    file_by_id = {str(j["id"]): j for j in file_jobs if isinstance(j, dict) and j.get("id")}
    current = {str(j["id"]): j for j in effective_jobs(file_jobs, records)[0]
               if isinstance(j, dict) and j.get("id")}
    base = current if base is None else base
    edited_file: Dict[str, Dict[str, Any]] = {}
    added: List[Any] = []  # not a job with an id: nothing can hold it but the file
    for new in defs:
        if not isinstance(new, dict) or not new.get("id"):
            added.append(new)
            continue
        jid = str(new["id"])
        if jid in records.retired:
            continue
        old = base.get(jid)
        if old is None and jid not in current:
            plan.local[jid] = new
            continue
        old = current[jid] if old is None else old
        if old == new:
            continue
        definition = file_by_id.get(jid) or records.local.get(jid) or old
        groups, reasons = _changed_groups(old, new)
        for group in groups:
            prior = records.overrides.get(jid, {}).get(group)
            value = group_value(new, group)
            if group == "pause" and not isinstance(value.setdefault("enabled", True), bool):
                raise ValueError("invalid pause")
            for key in LIVE_REASONS:
                if key in reasons.get(group, ()) or (prior and key in prior["value"]):
                    value[key] = new.get(key)
            why = next((new[k] for k in ("paused_reason", *LIVE_REASONS)
                        if (k in LIVE_GROUPS[group] or group in LIVE_REASONS.get(k, ())) and new.get(k)), None)
            plan.overrides[(jid, group)] = {"value": value, "reason": why, "base_digest": group_digest(definition, group)}
        for source, target in ((file_by_id, edited_file), (records.local, plan.local)):
            if jid in source:
                # jobs.json wins over a local copy, so that copy takes the edit on the file's definition.
                base_def = file_by_id.get(jid) or source[jid]
                edit = _edited(base_def, old, new)
                # Only a re-arm turns a completed job on: lift the terminal fence in the definition too.
                if (base_def.get("state") == "completed" and old.get("enabled") is False
                        and new.get("enabled") is True):
                    edit.update(group_value(new, "pause"))
                if edit != base_def:
                    target[jid] = edit
    for jid in (str(i) for i in removed if i):
        last = file_by_id.get(jid) or records.local.get(jid) or base.get(jid)
        if last is None or jid in records.retired:
            continue
        plan.retire[jid] = last.get("name")
        if finished:
            plan.forget.add(jid)
        else:
            plan.local[jid] = last
    plan.file_defs = [edited_file.get(str(j.get("id") or ""), j) if isinstance(j, dict) else j for j in file_jobs]
    plan.file_defs += [j for j in added if j not in plan.file_defs]
    plan.file_changed = plan.file_defs != file_jobs
    return plan


def plan_replacement(conn: sqlite3.Connection, records: Records, defs: Dict[str, Dict[str, Any]],
                     gone: Dict[str, Optional[Dict[str, Any]]], actor: str) -> Dict[str, Any]:
    """What a wholesale replace of jobs.json by *defs* (definitions by id) does to the records. Never
    None, even with nothing to do: it is also what makes the rename the generation's only commit;
    afterwards every job of *defs* shows as supplied. *gone*: the jobs it removes, each with its last
    definition (None: unreadable everywhere). They are retired as ``write_records`` does; no record is deleted."""
    def differs(jid: str, group: str, rec: Dict[str, Any]) -> bool:
        shown = _apply_overrides(defs[jid], {group: rec})[0]
        shown.pop(STALE_KEY, None)
        return shown != defs[jid]

    stored = {r[0] for r in conn.execute("SELECT job_id FROM job_local")}
    return {
        "actor": actor,
        "retire": gone,
        # Per group: an override the supplied definition agrees with is a standing choice and stays.
        "supersede": sorted({(jid, g) for jid, g in records.torn if jid in defs} | {
            (jid, g) for jid in defs for g, rec in records.overrides.get(jid, {}).items() if differs(jid, g, rec)}),
        "local": {jid: defs[jid] for jid in defs if jid in stored},
        "clear": sorted(records.standing & set(defs)),
    }


# What a restore swaps with jobs.json beside the runtime rows.
_RESTORED_TABLES = ("job_override", "job_local", "job_retired", "occurrences")
RESTORABLE_TABLES = ("job_runtime", *_RESTORED_TABLES)
SALVAGED_TABLES = (*RESTORABLE_TABLES, "pending_runtime")


# The ``occ:`` rows of mirror_state, which say for which jobs the occurrences decide: they go with the occurrences.
_OCC_MARKERS = "mirror_state"


def restorable_rows(conn: sqlite3.Connection) -> Dict[str, List[tuple]]:
    return {**{t: conn.execute(f"SELECT * FROM {t}").fetchall() for t in RESTORABLE_TABLES},
            _OCC_MARKERS: conn.execute("SELECT * FROM mirror_state WHERE k GLOB 'occ:*'").fetchall()}


def _put_rows(conn: sqlite3.Connection, tables: Dict[str, List[Any]]) -> None:
    for table, rows in tables.items():
        conn.execute(f"DELETE FROM {table}" + (" WHERE k GLOB 'occ:*'" if table == _OCC_MARKERS else ""))
        for row in rows:
            conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row)


def put_salvaged_rows(conn: sqlite3.Connection, found: Dict[str, List[tuple]],
                      file_gen: Optional[str]) -> Dict[str, Exception]:
    """Fill a new database with what a damaged one still gave and apply its committed generations (caller owns the
    transaction). Returns the tables that lost something, with why. No mirror bookkeeping comes along: the mirror
    on disk is another database's, so a load adopts what is missing here."""
    lost: Dict[str, Exception] = {}
    for table, rows in found.items():
        for row in rows:
            try:
                conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row)
            except sqlite3.IntegrityError as exc:  # a damaged row can be read and still break a constraint
                lost[table] = exc
    for gen in dict.fromkeys([*published_gens(conn), *([file_gen] if file_gen else [])]):
        conn.execute("SAVEPOINT salvage")
        try:
            apply_pending(conn, gen)
        except (sqlite3.IntegrityError, ValueError, TypeError, KeyError, AttributeError) as exc:
            conn.execute("ROLLBACK TO salvage")
            lost["pending_runtime"] = exc
        conn.execute("RELEASE salvage")
    conn.execute("DELETE FROM pending_runtime")
    if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in _RECORD_TABLES):
        conn.execute("INSERT OR REPLACE INTO mirror_state(k, v) VALUES ('overrides_live', 1)")
    mark_due(conn)
    return lost


def stage_restored_rows(conn: sqlite3.Connection, gen: str, shown: Dict[str, List[tuple]]) -> None:
    """Swap the rows of a database about to be restored for *shown* (``restorable_rows`` of the live one, {}: none)
    and stage its own as generation *gen* (caller owns the transaction)."""
    restored, (rows, unreadable) = restorable_rows(conn), _rows_and_unreadable(conn)
    if unreadable:
        logging.getLogger(__name__).warning("cron restore: unreadable runtime row(s) of job(s) %s not restored",
                                            ", ".join(unreadable))
    shown = {table: shown.get(table, []) for table in restored}
    _put_rows(conn, shown)
    changed = {t: restored[t] for t in _RESTORED_TABLES if restored[t] != shown[t]}
    # Also unchanged ones: applying the generation takes the marker of each job in it. Also none: *shown* has some.
    if restored[_OCC_MARKERS] or shown[_OCC_MARKERS]:
        changed[_OCC_MARKERS] = restored[_OCC_MARKERS]
    stage_pending(conn, gen, rows, {row[0] for row in shown["job_runtime"]} - rows.keys(),
                  records={"restored": changed} if changed else None)


def _apply_replacement(conn: sqlite3.Connection, plan: Dict[str, Any], now: str) -> None:
    """Write ``plan_replacement`` (caller owns the transaction; the new jobs.json is in place)."""
    if "restored" in plan or plan.get("json_restore"):
        # Read-only decisions replay in memory. Live recovery must still hold the jobs lock.
        from cron.jobs import _destructive_ok
        if conn.execute("PRAGMA database_list").fetchone()[2] and not _destructive_ok():
            raise RuntimeError("cron restore recovery requires the jobs lock")
        if "restored" in plan:
            _put_rows(conn, plan["restored"])
            mark_due(conn)
            return
        conn.execute("DELETE FROM job_runtime")
        conn.execute("DELETE FROM pending_runtime")
        conn.execute("DELETE FROM mirror_state WHERE k != 'overrides_live'")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='occurrences'").fetchone():
            conn.execute("DELETE FROM occurrences")
        for table in ("job_override", "job_local"):
            conn.execute(f"DELETE FROM {table} WHERE job_id NOT IN {STANDING}")
        return
    keep_definitions(conn, {jid: d for jid, d in plan["retire"].items() if d}, plan["actor"])
    for jid, definition in plan["retire"].items():
        conn.execute("INSERT INTO job_retired(job_id, name, actor, at, reason) VALUES (?,?,?,?,'cron store replaced')",
                     (jid, _name_text((definition or {}).get("name")), plan["actor"], now))
    for jid, group in plan["supersede"]:
        conn.execute('DELETE FROM job_override WHERE job_id=? AND "group"=?', (jid, group))
    for jid, definition in plan["local"].items():
        conn.execute("UPDATE job_local SET definition_json=?, at=? WHERE job_id=?",
                     (json.dumps(definition), now, jid))
    for jid in plan["clear"]:
        conn.execute("UPDATE job_retired SET cleared_at=?, cleared_by=?, cleared_why='cron store replaced'"
                     " WHERE job_id=? AND cleared_at IS NULL",
                     (now, plan["actor"], jid))
    mark_due(conn)


def _name_text(name: Any) -> Optional[str]:
    """A job's ``name`` for job_retired. It can be any JSON, and SQLite cannot bind a list or an object."""
    return name if isinstance(name, str) else None


_RECORD_TABLES = ("job_override", "job_local", "job_retired")


def snapshot_records(conn: sqlite3.Connection, ids: Iterable[str]) -> Dict[str, Dict[str, List[tuple]]]:
    return {jid: {t: conn.execute(f"SELECT * FROM {t} WHERE job_id=?", (jid,)).fetchall()
                  for t in (*_RECORD_TABLES, "job_runtime")} for jid in ids}


def restore_records(conn: sqlite3.Connection, snap: Dict[str, Dict[str, List[tuple]]]) -> None:
    """Put the records of a save whose jobs.json never landed back (caller owns the transaction)."""
    for jid, tables in snap.items():
        for table, rows in tables.items():
            if table == "job_runtime":
                # An only-mode removal can commit its row delete without a file rename. Restore
                # missing history on interrupt, but never overwrite a newer heartbeat.
                conn.executemany("INSERT OR IGNORE INTO job_runtime VALUES (?,?,?,?,?)", rows)
                continue
            conn.execute(f"DELETE FROM {table} WHERE job_id=?", (jid,))
            for row in rows:
                conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row)
    mark_due(conn)


def keep_definitions(conn: sqlite3.Connection, definitions: Dict[str, Dict[str, Any]], actor: str, *,
                     finished: bool = False) -> None:
    """Store *definitions*. What a standing retirement keeps is never overwritten: a definition of that
    job can only come from an older file. A one-shot the scheduler finished keeps none; with *finished*,
    the last one jobs.json had."""
    done = "(SELECT job_id FROM job_retired WHERE cleared_at IS NULL AND reason='finished')"
    now = datetime.now(timezone.utc).isoformat()
    for jid, definition in definitions.items():
        conn.execute("INSERT INTO job_local(job_id, definition_json, actor, at) SELECT ?,?,?,?"
                     f" WHERE ? OR ? NOT IN {done}"
                     " ON CONFLICT(job_id) DO UPDATE SET definition_json=excluded.definition_json, at=excluded.at"
                     f" WHERE job_id NOT IN {STANDING} OR (? AND job_id IN {done})",
                     (jid, json.dumps(definition), actor, now, finished, jid, finished))  # ASCII: SQLite cannot hold a lone surrogate


def write_records(conn: sqlite3.Connection, plan: RecordPlan, actor: str) -> None:
    """Write *plan* (caller owns the transaction and holds the jobs lock)."""
    now = datetime.now(timezone.utc).isoformat()
    for jid in plan.forget:
        conn.execute("DELETE FROM job_override WHERE job_id=?", (jid,))
        conn.execute("DELETE FROM job_local WHERE job_id=?", (jid,))
    for (jid, group), rec in plan.overrides.items():
        conn.execute('INSERT OR REPLACE INTO job_override(job_id, "group", value_json, actor, reason, at,'
                     " base_digest) VALUES (?,?,?,?,?,?,?)",
                     (jid, group, _canonical(rec["value"]), actor, rec["reason"], now, rec["base_digest"]))
    keep_definitions(conn, plan.local, actor)
    for jid, name in plan.retire.items():
        conn.execute("INSERT INTO job_retired(job_id, name, actor, at, reason) VALUES (?,?,?,?,?)",
                     (jid, _name_text(name), actor, now, "finished" if jid in plan.forget else None))
    conn.execute("INSERT OR REPLACE INTO mirror_state(k, v) VALUES ('overrides_live', 1)")
    mark_due(conn)


def known_job_ids(conn: sqlite3.Connection) -> tuple:
    """``(ids, records)``: the jobs that have a runtime row or a readable record and are not removed."""
    records = read_records(conn, isolate=True)
    rows = {r[0] for r in conn.execute("SELECT job_id FROM job_runtime")}
    return (rows | set(records.overrides) | set(records.local)) - records.standing, records


def every_job_id(cron_dir: Path) -> set:
    """Each job id any table still gives, whatever became of the job (removed, or only in a save that never
    finished): for an error that names what is there."""
    found: set = set()
    with contextlib.suppress(sqlite3.Error), reading(cron_dir) as conn:
        if conn is None:
            return found
        for table in (*_RECORD_TABLES, "job_runtime", "pending_runtime"):
            conn.text_factory = _text_or_bytes
            with contextlib.suppress(sqlite3.Error):  # a damaged page: the ids before it count
                for jid, in conn.execute(f"SELECT job_id FROM {table}"):
                    found.add(jid)
    return {str(jid) for jid in found if jid and not isinstance(jid, bytes)} - {_RECORDS_ENTRY}


def retired_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """One retired.json entry, its text fields as text and ``retired_at`` in one spelling per instant (UTC).
    Raises KeyError, TypeError, ValueError or OverflowError when it cannot be used."""
    if not isinstance(entry["id"], str) or not entry["id"]:
        raise ValueError("no id")
    out: Dict[str, Any] = {"id": entry["id"]}
    for key in ("name", "by", "reason", "card"):
        value = entry.get(key)
        if isinstance(value, (list, dict)):
            raise TypeError(f"{key} is not text")
        out[key] = None if value is None else str(value)
    at = datetime.fromisoformat(entry["retired_at"])
    at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
    out["retired_at"] = at.isoformat()
    out["reason"] = " ".join([f"{RETIRED_NAME}:", *(out[k] for k in ("reason", "card") if out[k])])
    json.dumps(out, ensure_ascii=False).encode("utf-8")  # SQLite cannot hold a lone surrogate
    return out


def no_definition_message(job_id: str, jobs_file: Path) -> str:
    """Why a retirement cannot be cleared, and how to get the definition: an import brings no ``jobs.runtime.json``,
    where a sender with records off had the only copy outside git."""
    rel = f"./cron/{jobs_file.name}"  # "./": from the home, which may be a folder inside its repository
    find = f"git log -1 --format=%H {shlex.quote(f'-S{job_id}')} -- {rel}"
    return (f"nothing to restore: no definition of job {job_id} is left here, it is only in git. In the agent home whose "
            f"{rel} is in git, `git show HEAD:{rel}` still has its entry if the removal was not committed. If not, "
            f"`{find}` names the commit that removed the job and `git show <commit>^:{rel}` has its entry (on the agent "
            f"it was imported from, {RUNTIME_MIRROR_NAME} may too). Add that entry to the jobs list of {jobs_file}, "
            "then clear the retirement again; it stands and nothing was written")


def import_retirements(conn: sqlite3.Connection, entries: Iterable[Dict[str, Any]],
                       last_defs: Dict[str, Dict[str, Any]]) -> None:
    """Record the *entries* (``retired_entry``) that have no record yet, keep the definition each job has in
    *last_defs* and delete its runtime row, as a removal does. ``(id, retired_at)`` names a retirement: one
    that is recorded, cleared or not, changes nothing."""
    for entry in entries:
        jid = entry["id"]
        if conn.execute("SELECT 1 FROM job_retired WHERE job_id=? AND at=?", (jid, entry["retired_at"])).fetchone():
            continue
        if jid in last_defs:
            keep_definitions(conn, {jid: last_defs[jid]}, RETIRED_NAME)  # before this retirement stands
        conn.execute("INSERT INTO job_retired(job_id, name, actor, reason, at) VALUES (?,?,?,?,?)",
                     (jid, entry["name"], entry["by"] or RETIRED_NAME, entry["reason"], entry["retired_at"]))
        conn.execute("DELETE FROM job_runtime WHERE job_id=?", (jid,))
    mark_due(conn)


def clear_retirements(conn: sqlite3.Connection, job_id: str, by: str, why: str) -> List[str]:
    """Fill the three ``cleared_*`` columns of every standing retirement of *job_id*; its ``at`` values."""
    ats = [r[0] for r in conn.execute(
        "SELECT at FROM job_retired WHERE job_id=? AND cleared_at IS NULL ORDER BY at", (job_id,))]
    conn.execute("UPDATE job_retired SET cleared_at=?, cleared_by=?, cleared_why=?"
                 " WHERE job_id=? AND cleared_at IS NULL",
                 (datetime.now(timezone.utc).isoformat(), by, why, job_id))
    mark_due(conn)
    return ats


def unsettled(conn: sqlite3.Connection, job_id: Optional[str] = None) -> bool:
    """Whether mode ``0`` has records to apply (to *job_id*, or to any job): a standing retirement, or an
    override or local job that is not folded back yet."""
    return any(conn.execute(f"SELECT 1 FROM {table} AND (? IS NULL OR job_id=?) LIMIT 1", (job_id, job_id)).fetchone()
               for table in ("job_retired WHERE cleared_at IS NULL", "job_override WHERE 1", "job_local WHERE 1"))


def foldable(records: Records, jobs: Iterable[Any]) -> set:
    """The ids of *jobs* with an override or a local definition. An override whose job has no definition
    is in no such list: it waits."""
    return {str(j["id"]) for j in jobs if isinstance(j, dict) and j.get("id")} & (
        records.overrides.keys() | records.local.keys())


def fold_records(conn: sqlite3.Connection, ids: Iterable[str], records: Records) -> None:
    """jobs.json now shows *ids* (``foldable`` of *records*, read under the same jobs lock): drop their overrides
    and local definitions. Retirements stay, with what a clear needs to bring the job back, and so does a local
    definition nobody could read: the file does not show it."""
    for jid in ids:
        conn.execute("DELETE FROM job_override WHERE job_id=?", (jid,))
        if jid in records.local:
            conn.execute("DELETE FROM job_local WHERE job_id=?", (jid,))


def retirement_rows(db_file: Path, file_gen: Optional[str]) -> Dict[str, List[tuple]]:
    """Include the live file's committed replacement, replayed only in memory (not into rollback). For a restore or
    removal: a staged entry nobody can read is left out, and stays in the file."""
    with reading(db_file.parent, settle=True, file_gen=file_gen, drop_unreadable=True) as conn:
        if conn is None:
            raise sqlite3.OperationalError("missing cron database")
        return {"job_retired": conn.execute("SELECT * FROM job_retired").fetchall(),
                **{t: conn.execute(f"SELECT * FROM {t} WHERE job_id IN {STANDING}").fetchall()
                   for t in ("job_override", "job_local")}}


def put_retirement_rows(conn: sqlite3.Connection, rows: Dict[str, List[tuple]]) -> None:
    """Put *rows* (``retirement_rows`` of the store that was here) over the records of a restored one: a
    restore neither brings a retired job back nor retires one again that was cleared since."""
    for jid in {row[0] for row in rows.get("job_local", ())}:  # not a mix with the older copy's overrides
        conn.execute("DELETE FROM job_override WHERE job_id=?", (jid,))
    for table, found in rows.items():
        for row in found:
            conn.execute(f"INSERT OR REPLACE INTO {table} VALUES ({','.join('?' * len(row))})", row)
    conn.execute(f"DELETE FROM job_runtime WHERE job_id IN {STANDING}")
    conn.execute("INSERT OR REPLACE INTO mirror_state(k, v) VALUES ('overrides_live', 1)")
    mark_due(conn)


def record_rows(conn: sqlite3.Connection) -> Dict[str, List[tuple]]:
    """Every record as stored: the compare token for ``delete_records_if_unchanged``."""
    return {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in _RECORD_TABLES}


def delete_records_if_unchanged(conn: sqlite3.Connection, read: Dict[str, List[tuple]],
                                shown: Optional[Collection[str]] = None) -> List[str]:
    """Compare-and-delete, as ``delete_rows_if_unchanged`` (caller owns the transaction): the overrides and local
    definitions of the jobs *shown*, or with None every record, retirements too. A job with a record that is not as
    in *read* (``record_rows`` of the export's snapshot) keeps all of them; returns those ids."""
    now = record_rows(conn)
    changed = {row[0] for table in _RECORD_TABLES for row in set(read[table]) ^ set(now[table])}
    for table in _RECORD_TABLES if shown is None else ("job_override", "job_local"):
        for jid in {row[0] for row in read[table]} - changed:
            if shown is None or jid in shown:
                conn.execute(f"DELETE FROM {table} WHERE job_id=?", (jid,))
    return sorted(changed)


class RetiredJobsNotPortable(ValueError):
    """A portable copy has no place for what a retirement keeps to bring its job back."""


def _portable_records(conn: sqlite3.Connection) -> Records:
    """The records of a copy that will be jobs.json alone. Raises when one cannot be read, and
    ``RetiredJobsNotPortable`` when a removed job still has a definition or override here."""
    records = read_records(conn)
    if records.removed:
        kept = {r[0] for r in conn.execute("SELECT job_id FROM job_local UNION SELECT job_id FROM job_override")}
        if lost := sorted(kept & records.removed):
            raise RetiredJobsNotPortable(f"the definition or overrides kept for {len(lost)} removed job(s) would be "
                                         f"lost ({', '.join(lost)})")
    return records


def merged_jobs(jobs_file: Path, *, strict: bool = False,
                complete: bool = False) -> List[Dict[str, Any]]:
    """READ-ONLY merged view for out-of-process readers (cron-health, dashboards, watchers that
    read jobs.json directly): the raw jobs list with each job's runtime row overlaid, i.e. the
    shape jobs.json had before the split. Never creates the database, never migrates, never
    writes; a row wins over a runtime field the file still carries.

    The rows and the pending generation are read in ONE read transaction (one WAL snapshot), so
    an apply landing between the two reads cannot make the committed update vanish. A database
    error returns the raw file view for monitors (best effort) and RAISES when *strict* (callers
    that delete the database afterwards must never treat the raw view as merged). With *complete*
    (implies strict) it also raises when a row would be left out of the view: a row that is not a
    JSON object, or a row whose job is not in the file (Prism 93002a296759). *complete* is also the
    only view with the definition records applied: exactly the jobs the store would run, and it
    raises for a record that has no place in it (``_portable_records``)."""
    strict = strict or complete
    records = Records()
    jobs_file = Path(jobs_file)
    with open(jobs_file, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return []
    path = db_path(jobs_file.parent)
    if not path.exists():
        return jobs
    file_gen = data.get("runtime_gen") if isinstance(data, dict) else None
    rows: Dict[str, Dict[str, Any]] = {}
    try:
        # as_uri() percent-encodes '#', '?', '%' and spaces in the path (Prism 943ffb5fb553): a raw
        # f"file:{path}" would end the path at the first '#' or '?' and open a different file.
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0,
                               isolation_level=None)
        try:
            conn.execute("BEGIN")
            if complete:
                records = _portable_records(conn)
            for job_id, fields in conn.execute(
                    "SELECT job_id, fields FROM job_runtime").fetchall():
                try:
                    value = json.loads(fields)
                except (TypeError, ValueError):
                    if strict:
                        raise
                    continue
                if isinstance(value, dict):
                    rows[str(job_id)] = value
                elif complete:
                    raise ValueError(f"runtime row {job_id!r} is not a JSON object")
            # A save that crashed after publishing left its generation staged: published (R2) or
            # named by the file, it is committed. Resolve it the way load_jobs' recovery
            # (apply_pending, same order) will, without writing.
            resolve_committed_in_memory(conn, rows, file_gen)
            if complete and isinstance(file_gen, str) and file_gen and conn.execute(
                    "SELECT 1 FROM pending_runtime WHERE gen=? AND job_id=?", (file_gen, _RECORDS_ENTRY)).fetchone():
                raise ValueError("cannot retire cron definition records not applied yet")
            conn.execute("COMMIT")
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        if strict:
            raise
        return jobs
    if complete:
        jobs = [{k: v for k, v in j.items() if k != STALE_KEY} if isinstance(j, dict) else j
                for j in effective_jobs(jobs, records)[0]]
        ids = {str(j.get("id")) for j in jobs if isinstance(j, dict)}
        missing = sorted((rows.keys() | records.overrides.keys()) - records.standing - ids)
        if missing:
            raise ValueError(f"runtime rows or overrides with no definition in {jobs_file}: {missing}")
    return [overlay_row(job, rows[str(job.get("id"))])
            if isinstance(job, dict) and str(job.get("id")) in rows else job for job in jobs]


def overlay_row(job: Dict[str, Any], row: Dict[str, Any]) -> Dict[str, Any]:
    """The authoritative merged record for a job that HAS a row: the file's runtime keys are
    dropped first (a key absent from the row was cleared; keeping the file's copy would resurrect
    it), then the row is applied. An empty row still strips."""
    merged = strip_runtime(job)
    apply_runtime(merged, row)
    return merged


OPEN_OCCURRENCES_HINT = ("open occurrences under row authority: set records.cron_occurrences to 'off', "
                         "scan once on each owning host, then export")


def has_authoritative_open_occurrences(conn: sqlite3.Connection, home: Path) -> bool:
    from hermes_cli.record_switch import profile_mode

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='occurrences'").fetchone():
        return False  # pre-occurrence profile archive
    # After switching off, each owner must project its rows before the mirror can be discarded.
    if profile_mode("cron_occurrences", home) != "on" and not conn.execute(
            "SELECT 1 FROM mirror_state WHERE k GLOB 'occ:*' LIMIT 1").fetchone():
        return False
    return conn.execute("SELECT 1 FROM occurrences WHERE state IN "
                        "('due','claimed','running','held','interrupted') LIMIT 1").fetchone() is not None


def fold_staged_copy(cron_dir: Path) -> bool:
    """For a STAGED copy of a cron dir (profile export): rewrite its jobs.json as the merged view
    and delete the database + sidecars, so the archive carries runtime text only inside jobs.json,
    where the export's secret scrubber reads it. Never call on a live store (no lock taken).
    The occurrences go into it too, under ``occurrence_store.SNAPSHOT_KEY``; ``store_pair`` puts them back on the
    other side. Raises ``occurrence_store.SnapshotRefused``, nothing written, when they are damaged or ambiguous.
    All or nothing (Prism 93002a296759): returns False (database kept, nothing written) when it
    cannot fold EVERY row: no definitions, the database cannot be read in full, a row is not a
    JSON object, or a row's job is not in jobs.json (dropping the db would lose it, and keeping it
    would ship it unscrubbed). jobs.json is replaced atomically before the database is removed.
    The copy holds the jobs this store would run, with their overrides. A retirement does not follow a
    job to another home, cleared or not; raises ``RetiredJobsNotPortable``, nothing written, when
    dropping one would lose the definition or overrides it keeps."""
    from cron import occurrence_store  # late: readers load this file by path

    cron_dir = Path(cron_dir)
    jobs_file = cron_dir / "jobs.json"
    if not db_path(cron_dir).exists():
        return False
    # Refuse (keep the database, return False) when there are no definitions to fold into: the
    # rows would otherwise be the only copy of the runtime state and the delete would lose them.
    if not jobs_file.exists():
        return False
    try:
        with open(jobs_file, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return False
    try:
        # complete=True: resolves a pending generation the file names, raises on any row it
        # cannot place.
        merged = merged_jobs(jobs_file, complete=True)
        gen = data.get("runtime_gen") if isinstance(data, dict) else None
        # Settled: a save that stopped before its rows followed leaves the decision to the fields.
        with reading(cron_dir, settle=True, file_gen=gen if isinstance(gen, str) else None) as conn:
            assert conn is not None  # the database is there
            occurrences = occurrence_store.snapshot(conn, merged)
    except (RetiredJobsNotPortable, occurrence_store.SnapshotRefused):
        raise
    except (OSError, ValueError, sqlite3.Error):
        return False
    payload = dict(data) if isinstance(data, dict) else {}
    # The first three describe the dropped db. An older copy of the occurrences: the store ran from its database.
    for key in ("runtime_gen", MIRROR_SEQ_KEY, MIRROR_EPOCH_KEY, occurrence_store.SNAPSHOT_KEY):
        payload.pop(key, None)
    payload["jobs"] = merged
    if occurrences is not None:
        payload[occurrence_store.SNAPSHOT_KEY] = occurrences
    tmp = jobs_file.with_name(FOLD_TMP_NAME)
    try:
        # Never through a preserved entry at that name (a symlink would truncate its target
        # outside the staging dir, Prism 5a6d55ddbf83): unlink it, then create exclusively.
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False))
        os.replace(tmp, jobs_file)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    drop_database(cron_dir)
    return True


def drop_database(cron_dir: Path) -> None:
    """Remove the database and its side files (WAL/SHM, and the rollback journal a
    ``journal_mode: delete`` database leaves after a crash, Prism 15391e1b7adf) after a fold back
    into jobs.json."""
    base = db_path(cron_dir)
    release_anchor(cron_dir)
    for suffix in SIDECAR_SUFFIXES:
        with contextlib.suppress(FileNotFoundError):
            Path(str(base) + suffix).unlink()
