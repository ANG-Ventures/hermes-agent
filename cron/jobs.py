# health: allow FILE_LINES -- security fix for #82010: distinguish an explicitly-empty toolset allowlist (fail closed, nothing allowed) from an absent one (no restriction); the added lines are minimal fail-closed branches at this existing chokepoint
"""Cron job storage: ~/.hermes/cron/jobs.json; output in
~/.hermes/cron/output/{job_id}/{timestamp}.md"""

import contextlib
import copy
from contextvars import ContextVar
from dataclasses import dataclass, field
import errno
import json
import logging
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import os
import re
import uuid

# Cross-process advisory locking for jobs.json: fcntl (Unix) or msvcrt (Windows). If both are
# absent, _jobs_lock() degrades to in-process locking rather than failing.
try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None
# ``datetime.timezone`` is deliberately NOT imported: the per-job ``timezone`` parameter
# (compute_next_run/create_job) would shadow it, and everything here uses ``UTC`` instead.
from datetime import datetime, timedelta, UTC
from functools import lru_cache
from pathlib import Path
from agent.deadline import poll_until
from agent.lane_facts import lane_family
from hermes_constants import get_hermes_home
from utils.gc_hold import automatic_collection_held
from cron.constants import (
    CLAIM_TTL_INACTIVITY_HEADROOM, FIRE_CLAIM_SKEW_SECONDS, FIRE_CLAIM_TTL_SECONDS, is_recurring)
from agent.secret_scope import override_scope_read
from cron.env_settings import cron_env_setting
from cron.jobs_invariants import _validate_job_mode_invariants, validate_pause_options, validate_schedule_knobs
from cron.jobs_tristate import normalize_catch_up as _normalize_catch_up, normalize_wrap_response
from cron.jobs_model_pin import _apply_pin_update, _main_model_pin, resolve_model_update, route_lists_read_first
from cron.jobs_normalize import (
    _jobs_from_id_map, _normalize_base_url, _normalize_context_from, _normalize_failure_deliver, _normalize_job_optional_text,
)
from cron import jobs_time
from cron.script_findings import failure_key, persisted_error, script_exit
from cron import runtime_state as _rs
from cron.scheduler_ownership import _claim_owner_is_dead
from cron.tracked_definitions import drop_unchanged_schedule, refuse_tracked_edits
from cron import extra_fire, jobs_error_text, jobs_lock_holder, occurrence_store, quota_hold, run_outcome, script_outcome_records, skew_cuts, store_health
from typing import Optional, Dict, List, Any, Callable, Set, Tuple, Union, Collection

logger = logging.getLogger(__name__)

from hermes_time import now as _hermes_now
from hermes_time import get_timezone
from hermes_cli.observability.shared_metrics_gateway import record_cron_missed
from utils import atomic_replace, atomic_write_text, fsync_directory, mkstemp_beside

# croniter is imported lazily (slow import, only needed for cron exprs). HAS_CRONITER stays a
# module attribute: a monkeypatched value wins because _ensure_croniter only probes while None
# (and past `_croniter_retry_at`).
croniter = None
HAS_CRONITER: Optional[bool] = None
# Monotonic deadline before the next croniter import probe after an ImportError (not latched).
_CRONITER_RETRY_SECONDS = 60.0
_croniter_retry_at: float = 0.0


def _ensure_croniter() -> bool:
    """Import croniter on first use; honor a pre-set HAS_CRONITER override.

    An ImportError is NOT latched: caching False would pin a single transient failure
    (wrong interpreter, shadowed path) for the whole process lifetime, leaving every
    recurring job's next_run_at None until a gateway restart (#127182). Stay None and
    re-probe once ``_CRONITER_RETRY_SECONDS`` have passed (so a genuinely absent package does
    not cost a finder walk per call on every due-scan tick), and due-scan recovery re-arms the
    schedules as soon as the import succeeds. An explicit True/False override always wins."""
    global croniter, HAS_CRONITER, _croniter_retry_at
    if HAS_CRONITER is None and time.monotonic() >= _croniter_retry_at:
        try:
            from croniter import croniter as _croniter
            croniter = _croniter
            HAS_CRONITER = True
        except ImportError:
            _croniter_retry_at = time.monotonic() + _CRONITER_RETRY_SECONDS
    return bool(HAS_CRONITER)


# --- Configuration ---

# Cron is per-profile by design: anchor at get_hermes_home() (active profile home), NOT
# get_default_hermes_root() — the shared root would funnel every profile's jobs into one jobs.json
# and run them under the ticker's HERMES_HOME, leaking config/credentials/skills across profiles.
# Each profile owns its own cron store under its own HERMES_HOME, and a profile-scoped gateway runs that
# profile's jobs under that same HERMES_HOME — so a job authored in profile `coder` lives in
# `~/.hermes/profiles/coder/cron/jobs.json` and executes with `coder`'s `.env`, `config.yaml`, and skills.
# Do NOT change this to the default root: that re-breaks per-profile isolation. See also the dynamic
# `_get_hermes_home()` / `_get_lock_paths()` resolution in cron/scheduler.py. See #4707.
HERMES_DIR = get_hermes_home().resolve()
# Default-profile fallback and compatibility surface for callers/tests. Cross-profile callers must
# scope paths with use_cron_store() instead of mutating these process-wide.
CRON_DIR = HERMES_DIR / "cron"
JOBS_FILE = CRON_DIR / "jobs.json"
TICKER_INTERVAL_SECONDS = 60

# In-process lock for load_jobs→modify→save_jobs cycles; without it, parallel tick threads'
# mark_job_run / advance_next_run calls clobber each other.
_jobs_file_lock = threading.RLock()
_jobs_lock_state = threading.local()
_fire_fence_locks: dict[str, threading.RLock] = {}
_fire_fence_locks_guard = threading.Lock()
_fire_fence_lock_state = threading.local()

# Upper bound on waiting for the cross-process .jobs.lock. Every cron function funnels through
# _jobs_lock(), so blocking forever on a wedged sibling process would freeze the ticker and every
# job. 30s is far above any legitimate critical section yet under one status-alarm threshold.
_JOBS_LOCK_TIMEOUT_SECONDS = 30.0
OUTPUT_DIR = CRON_DIR / "output"
ONESHOT_GRACE_SECONDS = 120
# Set by ``pause_job(skip_missed=True)`` (a transfer's paused copy), cleared when the job runs
# again: its first resume starts at the next future occurrence, never an overdue one.
SKIP_MISSED_ON_RESUME = "skip_missed_on_resume"
# When that first resume happened: the stale-error re-arm counts from it, so an old failed run on
# the other computer does not fire the copy before its next scheduled time.
SKIP_MISSED_RESUMED_AT = "skip_missed_resumed_at"

# Restart catch-up window for one-shots (``cron.oneshot_catchup_s``). A
# gateway restart is routine (every runtime deploy), so a one-shot whose fire
# time fell inside the down window is FIRED LATE on boot — with a note
# prepended to its prompt — when it is past due by at most this much. Beyond
# it the record is retired and a loud MISSED notice is delivered. This only
# widens the due-scan / misfire-backstop gate: create/update/resume still
# reject a run time more than ONESHOT_GRACE_SECONDS in the past.
DEFAULT_ONESHOT_CATCHUP_SECONDS = 6 * 3600

# Transient (never persisted) key stamped on the in-memory due-job snapshot of
# a one-shot fired late; _build_job_prompt turns it into the late-fire note.
LATE_FIRE_KEY = "late_fire_seconds"


def _oneshot_catchup_seconds() -> float:
    """Resolve ``cron.oneshot_catchup_s`` from config.yaml.

    Default ``DEFAULT_ONESHOT_CATCHUP_SECONDS`` (6h). Never narrower than
    ONESHOT_GRACE_SECONDS; a non-positive value disables the catch-up (the
    pre-existing 120s behaviour).
    """
    value: float = float(DEFAULT_ONESHOT_CATCHUP_SECONDS)
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        cron_cfg = cfg.get("cron", {}) if isinstance(cfg, dict) else {}
        raw = cron_cfg.get("oneshot_catchup_s", DEFAULT_ONESHOT_CATCHUP_SECONDS)
        value = float(raw) if raw is not None else float(DEFAULT_ONESHOT_CATCHUP_SECONDS)
    except Exception:
        value = float(DEFAULT_ONESHOT_CATCHUP_SECONDS)
    return max(float(ONESHOT_GRACE_SECONDS), value)


def late_fire_note(late_seconds: Any) -> str:
    """Prompt prefix for a one-shot fired late after a gateway restart, or after a run-now that held it up."""
    try:
        minutes = max(1, int(round(float(late_seconds) / 60.0)))
    except (TypeError, ValueError):
        minutes = 1
    return (
        f"[Note: this scheduled task fired late by {minutes} min after a "
        "gateway restart or another run of it — its scheduled time fell while "
        "it could not start. Check that the action still makes sense now before acting.]"
    )


# One-shots retired by the due-scan because they were past due beyond the
# catch-up window. The scan runs under _jobs_lock and must not deliver, so it
# queues a snapshot here; the scheduler tick drains it and delivers a loud
# MISSED notice to the job's own deliver target.
_missed_oneshot_notices: list[dict[str, Any]] = []
_missed_oneshot_notices_lock = threading.Lock()


def drain_missed_oneshot_notices(lane: str = "all") -> list[dict[str, Any]]:
    """Pop the queued missed-one-shot notices (``{"job": ..., "text": ...}``) of ``lane``
    (cron/lanes.py; ``"all"`` = every notice). Other lanes' notices stay queued for their tick."""
    from cron.lanes import job_lane

    with _missed_oneshot_notices_lock:
        drained, kept = [], []
        for n in _missed_oneshot_notices:
            (drained if lane == "all" or job_lane(n.get("job") or {}) == lane else kept).append(n)
        _missed_oneshot_notices[:] = kept
    return drained


@dataclass(frozen=True)
class _CronStorePaths:
    cron_dir: Path
    jobs_file: Path
    output_dir: Path

    @classmethod
    def for_dir(cls, cron_dir: Path) -> "_CronStorePaths":
        return cls(cron_dir, cron_dir / "jobs.json", cron_dir / "output")


_cron_store_override: ContextVar[Optional[_CronStorePaths]] = ContextVar(
    "cron_store_override", default=None)


class _SelfRemovalDelivery:
    """Mutable run-local marker shared with the agent's copied ContextVar context."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        self.removed = False


_self_removal_delivery: ContextVar[Optional[_SelfRemovalDelivery]] = ContextVar(
    "self_removal_delivery", default=None)


@contextlib.contextmanager
def self_removal_delivery_scope(job_id: str):
    """Permit this run's final delivery after it removes its own job record."""
    marker = _SelfRemovalDelivery(job_id)
    token = _self_removal_delivery.set(marker)
    try:
        yield marker
    finally:
        _self_removal_delivery.reset(token)


def self_removal_delivery_allowed(job_id: str) -> bool:
    """Whether the active run deleted exactly its own job record and no record has since taken
    its id (a replacement record belongs to another owner, so that stays fail-closed)."""
    marker = _self_removal_delivery.get()
    if marker is None or marker.job_id != job_id or not marker.removed:
        return False
    return all(item.get("id") != job_id for item in load_jobs())

# Import-time snapshot so deliberate re-pointing of CRON_DIR/JOBS_FILE/OUTPUT_DIR (the documented
# escape hatch for tests/embedders) is distinguishable from the constants merely being stale.
_IMPORT_STORE = _CronStorePaths(CRON_DIR, JOBS_FILE, OUTPUT_DIR)


def _current_cron_store() -> _CronStorePaths:
    """Paths pinned to this execution context's profile. Precedence: (1) active use_cron_store()
    override; (2) deliberately re-pointed module constants; (3) the ACTIVE profile home via
    get_hermes_home(), so re-pointing HERMES_HOME after import uses ITS OWN store rather than the
    user's real jobs.json frozen at import; (4) import-time constants."""
    override = _cron_store_override.get()
    if override is not None:
        return override
    live_constants = _CronStorePaths(CRON_DIR, JOBS_FILE, OUTPUT_DIR)
    if live_constants != _IMPORT_STORE:
        return live_constants
    home = get_hermes_home().resolve()
    if home == HERMES_DIR:
        return live_constants
    return _CronStorePaths.for_dir(home / "cron")


@contextlib.contextmanager
def use_cron_store(home: str | Path):
    """Route cron storage to ``home`` without mutating process globals."""
    token = _cron_store_override.set(
        _CronStorePaths.for_dir(Path(home).expanduser().resolve() / "cron"))
    try:
        yield
    finally:
        _cron_store_override.reset(token)


def get_cron_output_dir() -> Path:
    """Return the output directory for the active cron store context."""
    return _current_cron_store().output_dir


# Fallback stale-recovery window for a one-shot's running-claim when HERMES_CRON_TIMEOUT=0
# (unlimited, no bound to derive from); also the floor so a tiny timeout can't expire a claim
# mid-run.
ONESHOT_RUN_CLAIM_TTL_SECONDS = 1800

# Derived TTL = inactivity timeout × CLAIM_TTL_INACTIVITY_HEADROOM (cron/constants.py). The TTL
# only recovers a claim left by a tick that DIED mid-run.

_DEFAULT_CRON_INACTIVITY_TIMEOUT = 600.0


def _oneshot_run_claim_ttl_seconds() -> float:
    """One-shot running-claim TTL from ``HERMES_CRON_TIMEOUT``: unset/invalid → 600s → 1800s;
    ``0`` (unlimited) → the fixed floor; positive N → ``max(N * headroom, floor)``."""
    raw = cron_env_setting("HERMES_CRON_TIMEOUT").strip()
    try:
        timeout = float(raw) if raw else _DEFAULT_CRON_INACTIVITY_TIMEOUT
    except (ValueError, TypeError):
        timeout = _DEFAULT_CRON_INACTIVITY_TIMEOUT
    if timeout <= 0:
        return float(ONESHOT_RUN_CLAIM_TTL_SECONDS)
    return max(timeout * CLAIM_TTL_INACTIVITY_HEADROOM, float(ONESHOT_RUN_CLAIM_TTL_SECONDS))


def _job_running_in_this_process(job_id: str) -> bool:
    """True when the scheduler in THIS process is still running ``job_id``: the run_claim TTL alone
    cannot distinguish "claiming tick died" from "alive but slow". Lazy import: scheduler imports
    us.

    Direct liveness signal for stale-entry recovery (#62002): the run_claim TTL alone cannot distinguish
    "the claiming tick died" from "the run is alive but slow" — a run stalled on network I/O (or a laptop
    that slept mid-run) legitimately outlives the TTL. The in-process ticker and the run share this process,
    so the scheduler's running set settles the common single-gateway case without any claim-age guesswork.

    Home-scoped: one process ticks every profile, so the host-wide union of bare job ids would let
    profile A's running ``daily-brief`` keep profile B's stale one-shot alive forever.
    """
    try:
        from cron.scheduler import is_job_running
        return is_job_running(job_id)
    except Exception:
        logger.warning(
            "Cron running-set liveness check failed for job %r; keeping the "
            "entry to avoid deleting a possibly live one-shot run",
            job_id, exc_info=True)
        return True


def _jobs_lock_degraded() -> bool:
    """True inside a ``_jobs_lock`` section that holds only the in-process lock (no cross-process
    flock): a sibling process may write concurrently."""
    return bool(getattr(_jobs_lock_state, "degraded", False))


def _destructive_ok() -> bool:
    """Apollo ruling R1 (t_94e91559): a DEGRADED jobs lock permits no destructive action on the
    runtime store. True only inside a ``_jobs_lock`` section that holds the cross-process lock.
    Every site that discards a pending generation, retires rows or drops the database is guarded
    by this one predicate (``tests/cron/test_runtime_state_split.py`` checks each call site)."""
    return bool(getattr(_jobs_lock_state, "depth", 0)) and not _jobs_lock_degraded()


# Apollo ruling R4 (t_94e91559, 2026-10-25): a DEGRADED jobs lock permits NO WRITE to either store,
# not only no destructive one (R1). 36 of the 128 Prism findings on the split described a sibling
# that proceeded after a lock failure and wrote between our read and our write; with two stores
# every interleaving of that sibling is a new finding. One writer by construction removes the
# actor. Reads stay allowed. Measured: in production the lock degrades only on EMFILE (every logged
# line is Errno 24), where the proceeding sibling mostly cannot open sqlite or a temp file either.
# Knob (operator escape hatch, not a mode): CRON_DEGRADED_LOCK_WRITES=proceed restores #60703's
# torn-write-beats-dead-scheduler behaviour.
_DEGRADED_LOCK_WRITES_ENV = "CRON_DEGRADED_LOCK_WRITES"


class CronLockDegraded(RuntimeError):
    """A write was attempted inside a ``_jobs_lock`` section that holds only the in-process lock
    (ruling R4). Nothing was written. The CLI prints the message and exits 2."""


def _degraded_writes_proceed() -> bool:
    return os.environ.get(_DEGRADED_LOCK_WRITES_ENV, "refuse").strip().lower() == "proceed"


def _write_refused_by_r4() -> bool:
    """True inside a section that holds only the in-process lock although a flock backend EXISTS
    (timeout or open/lock error): a sibling process may be writing. A platform with no backend
    at all is not this case (``no_backend``), nor is the operator knob."""
    return (_jobs_lock_degraded() and not getattr(_jobs_lock_state, "no_backend", False)
            and not _degraded_writes_proceed())


def _refuse_write_if_degraded(what: str) -> None:
    """The single choke point every store write passes (``_runtime_txn`` for sqlite,
    ``_publish_jobs_json`` for jobs.json). Raises ``CronLockDegraded`` under R4."""
    if _write_refused_by_r4():
        raise CronLockDegraded(
            f"the cron jobs lock is degraded (no cross-process lock on {_jobs_lock_file()}); "
            f"refusing to write {what} (ruling R4: one writer by construction; nothing written). "
            f"Retry when no other process holds the lock, or set {_DEGRADED_LOCK_WRITES_ENV}=proceed")


def _jobs_lock_file() -> Path:
    """Return the advisory lock path for the current cron directory."""
    return _current_cron_store().cron_dir / ".jobs.lock"


def _acquire_flock(lock_fd, timeout: float) -> Optional[bool]:
    """Bounded exclusive lock: True when acquired, False on timeout, None when no backend exists. A
    blocking flock(LOCK_EX) taken under the in-process lock would let a wedged sibling freeze
    EVERY cron function forever, so poll LOCK_NB against a deadline; the caller picks the
    degraded mode."""
    if fcntl is not None:
        def _try_flock() -> bool:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                jobs_lock_holder.note_busy(lock_fd.fileno())
                return False

        return poll_until(_try_flock, timeout, 0.1)
    if msvcrt is not None:
        msvcrt.locking(lock_fd.fileno(), msvcrt.LK_LOCK, 1)
        return True
    return None


def _release_flock(lock_fd) -> None:
    """Unlock (best effort) and close a lock file opened for ``_acquire_flock``."""
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        elif msvcrt is not None:
            msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        lock_fd.close()


@contextlib.contextmanager
def _jobs_lock():
    """Serialize a load_jobs→modify→save_jobs critical section: in-process RLock (parallel tick
    threads) plus a cross-process flock on ``<cron dir>/.jobs.lock`` (gateway vs. CLI writes —
    otherwise a `cron pause` could be clobbered and keep firing). Nested calls in one thread
    reuse the held lock. Without a flock backend, or on flock timeout (logged loudly), it
    degrades to in-process-only locking: a briefly torn cross-process write beats a dead
    scheduler. The tick runs with no secret scope bound, so a store setting read in the section
    builds the profile's: once for all of them, not once each (10 in one advance, t_2df41ecd)."""
    depth = getattr(_jobs_lock_state, "depth", 0)
    if depth:
        _jobs_lock_state.depth = depth + 1
        try:
            yield
        finally:
            _jobs_lock_state.depth -= 1
        return

    _lock_wait_started = time.monotonic()
    with _jobs_file_lock:
        _jobs_lock_state.depth = 1
        # jobs.json stamp as of this section's load_jobs(): lets _save_jobs_unlocked skip the
        # shrink-merge parse when the file provably hasn't changed. Reset on entry/exit so stale
        # stamps from unlocked loads or prior sections can never suppress a needed merge.
        # See #80703.
        _jobs_lock_state.load_stamp = None
        _jobs_lock_state.load_baseline = None
        _jobs_lock_state.occ_notes = {}
        _jobs_lock_state.occ_unavailable = False
        _jobs_lock_state.occ_rows = {}
        lock_fd = None
        acquired = False
        try:
            try:
                ensure_dirs(output=False)  # a load in this section may refuse, and then creates nothing
                lock_fd = open(_jobs_lock_file(), "a+", encoding="utf-8")
                lock_fd.seek(0)
                jobs_lock_holder.begin_wait()
                acquired = _acquire_flock(lock_fd, _JOBS_LOCK_TIMEOUT_SECONDS)
                if acquired is False:
                    logger.error(
                        "Timed out after %.0fs waiting for the cron jobs lock (%s) — another process is holding "
                        "it. %s Proceeding with in-process locking only so the scheduler stays alive (#60703).",
                        _JOBS_LOCK_TIMEOUT_SECONDS, _jobs_lock_file(), jobs_lock_holder.describe_wait())
                    with contextlib.suppress(OSError):
                        lock_fd.close()
                    lock_fd = None
            except OSError as e:
                # A locking failure must never take down cron writes — in-process lock still held.
                logger.warning("jobs.json cross-process lock unavailable (%s); "
                               "proceeding with in-process lock only (reads only: writes in this "
                               "section refuse, ruling R4)", e)
            # A full collection stops every thread: started in here it kept the lock for all of a 28-44 s
            # pause of the gateway, and the script runner's writes were refused (t_0bc4cc90).
            with automatic_collection_held():
                # Degraded = no cross-process exclusion this section (timeout, open/lock failure, or
                # no flock backend); irreversible operator steps read it (``_jobs_lock_degraded``).
                _jobs_lock_state.degraded = not acquired
                # R4 distinguishes "the lock exists and we could not take it" (timeout, EMFILE: a
                # sibling may be writing; refuse) from "this platform has no flock backend" (nothing
                # to take; the #80624 shrink-merge is the only cross-process guard and stays in force).
                _jobs_lock_state.no_backend = acquired is None
                recorded = False
                if acquired and lock_fd is not None and fcntl is not None:
                    recorded = jobs_lock_holder.write_record(lock_fd.fileno(), _jobs_lock_file(), sys._getframe(1))
                # §5.2 wait probe (cron script runner S1): how long this section waited for both
                # locks, labelled by the function that entered it. Never raises.
                with contextlib.suppress(Exception):
                    from cron.lanes import caller_section_label, record_lock_wait

                    record_lock_wait(caller_section_label(sys._getframe(1)),
                                     time.monotonic() - _lock_wait_started)
                try:
                    # Fresh, and only now that both locks are held: a setting read before the wait
                    # (the flush's due check) may be one a sibling has changed since.
                    with override_scope_read(fresh=True), _rs.one_connection():
                        yield
                finally:
                    if lock_fd is not None:
                        if recorded:  # also: never empty a file the lock path links to
                            jobs_lock_holder.clear_record(lock_fd.fileno())
                        _release_flock(lock_fd)
        finally:
            _jobs_lock_state.depth = 0
            _jobs_lock_state.load_stamp = None
            _jobs_lock_state.load_baseline = None
            _jobs_lock_state.occ_notes = None
            _jobs_lock_state.occ_unavailable = False
            _jobs_lock_state.occ_rows = {}
            _jobs_lock_state.degraded = False
            _jobs_lock_state.no_backend = False
    # Outside the lock: the coalesced jobs.json mirror (t_94e91559) takes its own section.
    with override_scope_read():
        _mirror_after_section()


@contextlib.contextmanager
def _fire_job_lock(job_id: str, *, timeout: Optional[float] = None):
    """Serialize one job's owner mutations and external side effects. Unlike the global jobs lock
    this may be held across network delivery; scoped to one profile + job so unrelated jobs keep
    progressing. Fails closed when cross-process locking is unavailable.

    ``timeout`` bounds the WHOLE wait — the in-process lock as well as the
    cross-process flock. The gateway shutdown path is such a caller, and it
    runs on the event loop the fence holder is waiting on (t_8d085477).
    ``None`` keeps the default bound: ``_JOBS_LOCK_TIMEOUT_SECONDS`` for the
    in-process wait and again for the flock.
    """
    cron_dir = _current_cron_store().cron_dir
    lock_key = f"{cron_dir.resolve()}::{job_id}"
    with _fire_fence_locks_guard:
        local_lock = _fire_fence_locks.setdefault(lock_key, threading.RLock())

    local_timeout = _JOBS_LOCK_TIMEOUT_SECONDS
    flock_timeout = _JOBS_LOCK_TIMEOUT_SECONDS
    if timeout is not None:
        timeout = max(float(timeout), 0.0)
        local_timeout = timeout
        flock_timeout = min(flock_timeout, timeout)
    started = time.monotonic()
    if not local_lock.acquire(timeout=local_timeout):
        logger.error(
            "Timed out after %.1fs waiting for in-process fire fence of job %s (%s); failing closed",
            local_timeout, job_id, lock_key,
        )
        yield False
        return
    if timeout is not None:
        flock_timeout = max(flock_timeout - (time.monotonic() - started), 0.0)

    held_locks = _fire_fence_lock_state.__dict__.setdefault("held", {})
    if lock_key in held_locks:
        try:
            yield held_locks[lock_key]
        finally:
            local_lock.release()
        return

    try:
        ensure_dirs()
        lock_path = cron_dir / f".fire-{uuid.uuid5(uuid.NAMESPACE_URL, lock_key).hex}.lock"
        lock_fd = None
        acquired = False
        try:
            lock_fd = open(lock_path, "a+", encoding="utf-8")
            lock_fd.seek(0)
            result = _acquire_flock(lock_fd, flock_timeout)
            if result is None:  # pragma: no cover - supported platforms provide one backend
                logger.error("No cross-process lock backend for cron fire fence")
            elif not result:
                logger.error("Timed out waiting for fire fence %s; failing closed", lock_path)
            acquired = bool(result)
        except OSError as exc:
            logger.error("Cron fire fence unavailable for %s: %s", job_id, exc)

        held_locks[lock_key] = acquired
        try:
            yield acquired
        finally:
            held_locks.pop(lock_key, None)
            if lock_fd is not None:
                if acquired:
                    _release_flock(lock_fd)
                else:
                    lock_fd.close()
    finally:
        local_lock.release()


def _under_fire_fence(
    job_id: str, fn: Callable[[], Any], *, timeout: Optional[float] = None
) -> Any:
    """Run ``fn()`` holding the job's fire fence; False (fail closed) when it can't be acquired.
    ``timeout`` bounds the whole wait (see ``_fire_job_lock``)."""
    with _fire_job_lock(job_id, timeout=timeout) as acquired:
        if not acquired:
            return False
        return fn()


@contextlib.contextmanager
def fire_claim_fence(job_id: str, *, expected_owner: str):
    """Hold a per-job fence while an owner performs an external side effect. A missing record
    is accepted only for the active run that removed this exact job (#111039)."""
    with _fire_job_lock(job_id) as acquired:
        if not acquired:
            yield False
            return
        # sqlite mode: the ownership check is one committed row read, so it does not queue on
        # the global _jobs_lock (live 2026-10-26 after #2287: 6 of ~18 _jobs_lock waiters were
        # this check). The per-job fence held above is what excludes claim_job_for_fire.
        usable, job = _fast_job_view(job_id) if _rs.enabled() else (False, None)
        if not usable:
            with _jobs_lock():
                job = _locked_job_view(job_id)
        claim = job.get("fire_claim") if isinstance(job, dict) else None
        owns_claim = isinstance(claim, dict) and claim.get("by") == expected_owner
        if job is None:
            owns_claim = self_removal_delivery_allowed(job_id)
        yield owns_claim


# Fields that must never change after creation: ``id`` is a path component under OUTPUT_DIR, so an
# update could leak ``../escape``/absolute/nested values into output writes/deletes; ``owner_plugin``
# binds ownership of a plugin-created job and must stay fixed once recorded.
_IMMUTABLE_JOB_FIELDS = frozenset({"id", "paused_draft", "owner_plugin"})


def _job_output_dir(job_id: str) -> Path:
    """Resolve a job's output directory, rejecting any path-escape attempt (``..``, absolute
    paths, separators): only a single safe path component is accepted."""
    text = str(job_id or "").strip()
    if (
        not text or text in {".", ".."} or "/" in text or "\\" in text
        or Path(text).is_absolute() or Path(text).drive
    ):
        raise ValueError(f"Invalid cron job id for output path: {job_id!r}")
    return _current_cron_store().output_dir / text


def _normalize_skill_list(skill: Optional[str] = None, skills: Optional[Any] = None) -> list[str]:
    """Normalize legacy/single-skill and multi-skill inputs into a unique ordered list."""
    if skills is None:
        raw_items = [skill] if skill else []
    elif isinstance(skills, str):
        raw_items = [skills]
    else:
        raw_items = list(skills)
    normalized: list[str] = []
    for item in raw_items:
        text = str(item or "").strip()
        if text and text not in normalized:
            normalized.append(text)
    return normalized


def _apply_skill_fields(job: dict[str, Any]) -> dict[str, Any]:
    """Return a job dict with canonical `skills` and legacy `skill` fields aligned."""
    normalized = dict(job)
    skills = _normalize_skill_list(normalized.get("skill"), normalized.get("skills"))
    normalized["skills"] = skills
    normalized["skill"] = skills[0] if skills else None
    return normalized


def _coerce_job_text(value: Any, fallback: str = "") -> str:
    """Coerce legacy/hand-edited nullable cron fields to strings for readers."""
    return fallback if value is None else str(value)


def humanize_cron(expression: str) -> str:
    """Describe the numeric five-field cron forms accepted by ``parse_schedule``."""
    parts = expression.split()
    if len(parts) != 5:
        return expression
    minute, hour, day, month, weekday = parts
    months = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    weekdays = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")

    def join(items: list[str]) -> str:
        if len(items) < 3:
            return " and ".join(items)
        return f"{', '.join(items[:-1])}, and {items[-1]}"

    def numbers(field: str) -> list[int]:
        return [int(value) for value in field.split(",")]

    def clock(hour_value: int, minute_value: int = 0) -> str:
        suffix = "AM" if hour_value < 12 else "PM"
        return f"{hour_value % 12 or 12}:{minute_value:02d} {suffix}"

    def hour_scope(field: str) -> str:
        scopes = []
        for item in field.split(","):
            if "-" in item:
                start, end = (int(value) for value in item.split("-", 1))
                scopes.append(f"from {clock(start)} through {clock(end, 59)}")
            else:
                scopes.append(f"during the {clock(int(item))} hour")
        return join(scopes)

    try:
        if minute.startswith("*/"):
            time_text = f"Every {int(minute[2:])} minutes"
            if hour != "*":
                time_text += f" during each hour {hour_scope(hour)}"
        elif hour == "*":
            minute_values = numbers(minute)
            if minute_values == [0]:
                time_text = "At the start of every hour"
            else:
                label = "minute" if len(minute_values) == 1 else "minutes"
                time_text = f"At {label} {join([str(value) for value in minute_values])} past every hour"
        elif hour.startswith("*/"):
            interval = int(hour[2:])
            minute_values = numbers(minute)
            if minute_values == [0]:
                time_text = f"Every {interval} hours starting at midnight"
            else:
                time_text = f"At {join([str(value) for value in minute_values])} minutes past every {interval} hours starting at midnight"
        elif "-" in hour:
            minute_values = numbers(minute)
            if minute_values == [0]:
                time_text = f"At the start of each hour {hour_scope(hour)}"
            else:
                time_text = f"At minutes {join([str(value) for value in minute_values])} past each hour {hour_scope(hour)}"
        else:
            times = [clock(h, m) for h in numbers(hour) for m in numbers(minute)]
            time_text = f"At {join(times)}"

        if day == "*" and month == "*" and weekday == "*":
            date_text = "every day"
        elif day == "*" and month == "*":
            date_text = f"every {join([weekdays[value % 7] for value in numbers(weekday)])}"
        elif weekday == "*" and day != "*":
            day_values = numbers(day)
            day_text = f"day {day_values[0]}" if len(day_values) == 1 else f"days {join([str(value) for value in day_values])}"
            if month == "*":
                date_text = f"on {day_text} of every month"
            elif month.startswith("*/"):
                date_text = f"on {day_text}, every {int(month[2:])} months starting in January"
            else:
                month_names = [months[value - 1] for value in numbers(month)]
                if len(day_values) == len(month_names) == 1:
                    date_text = f"on {month_names[0]} {day_values[0]} every year"
                else:
                    date_text = f"on {day_text} in {join(month_names)}"
        else:
            return expression
    except (IndexError, ValueError):
        return expression

    separator = ", " if date_text.startswith("every day") else " "
    return f"{time_text}{separator}{date_text}"


# Fields whose presence in an update can turn a runnable job into an empty one.
_PAYLOAD_FIELDS = frozenset({"prompt", "script", "skill", "skills", "no_agent"})

EMPTY_PAYLOAD_ERROR = (
    "Cron job has nothing to run: the prompt is blank and no script or "
    "skill(s) are set. Provide a prompt, a script, or at least one skill."
)


def job_payload_is_empty(job: dict[str, Any]) -> bool:
    """True when a job record has nothing runnable (blank prompt, no script, no skills) AND at
    least one payload field is explicitly present. ``no_agent`` already requires a script."""
    if _coerce_job_text(job.get("prompt")).strip() or _coerce_job_text(job.get("script")).strip():
        return False
    if _normalize_skill_list(job.get("skill"), job.get("skills")):
        return False
    return any(k in job for k in ("prompt", "script", "skill", "skills"))


def _schedule_display_for_job(job: dict[str, Any]) -> str:
    display = _coerce_job_text(job.get("schedule_display")).strip()
    if display:
        return display
    schedule = job.get("schedule")
    if isinstance(schedule, dict):
        for key in ("display", "value", "expr", "run_at"):
            text = _coerce_job_text(schedule.get(key)).strip()
            if text:
                return text
    elif schedule is not None:
        return str(schedule)
    return "?"


def _normalize_job_record(job: dict[str, Any]) -> dict[str, Any]:
    """Read-safe job shape: legacy/hand-edited records may have nullable ``prompt``, ``name``,
    ``schedule_display``. Storage is untouched; consumers never crash on formatting."""
    normalized = _apply_skill_fields(job)
    schedule = normalized.get("schedule")
    if isinstance(schedule, dict) and schedule.get("kind") == "cron":
        expression = _coerce_job_text(schedule.get("expr")).strip()
        if expression:
            # Humanize on read ONLY when the stored display IS the raw cron
            # expression (or missing) -- a legacy record that never got a
            # readable display. The goal of this pass is "never show a user a
            # bare cron expression", not "restate every schedule in our own
            # words" (parity merge 2026-08-29).
            #
            # A display that DIFFERS from the expression is already readable,
            # and is often the natural phrasing the user actually typed:
            # parse_schedule accepts "every monday 9am" / "every day at 9am"
            # and deliberately keeps that wording as the display while storing
            # the compiled expr. Re-humanizing it here rewrote the user's own
            # words back at them ("At 9:00 AM, every day"), which is what the
            # unconditional form did before this guard.
            stored_display = _coerce_job_text(schedule.get("display")).strip()
            if not stored_display or stored_display == expression:
                display = humanize_cron(expression)
                normalized["schedule"] = {**schedule, "display": display}
                normalized["schedule_display"] = display
            elif _coerce_job_text(normalized.get("schedule_display")).strip() == expression:
                # The schedule dict carries a readable display but the
                # denormalized mirror is still the raw expr -- sync the mirror
                # so no consumer reading schedule_display sees the expression.
                normalized["schedule_display"] = stored_display
    job_id = _coerce_job_text(normalized.get("id"), "unknown")
    prompt = _coerce_job_text(normalized.get("prompt"))
    normalized["id"] = job_id
    normalized["prompt"] = prompt

    name = _coerce_job_text(normalized.get("name")).strip()
    if not name:
        label_source = (
            prompt
            or (normalized["skills"][0] if normalized.get("skills") else "")
            or _coerce_job_text(normalized.get("script")).strip()
            or job_id
            or "cron job"
        )
        name = label_source[:50].strip() or "cron job"
    normalized["name"] = name
    normalized["schedule_display"] = _schedule_display_for_job(normalized)
    # Derived from the scheduler-honoured ``enabled`` flag so a half-paused record cannot render
    # "paused" while still firing. See effective_job_state().
    normalized["state"] = effective_job_state(normalized)
    return normalized


def _has_pause_marker(job: dict[str, Any]) -> bool:
    """True when the record carries any operator-facing pause signal."""
    return _coerce_job_text(job.get("state")).strip() == "paused" or bool(job.get("paused_at"))


def is_job_runnable(job: dict[str, Any]) -> bool:
    """True iff the scheduler may fire this job: ``enabled`` plus pause markers as a second gate so
    a contradictory half-paused record never fires even before self-heal runs."""
    return bool(job.get("enabled", True)) and not _has_pause_marker(job)


def effective_job_state(job: dict[str, Any]) -> str:
    """Operator-facing state derived from ``enabled``: an enabled job must never display as paused
    (list looked frozen while jobs kept firing). Terminal states are preserved regardless."""
    stored = _coerce_job_text(job.get("state")).strip()
    if stored in {"completed", "error"}:
        return stored
    if not job.get("enabled", True):
        if _has_pause_marker(job) or stored == "paused":
            return "paused"
        return stored or "paused"
    # enabled=true is authoritative: never claim paused
    if stored == "paused" or job.get("paused_at"):
        return "scheduled"
    return stored or "scheduled"


def is_terminal_job(job: dict[str, Any]) -> bool:
    """Return whether a job record is in a terminal scheduler state."""
    return job.get("state") in {"completed", "error"}


def _is_recoverable_error_job(job: dict[str, Any]) -> bool:
    """True for a recurring job stuck in ``state=error`` (set ONLY when ``compute_next_run()`` fails
    for a cron/interval job: croniter missing, malformed schedule). Such a job still has future
    occurrences once the issue resolves, so treating it as terminal would block due-scan self-heal,
    pre-advance, dispatch claim and ``resume_job`` — wedging it forever.

    Unlike ``state=completed`` (a one-shot that genuinely has no more occurrences, ever), an error-state
    recurring job still has a schedule with future occurrences once the underlying issue resolves — it is
    stuck pending a ``next_run_at`` recompute, not truly done. See #16265.
    """
    return (
        job.get("state") == "error"
        and (job.get("schedule") or {}).get("kind") in {"cron", "interval"}
    )


def _secure_dir(path: Path):
    """Owner-only (0700) via the shared helper, so cron/ and cron/output honor the same managed/
    container/HERMES_HOME_MODE rules as the rest of HERMES_HOME (#10757)."""
    from hermes_cli.config import _secure_dir as _shared_secure_dir
    _shared_secure_dir(path)


def _secure_file(path: Path):
    """Owner-only (0600) via the shared helper (managed/container skip included)."""
    from hermes_cli.config import _secure_file as _shared_secure_file
    _shared_secure_file(path)


def _preserve_file_ownership(path: Path, before: Optional[os.stat_result]) -> None:
    """Restore a rewritten file's previous owner (POSIX, root writer only): atomic replace makes the
    file owned by the writer's euid, so a root CLI write (e.g. ``docker exec``) against the
    unprivileged gateway's store would flip jobs.json to root:root 0600 and lock the ticker out.
    Never follows a link, which the directory's owner can swap in: pass the path the publish returned."""
    if before is None or os.name != "posix":
        return
    geteuid = getattr(os, "geteuid", None)
    getegid = getattr(os, "getegid", None)
    if geteuid is None or getegid is None:
        return
    try:
        euid = geteuid()
        if euid != 0 or (before.st_uid, before.st_gid) == (euid, getegid()):
            return  # unprivileged writer, or already ours before the rewrite
        os.chown(path, before.st_uid, before.st_gid, follow_symlinks=False)
    except OSError as e:
        logger.warning(
            "Could not restore ownership of %s to uid=%s gid=%s after rewrite: %s "
            "— if the gateway runs as a different user, its cron ticker may now "
            "be locked out (see issue #68483).",
            path, before.st_uid, before.st_gid, e)


def _is_named_profile_path(path: Path) -> bool:
    """True if *path* is under ``<hermes_home>/profiles/<name>/`` (default/custom homes are not).
    Checks the resolved path (symlinked parents) and the raw path (symlinked profile homes)."""
    with contextlib.suppress(OSError, RuntimeError):
        if "profiles" in path.resolve().parts:
            return True
    return "profiles" in path.parts


def _ensure_cron_dir(cron_dir: Path) -> None:
    """Create a cron directory without resurrecting a deleted profile home: a stale multiplex
    scheduler may still hold a deleted profile's path, so named profiles use ``parents=False`` and
    fail closed. Default/custom homes keep ``parents=True`` so first-run creation works."""
    if _is_named_profile_path(cron_dir):
        cron_dir.mkdir(exist_ok=True)
        return
    cron_dir.mkdir(parents=True, exist_ok=True)


def ensure_dirs(*, output: bool = True):
    """Ensure cron directories exist with secure permissions; without *output* only the one the store is in."""
    store = _current_cron_store()
    from hermes_cli.config_home import refuse_release_root
    refusal = refuse_release_root(store.cron_dir.parent, "keep cron state (chmod, fire locks) in")
    if refusal:
        raise PermissionError(refusal)
    for folder in (store.cron_dir, *([store.output_dir] if output else [])):
        _ensure_cron_dir(folder)
        _secure_dir(folder)


# --- Schedule Parsing ---

def normalize_repeat_value(repeat: Any) -> Optional[int]:
    """Coerce a repeat value (int or user-facing string) into ``Optional[int]``:
    ``'forever'``-family -> None, ``'once'``-family -> 1, numeric -> int, 0/negative -> None,
    else ValueError.

    The tool schema exposes ``repeat`` as an integer, but agents and users legitimately pass the user-facing
    strings ``'forever'``/``'once'`` or numeric strings (``'3'``). Uncoerced strings previously died with
    ``'<=' not supported between instances of 'str' and 'int'`` at create
    (#66824/#64520/#7142/#71987/#95706) and were stored raw by update paths, breaking ``mark_job_run``
    later.
    """
    if repeat is None:
        return None
    if isinstance(repeat, str):
        repeat_str = repeat.strip().lower()
        if repeat_str in ("forever", "infinite", "inf", "none", ""):
            return None
        if repeat_str in ("once", "one", "1x"):
            return 1
        try:
            repeat = int(repeat_str)
        except ValueError:
            raise ValueError(
                f"Invalid repeat value {repeat!r}: use an integer, "
                f"'forever', or 'once'."
            )
    return None if repeat <= 0 else int(repeat)


_DURATION_MULTIPLIERS = {'m': 1, 'h': 60, 'd': 1440}


def parse_duration(s: str) -> int:
    """Parse a duration into minutes: "30m" → 30, "2h" → 120, "1d" → 1440, bare "hour" → 60."""
    s = s.strip().lower()
    match = re.match(r'^(\d*)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$', s)
    if not match:
        raise ValueError(
            f"Invalid duration: '{s}'. Use format like '30m', '2h', '1d', "
            "or a bare unit like 'hour' (defaults to 1).")
    value = int(match.group(1)) if match.group(1) else 1
    return value * _DURATION_MULTIPLIERS[match.group(2)[0]]


# Day-spec phrases for "every monday 9am" / "every day at 9am". Cron weekday numbering is
# 0=Sunday … 6=Saturday (croniter's default).
_WEEKDAY_TO_CRON_DOW = {
    "sunday": "0", "sun": "0",
    "monday": "1", "mon": "1",
    "tuesday": "2", "tue": "2", "tues": "2",
    "wednesday": "3", "wed": "3", "weds": "3",
    "thursday": "4", "thu": "4", "thur": "4", "thurs": "4",
    "friday": "5", "fri": "5",
    "saturday": "6", "sat": "6",
}

# Keyword day-specs that expand to a cron weekday field.
_DAYSPEC_TO_CRON_DOW = {
    "day": "*", "daily": "*", "everyday": "*",
    "weekday": "1-5", "weekdays": "1-5",
    "weekend": "0,6", "weekends": "0,6",
}


def _parse_clock_time(text: str) -> Optional[tuple]:
    """Parse ``9am``/``9:30am``/``14:00``/``7`` (bare 24h hour)/``noon``/``midnight`` into a
    24-hour ``(hour, minute)`` tuple, or None when unrecognized."""
    t = text.strip().lower().replace(" ", "")
    if not t:
        return None
    if t in ("noon", "midday"):
        return (12, 0)
    if t == "midnight":
        return (0, 0)
    match = re.match(r'^(\d{1,2})(?::(\d{2}))?(am|pm)?$', t)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = match.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return (hour, minute)


def _natural_every_to_cron(rest: str) -> Optional[str]:
    """Convert ``<when> [at] <time>`` ("monday 9am", "weekday at 9am", "monday, wednesday at 9am")
    to a 5-field cron expr, or None so ``parse_schedule`` can fall back to the interval path."""
    tokens = rest.lower().replace(",", " ").split()
    if not tokens:
        return None
    # Leading day tokens: a keyword spec ("weekdays") or a comma/"and"-separated weekday list.
    dow = _DAYSPEC_TO_CRON_DOW.get(tokens[0])
    idx = 1
    if dow is None:
        days = []
        idx = len(tokens)
        for i, tok in enumerate(tokens):
            if tok == "and":
                continue
            mapped = _WEEKDAY_TO_CRON_DOW.get(tok)
            if mapped is None:
                idx = i
                break
            if mapped not in days:
                days.append(mapped)
        if not days:
            return None
        dow = ",".join(days)
    time_tokens = tokens[idx:]
    if time_tokens and time_tokens[0] == "at":  # optional separator: "every day at 9am"
        time_tokens = time_tokens[1:]
    if not time_tokens:
        return None
    parsed = _parse_clock_time(" ".join(time_tokens))
    if parsed is None:
        return None
    hour, minute = parsed
    return f"{minute} {hour} * * {dow}"


def _cron_schedule(
    expr: str, display: str, missing_croniter: str, invalid_label: str
) -> dict[str, Any]:
    """Validate a cron expression with croniter and build the stored schedule dict."""
    if not _ensure_croniter() or croniter is None:
        raise ValueError(f"{missing_croniter} Install with: pip install croniter")
    try:
        croniter(expr)
    except Exception as e:
        raise ValueError(f"Invalid {invalid_label} '{display}': {e}")
    return {"kind": "cron", "expr": expr, "display": display}


def _interval_schedule(minutes: int) -> dict[str, Any]:
    return {"kind": "interval", "minutes": minutes, "display": f"every {minutes}m"}


def parse_schedule(schedule: str, *, timezone: Any = None) -> dict[str, Any]:
    """Parse a schedule string into ``{"kind": "once"|"interval"|"cron", ...}`` with ``run_at`` /
    ``minutes`` / ``expr``. "30m" and "every 30m" are recurring intervals; "every monday 9am" and
    "0 9 * * *" are cron; an ISO timestamp is once — offset-less, it is the wall clock of the job's
    pinned *timezone* (record or zone name, as for ``compute_next_run``), else the profile's."""
    schedule = schedule.strip()
    original = schedule
    schedule_lower = schedule.lower()

    # Natural day/time phrase → cron ("every monday 9am", or sans prefix "weekdays at 9am");
    # any other "every X" → recurring interval.
    is_every = schedule_lower.startswith("every ")
    rest = schedule[6:].strip() if is_every else schedule_lower
    cron_expr = _natural_every_to_cron(rest)
    # Reuse the same helper — the phrase shape is identical without the "every " prefix. See #51975.
    if cron_expr is not None:
        example = "every monday 9am" if is_every else "weekdays at 9am"
        return _cron_schedule(
            cron_expr, original,
            f"Weekday/time schedules like '{example}' require the 'croniter' package.", "schedule")
    if is_every:
        return _interval_schedule(parse_duration(rest))

    # Cron expression (5-6 fields). Letters are allowed so named months/weekdays (JAN-DEC, MON-FRI)
    # reach croniter, which supports them.
    parts = schedule.split()
    if len(parts) >= 5 and all(re.match(r'^[A-Za-z\d\*\-,/]+$', p) for p in parts[:5]):
        return _cron_schedule(
            schedule, humanize_cron(schedule), "Cron expressions require 'croniter' package.", "cron expression")
    # ISO timestamp (contains T or looks like date)
    if 'T' in schedule or re.match(r'^\d{4}-\d{2}-\d{2}', schedule):
        try:
            dt = datetime.fromisoformat(schedule)
            # Naive timestamps become aware in the job's pinned zone, else the CONFIGURED Hermes
            # timezone (not server-local): the due-check compares against hermes_time.now().
            # Make naive timestamps timezone-aware at parse time so the stored value doesn't depend on the
            # system timezone matching at check time. UTC) while now() runs in Asia/Kolkata, the stored
            # instant would land hours off from the user's wall-clock intent — far enough that one-shots
            # never become due and recurring jobs fire at the wrong time. Using the configured zone makes
            # "20:07" mean 20:07 on the same clock the scheduler checks against (#51021).
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=jobs_time.zone_for_job(timezone) or _hermes_now().tzinfo)
            return {
                "kind": "once",
                "run_at": dt.isoformat(),
                "display": f"once at {dt.strftime('%Y-%m-%d %H:%M')}"
            }
        except ValueError as e:
            raise ValueError(f"Invalid timestamp '{schedule}': {e}")

    # "in 30m"/"in 2h" is the explicit one-shot-by-duration form; a bare duration ("30m") is a
    # RECURRING interval per the documented tool contract.
    if schedule_lower.startswith("in "):
        duration_str = schedule[3:].strip()
        try:
            minutes = parse_duration(duration_str)
        except ValueError:
            raise ValueError(
                f"Invalid duration '{duration_str}' after 'in '. Use e.g. 'in 30m', 'in 2h'.")
        now = _hermes_now()
        # Durations measure elapsed time, not wall-clock hours across a DST transition.
        run_at = (now.astimezone(UTC) + timedelta(minutes=minutes)).astimezone(now.tzinfo)
        return {"kind": "once", "run_at": run_at.isoformat(), "display": f"once in {duration_str}"}
    with contextlib.suppress(ValueError):
        return _interval_schedule(parse_duration(schedule))

    raise ValueError(
        f"Invalid schedule '{original}'. Use:\n"
        f"  - Interval: '30m', 'every 30m', 'every 2h' (recurring)\n"
        f"  - One-shot delay: 'in 30m', 'in 2h' (fires once)\n"
        f"  - Weekly/daily: 'every monday 9am', 'weekdays at 9am' (recurring)\n"
        f"  - Cron: '0 9 * * *' (cron expression)\n"
        f"  - Timestamp: '2026-02-03T14:00:00' (one-shot at time)"
    )


def _ensure_aware(dt: datetime, target_tz: Optional[Any] = None) -> datetime:
    """Aware datetime in *target_tz*, defaulting to the configured Hermes timezone. Legacy naive
    values are read as *system-local* wall time (what created them) then converted, preserving
    ordering across timezone changes and avoiding false not-due results.

    The due scan passes the JOB's pinned zone here: every downstream cron predicate compares wall
    clocks, so normalizing a pinned job's instant into the profile zone makes a due occurrence
    look still-in-the-future and the repair path re-anchors past it (job lost, never fired)."""
    target_tz = target_tz or _hermes_now().tzinfo
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.now().astimezone().tzinfo).astimezone(target_tz)
    return dt.astimezone(target_tz)


def _elapsed_seconds(later: datetime, earlier: datetime) -> float:
    """Return elapsed seconds between aware instants, independent of wall time."""
    return (later.astimezone(UTC) - earlier.astimezone(UTC)).total_seconds()


def _instant_after(left: datetime, right: datetime) -> bool:
    """Whether *left* is a later absolute instant than *right*."""
    return left.astimezone(UTC) > right.astimezone(UTC)


def _instant_at_or_before(left: datetime, right: datetime) -> bool:
    """Whether *left* is at or before *right* as an absolute instant."""
    return left.astimezone(UTC) <= right.astimezone(UTC)


def _instant_before(left: datetime, right: datetime) -> bool:
    """Whether *left* is an earlier absolute instant than *right*."""
    return left.astimezone(UTC) < right.astimezone(UTC)


def _seconds_after(dt: datetime, seconds: float) -> datetime:
    """*dt* plus real *seconds*, in *dt*'s zone. Aware ``+ timedelta`` is wall-clock arithmetic
    that drops ``fold``, so inside a fall-back hour it lands an hour off."""
    return (dt.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(dt.tzinfo)


def _parse_aware(value: Any, zone: Optional[Any] = None) -> Optional[datetime]:
    """``_ensure_aware(datetime.fromisoformat(value), zone)``, or None when *value* is not a
    parseable ISO string."""
    try:
        return _ensure_aware(datetime.fromisoformat(value), zone)
    except Exception:
        return None


def _timezone_offset_mismatch(stored: datetime, current: datetime) -> bool:
    """True when a stored aware timestamp uses a different UTC offset. Naive values return False:
    they are normalized by ``_ensure_aware`` and intentionally never take the offset-repair path."""
    if stored.tzinfo is None or current.tzinfo is None:
        return False
    return stored.utcoffset() != current.utcoffset()


def _stored_wall_clock_is_future(stored: datetime, current: datetime) -> bool:
    """True when the stored local wall-clock time has not arrived yet. Cron expresses wall-clock
    intent; after a timezone change an old offset can make a future run look due (21:00+10 →
    13:00+02). Comparing naive wall clocks separates that from a genuine miss."""
    return stored.replace(tzinfo=None) > current.replace(tzinfo=None)


def _recoverable_oneshot_run_at(
    schedule: dict[str, Any], now: datetime, *, last_run_at: Optional[str] = None,
    zone: Optional[Any] = None,
) -> Optional[str]:
    """One-shot run time if still eligible: a small grace window covers jobs created just after
    their minute; once run, a one-shot is never eligible again. *zone* is the job's pinned zone
    (an offset-less ``run_at`` is that zone's wall clock)."""
    if not isinstance(schedule, dict) or schedule.get("kind") != "once" or last_run_at:
        return None
    run_at = schedule.get("run_at")
    run_at_dt = jobs_time.oneshot_instant(run_at, zone) if run_at else None
    if run_at_dt is not None and _elapsed_seconds(now, run_at_dt) <= ONESHOT_GRACE_SECONDS:
        return run_at
    return None


_MIN_GRACE_SECONDS = 120
_MAX_GRACE_SECONDS = 7200


def _compute_grace_seconds(schedule: dict, grace_minutes: Any = None) -> int:
    """How late a job can be and still catch up rather than fast-forward: half the period, clamped
    to [120s, 2h], so daily jobs catch up but frequent jobs fast-forward quickly.

    A per-job ``grace_minutes`` overrides that window (0 = never catch up), floored at the
    120s tick tolerance: the ticker always fires a few seconds after the slot, so a 0s window
    would classify every on-time run as missed."""
    override = jobs_time.grace_seconds_override(grace_minutes)
    if override is not None:
        return max(override, _MIN_GRACE_SECONDS)
    period_seconds = _schedule_cadence_seconds(schedule)
    if not period_seconds:
        return _MIN_GRACE_SECONDS
    return max(_MIN_GRACE_SECONDS, min(int(period_seconds) // 2, _MAX_GRACE_SECONDS))


# A recurring dispatch within this many seconds of schedule renders "on time": a busy once-a-minute
# ticker can slip a couple of minutes — normal cadence, not gateway downtime.
# See #99879.
_LATE_DISPATCH_TOLERANCE_SECONDS = 300


def _classify_dispatch_lateness(lateness_seconds: float, grace_seconds: int) -> str:
    """``on_time`` (within ticker slack), ``late`` (within the catch-up grace window), or
    ``catch_up`` (beyond grace; accumulated misses skipped, executed once now)."""
    if lateness_seconds > grace_seconds:
        return "catch_up"
    if lateness_seconds > _LATE_DISPATCH_TOLERANCE_SECONDS:
        return "late"
    return "on_time"


# Recovery counter for recurring jobs wedged in stale ``last_status == "error"`` with a future
# next_run_at.
_persisted_error_recoveries: int = 0
# Bounded in-memory history kept by every probe-visible fire-path counter.
_TELEMETRY_RECENT_HISTORY = 20
_persisted_error_recoveries_recent: list = []


def _job_is_stale_error_recurring(
    job: dict[str, Any], schedule: dict[str, Any], now: datetime,
) -> bool:
    """True when a recurring job (caller-checked) is wedged in a stale persisted error state:
    ``last_status == "error"``, not running in this process (never re-arm a live run underneath
    itself), and ``last_run_at`` older than ``cadence + grace`` (a job merely erroring-and-retrying
    on schedule stays fresh and is not flagged). A transfer's copy counts from its first resume
    when that is later (``SKIP_MISSED_RESUMED_AT``): its old run happened on another computer.

    Condition (all must hold): * it has NOT successfully re-fired within its natural cadence — its
    ``last_run_at`` is older than ``cadence + grace``, so this is not a normal transient-error retry that
    will fire on its own soon, it is a job that has been sitting errored for a full period with no recovery;
    See #62002.
    """
    if job.get("last_status") != "error":
        return False
    from cron.quota_hold import hold_active
    if hold_active(job, now):
        return False  # deliberately parked past a provider usage window, not wedged (#89376)
    if _job_running_in_this_process(str(job.get("id") or "")):
        return False
    # A fresh fire_claim means the job is running in ANOTHER process sharing this
    # store, not wedged; re-arming it here would only claim-fight the live run.
    if _claim_is_live(job.get("fire_claim"), now, FIRE_CLAIM_TTL_SECONDS):
        return False
    last_run = job.get("last_run_at")
    last_run_dt = _parse_aware(last_run) if last_run else None
    if last_run_dt is None:
        return False
    resumed = job.get(SKIP_MISSED_RESUMED_AT)
    resumed_dt = _parse_aware(resumed) if resumed else None
    if resumed_dt is not None and _instant_after(resumed_dt, last_run_dt):
        last_run_dt = resumed_dt
    age_seconds = _elapsed_seconds(now, last_run_dt)
    if age_seconds < 0:
        return False
    grace = _compute_grace_seconds(schedule)
    cadence_seconds = _schedule_cadence_seconds(schedule)
    if cadence_seconds is None:
        # Unknown cadence: fall back to the grace window, never re-arming anything younger than it.
        cadence_seconds = grace
    return age_seconds > (cadence_seconds + grace)


# Per-expr cache for _schedule_cadence_seconds' croniter measurements.
_cron_cadence_cache: dict[str, Optional[float]] = {}


def _schedule_cadence_seconds(schedule: dict[str, Any]) -> Optional[float]:
    """Approximate schedule period in seconds, or None (croniter missing / malformed expr). Cron
    results are cached per expr because this runs under ``_jobs_lock`` every tick; the gap can vary
    with base time for irregular exprs, acceptable for a staleness *threshold*."""
    if not isinstance(schedule, dict):
        return None
    kind = schedule.get("kind")
    if kind == "interval":
        minutes = schedule.get("minutes")
        try:
            return float(minutes) * 60.0 if minutes else None
        except (TypeError, ValueError):
            return None
    if kind != "cron" or not _ensure_croniter() or croniter is None:
        return None
    expr = schedule.get("expr")
    if not expr:
        return None
    if expr in _cron_cadence_cache:
        return _cron_cadence_cache[expr]
    try:
        it = croniter(expr, _hermes_now())
        first = it.get_next(datetime)
        gap = (it.get_next(datetime) - first).total_seconds()
        result = gap if gap > 0 else None
    except Exception:
        result = None
    # Hard bound so deleted/edited exprs can't grow the cache unboundedly in a long-lived gateway.
    if len(_cron_cadence_cache) >= 256:
        _cron_cadence_cache.clear()
    _cron_cadence_cache[expr] = result
    return result


def _append_telemetry_record(filename: str, entry: dict[str, Any], recent: list) -> None:
    """Record ``entry`` in the bounded ``recent`` list and append to ``<cron_dir>/<filename>``
    (best effort — telemetry must never break a tick). Counters stay module-level ints per
    metric because tests reset them by name."""
    recent.append(entry)
    del recent[:-_TELEMETRY_RECENT_HISTORY]
    try:
        path = _current_cron_store().cron_dir / filename
        _ensure_cron_dir(path.parent)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception as exc:
        logger.debug("Could not append %s record: %s", filename, exc)


def _record_persisted_error_recovery(job: dict[str, Any], previous_next_run: str) -> None:
    """Persist a countable, probe-visible signal for one stale-error re-arm."""
    global _persisted_error_recoveries
    entry = {
        "job_id": job.get("id"),
        "name": job.get("name") or job.get("id"),
        "previous_next_run_at": previous_next_run,
        "rearmed_at": _hermes_now().isoformat(),
    }
    _persisted_error_recoveries += 1
    _append_telemetry_record(
        "persisted_error_recoveries.jsonl", entry, _persisted_error_recoveries_recent)


def get_persisted_error_recovery_stats() -> dict[str, Any]:
    """Probe-visible snapshot of persisted-error recoveries."""
    return {
        "persisted_error_recoveries": _persisted_error_recoveries,
        "recent": list(_persisted_error_recoveries_recent),
    }


def _cron_next_run_matches_expr(schedule: dict[str, Any], next_run_dt: datetime) -> bool:
    """Whether ``next_run_dt`` is an occurrence of the schedule's current expr (detects a
    hand-edited ``schedule.expr`` whose stored ``next_run_at`` came from the old one).
    Best-effort: anything uncheckable (non-cron, no expr, no croniter, malformed) reports a
    match.

    A direct ``jobs.json`` edit can change ``schedule.expr`` while leaving the stored ``next_run_at``
    computed under the *old* expression (#93049). The stored instant is stale exactly when it is not an
    occurrence of the current expression. Validation is best-effort: anything that cannot be checked
    (non-cron kind, missing expr, croniter unavailable, malformed input) reports a match so the fire path
    keeps its existing semantics.
    """
    if schedule.get("kind") != "cron":
        return True
    expr = schedule.get("expr")
    if not expr or not _ensure_croniter() or croniter is None:
        return True
    try:
        # Last occurrence at-or-before the instant: base one second past it so an exact hit is
        # included, then compare at second granularity (croniter is second-precision).
        prev = croniter(str(expr), next_run_dt + timedelta(seconds=1)).get_prev(datetime)
        return abs((prev - next_run_dt).total_seconds()) < 1.0
    except Exception:
        return True


# Classifications for a due cron instant NOT on the current expr (see
# _classify_stale_cron_next_run).
STALE_CRON_MATCH = "match"
STALE_CRON_TIMEZONE_MIGRATION = "timezone_migration"
STALE_CRON_EXPR_EDIT = "expr_edit"


def _classify_stale_cron_next_run(
    schedule: dict[str, Any], raw_next_run_dt: datetime, next_run_dt: datetime,
) -> str:
    """Explain WHY a stored ``next_run_at`` misses the current cron lattice; the causes need
    opposite actions. ``expr_edit``: a hand edit changed ``schedule.expr`` — re-anchor WITHOUT
    firing. ``timezone_migration``: only the offset representation changed (legacy UTC rows
    normalized into the profile tz); treating it as an edit would skip a due, never-fired
    occurrence. Discriminator: normalization moved the wall clock AND the stored instant's OWN
    wall clock is a legal occurrence (when offsets agree a genuine expr edit can never be misread
    as a migration).

    * ``expr_edit`` — a direct ``jobs.json`` edit changed ``schedule.expr`` while leaving ``next_run_at``
    computed under the old one (#93049). Upgrading from a UTC-scheduling build to one that honours the
    profile timezone leaves legacy rows like ``2026-09-02T04:00:00+00:00`` for ``0 4 * * *``; normalizing to
    Europe/Brussels turns that into ``06:00+02``, which the expression excludes. Treating it as a stale edit
    re-anchored to tomorrow and silently skipped a due occurrence that had never fired.
    """
    if _cron_next_run_matches_expr(schedule, next_run_dt):
        return STALE_CRON_MATCH
    wall_clock_shifted = raw_next_run_dt.replace(tzinfo=None) != next_run_dt.replace(tzinfo=None)
    if wall_clock_shifted and _cron_next_run_matches_expr(schedule, raw_next_run_dt):
        return STALE_CRON_TIMEZONE_MIGRATION
    return STALE_CRON_EXPR_EDIT


# Offset-migration catch-ups on the fire path: climbing after a deploy = draining; steady = TZ
# churn.
_timezone_migration_catchups: int = 0
_timezone_migration_catchups_recent: list = []


def _record_timezone_migration_catchup(
    job: dict[str, Any], raw_next_run_dt: datetime, next_run_dt: datetime,
) -> None:
    """Persist a countable signal for one offset-migration catch-up fire."""
    global _timezone_migration_catchups
    entry = {
        "job_id": job.get("id"),
        "name": job.get("name") or job.get("id"),
        "expr": (job.get("schedule") or {}).get("expr"),
        "stored_next_run_at": raw_next_run_dt.isoformat(),
        "normalized_next_run_at": next_run_dt.isoformat(),
        "fired_at": _hermes_now().isoformat(),
    }
    _timezone_migration_catchups += 1
    _append_telemetry_record(
        "timezone_migration_catchups.jsonl", entry, _timezone_migration_catchups_recent)


def get_timezone_migration_catchup_stats() -> dict[str, Any]:
    """Probe-visible snapshot of offset-migration catch-up fires."""
    return {
        "timezone_migration_catchups": _timezone_migration_catchups,
        "recent": list(_timezone_migration_catchups_recent),
    }


def compute_next_run(
    schedule: dict[str, Any], last_run_at: Optional[str] = None, *, timezone: Any = None,
) -> Optional[str]:
    """Compute the next run time for a schedule as an ISO string, or None if no more runs.

    *timezone* is the job's pinned IANA zone (a job record or a bare zone name); None inherits
    the profile's configured zone. Every caller that advances a job's ``next_run_at`` must pass
    it, or a pinned job is computed in the wrong zone and jumps a slot."""
    now = _hermes_now()
    if not isinstance(schedule, dict):
        return None
    kind = schedule.get("kind")
    job_zone = jobs_time.zone_for_job(timezone)
    if kind == "once":
        return _recoverable_oneshot_run_at(
            schedule, now, last_run_at=last_run_at, zone=job_zone)
    # Recurring kinds anchor on last_run_at so a restart doesn't re-anchor the schedule.
    base_time = (_parse_aware(last_run_at) if last_run_at else None) or now
    if kind == "interval":
        minutes = schedule.get("minutes")
        if minutes is None:
            return None
        # Add in UTC so an interval keeps its duration when the profile's UTC offset changes.
        next_run = base_time.astimezone(UTC) + timedelta(minutes=minutes)
        return next_run.astimezone(base_time.tzinfo).isoformat()
    if kind == "cron":
        expr = schedule.get("expr")
        if not expr:
            return None
        if not _ensure_croniter():
            logger.warning(
                "Cannot compute next run for cron schedule %r: 'croniter' is "
                "not installed. croniter is a core dependency as of v0.9.x; "
                "reinstall hermes-agent or run 'pip install croniter' in your runtime env "
                "(interpreter: %s).",
                expr, sys.executable)
            return None
        # Anchor cron matching to the CONFIGURED IANA timezone's WALL CLOCK,
        # not to the UTC offset carried by ``base_time``. croniter ignores
        # the tzinfo on its start time and uses the start's UTC offset as its
        # working offset, so a ``last_run_at`` stored in UTC (+00:00) would
        # push the next fire to 09:00 UTC instead of 09:00 local, and DST
        # transition days (spring-forward / fall-back) would land one hour off
        # (08:00 or 10:00). Render the base as the configured zone's naive
        # wall clock for croniter, then re-attach the zone to the result, so
        # the wall-clock hour stays correct every calendar day, including DST
        # boundaries (morning-routine 09:00 America/Toronto).
        # Fall back to the base's own zone only when nothing is configured.
        zone = job_zone or get_timezone() or base_time.tzinfo
        if croniter is None:
            return None
        base_wall = base_time.astimezone(zone).replace(tzinfo=None)
        it = croniter(expr, base_wall)
        # Strictly-after guard for the DST fall-back hour (qwen-code#11723 class):
        # attaching the zone to a naive wall clock resolves the repeated autumn hour
        # to its EARLIER occurrence (fold=0), so a base inside the second occurrence
        # got a "next run" up to an hour in the PAST — the fire path would re-fire
        # immediately and re-anchor, looping. Try both folds of each candidate wall
        # clock and return the earliest instant strictly after the base; a repeated
        # hour has two instants, so two candidates always suffice.
        base_ts = base_time.timestamp()
        next_wall = it.get_next(datetime)
        for _ in range(2):
            for fold in (0, 1):
                candidate = next_wall.replace(tzinfo=zone, fold=fold)
                if candidate.timestamp() > base_ts:
                    return candidate.isoformat()
            next_wall = it.get_next(datetime)
        return next_wall.replace(tzinfo=zone).isoformat()
    return None


# --- Ticker heartbeat (liveness signal for `hermes cron status`) ---

# Key on a recurring ``interval`` job: the instant the in-flight fire started
# (the tick/claim time that consumed a due ``next_run_at``). Written by the fire
# paths (``advance_next_runs`` for the ticker, ``claim_job_for_fire`` for
# external providers) and consumed + cleared by ``mark_job_run``, which re-arms
# the job at the first ``fire_at + k*interval`` after the run finished.
#
# Why not the finish time (the pre-t_b2f58c48 behaviour): ``finish + N`` always
# lands a few seconds AFTER tick k+N (the ticker waits 60 s between scans), so
# the job was only due on tick k+N+1 and every ``every N m`` job ran every N+1
# minutes. Why not the old ``next_run_at`` value: its phase is arbitrary, so a
# slot a few seconds after the tick phase fires ~1 tick late and the skip rule
# below then drops the next slot. The fire time is a tick, but scans run on a
# fixed 60 s cadence and the stamp is taken after the scan, so a TICKER fire
# (``INTERVAL_FIRE_TICK_KEY``) is re-armed half a tick early to be due on tick
# k+N. An external provider (Chronos) re-arms its callback at the exact stored
# slot with no poll to absorb an offset, so it is re-armed at ``fire_at + N``.
INTERVAL_FIRE_AT_KEY = "interval_fire_at"
INTERVAL_FIRE_TICK_KEY = "interval_fire_tick"


def _record_interval_fire(job: dict[str, Any], now: datetime, *, tick: bool = False) -> None:
    """Stash when an interval fire started (see INTERVAL_FIRE_AT_KEY).

    Only recorded when the job is actually due (``next_run_at <= now``), so a
    second fire-path call for the same fire (the ticker advances, then claims)
    sees the already-advanced future value and keeps the first stamp.
    ``tick`` marks a built-in ticker fire (``advance_next_runs``), which is re-armed half a
    tick early; an external provider's claim leaves it unset.
    """
    if (job.get("schedule") or {}).get("kind") != "interval":
        return
    slot = job.get("next_run_at")
    if not slot:
        return
    try:
        if _ensure_aware(datetime.fromisoformat(slot)) <= now:
            job[INTERVAL_FIRE_AT_KEY] = now.isoformat()
            if tick:
                job[INTERVAL_FIRE_TICK_KEY] = True
            else:
                job.pop(INTERVAL_FIRE_TICK_KEY, None)
    except (TypeError, ValueError):
        pass


def _next_interval_slot(
    schedule: dict[str, Any], fire_at: Optional[str], now: datetime, tick: bool = False
) -> Optional[str]:
    """First ``fire_at + k*interval`` (k >= 1) strictly after ``now``, less the half-tick slack
    for a ticker fire (``tick``). With the slack, a run that outlasts half a tick is re-armed up to
    30 s BEFORE ``now``: it is due on the next tick and runs there once. Readers that treat a past
    ``next_run_at`` as late all allow at least 120 s (``_compute_grace_seconds``: catch-up
    fast-forward, ``cron_health._is_overdue``; ``_classify_dispatch_lateness``: 300 s).

    Slots that elapsed while an over-long run was in flight are skipped, never
    fired, so a slot cannot fire twice and missed slots do not burst. Returns
    None when the anchor or interval is unusable (caller falls back to
    ``compute_next_run``).
    """
    if not fire_at:
        return None
    try:
        period = timedelta(minutes=float(schedule.get("minutes")))
        anchor = _ensure_aware(datetime.fromisoformat(fire_at))
    except (TypeError, ValueError):
        return None
    if period <= timedelta(0):
        return None
    # Step in UTC (same rule as compute_next_run): aware-datetime + timedelta is
    # wall-clock arithmetic, so across a DST fall-back the local sum lands an hour
    # short of ``k * interval`` of real time.
    anchor_utc = anchor.astimezone(UTC)
    now_utc = now.astimezone(UTC)
    k = int((now_utc - anchor_utc) // period) + 1 if now_utc >= anchor_utc else 1
    # A ticker fire is armed half a tick early (t_ed8ce7a2). The ticker runs on a fixed cadence,
    # so tick k+N starts exactly N minutes after tick k, while ``fire_at`` was stamped a moment
    # after tick k's due scan: ``fire_at + N`` landed just after tick k+N's scan and every row
    # ran one tick late. External providers re-arm at the exact slot, so they get no slack.
    slack = min(timedelta(seconds=TICKER_INTERVAL_SECONDS / 2), period / 2) if tick else timedelta(0)
    return (anchor_utc + k * period - slack).astimezone(anchor.tzinfo).isoformat()


def _write_marker(name: str, text: str, tmp_prefix: str) -> None:
    """Atomic (never torn) best-effort marker write; failures swallowed so markers never break the
    tick."""
    try:
        ensure_dirs()
        atomic_write_text(_current_cron_store().cron_dir / name, text, tmp_prefix=tmp_prefix, mode=0o600)
    except Exception:
        pass


def record_ticker_heartbeat(success: bool = False) -> None:
    """Record ticker liveness (+ last-success marker when ``success``) so `cron status` can tell
    "alive but failing" from "firing"; scoped per profile store.

    The ticker calls this once per loop iteration. ``success=True`` additionally bumps the *last successful
    tick* marker. We track two distinct signals so `hermes cron status` can tell a thread that is merely
    *alive and looping* (heartbeat fresh, success stale) from one that is actually *firing jobs* (both
    fresh) — a ticker stuck failing every tick would otherwise keep the plain heartbeat fresh and falsely
    report healthy (#32612, #32895).
    Resolution uses ``_current_cron_store()`` so the heartbeat is correctly scoped to the active profile's
    store — critical under multiplex_profiles where each profile needs its own liveness signal (#69377).
    """
    # ``<epoch> <pid>``: a killed ticker's last stamp reads fresh for ~3 minutes, so a reader with no
    # other proof of the scheduler (the in-process serve/Desktop ticker) checks the writer is alive.
    _write_marker("ticker_heartbeat", f"{time.time()} {os.getpid()}", ".hb_")
    if success:
        _write_marker("ticker_last_success", str(time.time()), ".hb_")


def _read_marker_fields(name: str) -> list[str]:
    try:
        return (_current_cron_store().cron_dir / name).read_text(encoding="utf-8-sig").split()
    except Exception:
        return []


def _epoch_file_age(name: str) -> Optional[float]:
    """Seconds since the epoch stamp stored in ``<cron_dir>/<name>``; None = missing/unreadable."""
    try:
        return max(0.0, time.time() - float(_read_marker_fields(name)[0]))
    except Exception:
        return None


def ticker_heartbeat_writer_alive() -> bool:
    """True when the process that wrote this store's ticker heartbeat is still running. A legacy
    bare-epoch stamp names no writer and is NOT proof of a live scheduler by itself."""
    fields = _read_marker_fields("ticker_heartbeat")
    try:
        from hermes_cli._subprocess_compat import pid_exists_stdlib
        return len(fields) >= 2 and pid_exists_stdlib(int(fields[1]))
    except Exception:
        return False


def get_ticker_heartbeat_age() -> Optional[float]:
    """Seconds since the ticker loop last iterated; None = missing/unreadable ("cannot determine",
    not "dead").

    Resolution uses ``_current_cron_store()`` so the heartbeat is correctly scoped to the active profile —
    critical under multiplex_profiles where ``hermes cron status`` must report per-profile liveness
    (#69377).
    """
    return _epoch_file_age("ticker_heartbeat")


def get_ticker_success_age() -> Optional[float]:
    """Seconds since the ticker last completed a tick WITHOUT raising, or None.

    Resolution uses ``_current_cron_store()`` so the heartbeat is correctly scoped to the active profile —
    critical under multiplex_profiles where ``hermes cron status`` must report per-profile liveness
    (#69377).
    """
    return _epoch_file_age("ticker_last_success")


def record_ticker_error(message: str) -> None:
    """Persist the latest tick failure so `cron status` (another process) can show WHY, not just
    staleness."""
    _write_marker("ticker_last_error", f"{time.time()}\n{message.strip()}\n", ".terr_")


def clear_ticker_error() -> None:
    """Remove the last-tick-error marker after a successful tick. Best-effort."""
    with contextlib.suppress(OSError):
        (_current_cron_store().cron_dir / "ticker_last_error").unlink()


def get_ticker_last_error() -> Optional[str]:
    """Return the most recent recorded tick error message, or None."""
    try:
        raw = (_current_cron_store().cron_dir / "ticker_last_error").read_text(encoding="utf-8-sig")
    except Exception:
        return None
    lines = raw.splitlines()
    if len(lines) < 2:
        return None
    return "\n".join(lines[1:]).strip() or None


# --- Job CRUD Operations ---

def _parse_jobs_file(jobs_file: Path) -> tuple[Any, bool]:
    """Tolerant jobs.json parse -> ``(data, used_strict_fallback)``: utf-8-sig absorbs a BOM, strict
    failure retries with ``strict=False``. IO/fallback errors propagate (caller decides repair vs
    bail)."""
    with open(jobs_file, "r", encoding="utf-8-sig") as f:
        raw = f.read()
    try:
        return json.loads(raw), False
    except json.JSONDecodeError:
        return json.loads(raw, strict=False), True


def _warn_kill_switch_refused(exc: Exception) -> None:
    """Once per process and store: every load gets here while the refusal lasts."""
    if (said := (str(_runtime_db_path()), "kill switch refused")) not in _occ_said:
        _occ_said.add(said)
        logger.warning("cron runtime-state: staying on sqlite: %s", exc)


def _traceless() -> bool:
    """Records on: a load that refuses creates nothing."""
    return _rs.enabled() and _rs.overrides_mode() != "0"


def load_jobs(*, _reread: bool = False) -> list[dict[str, Any]]:
    """Load all jobs from storage. ``_reread``: this load already starts over on a replaced file."""
    jobs_file = _current_cron_store().jobs_file
    traceless = _traceless()
    if not traceless:
        ensure_dirs()
    # Stamp BEFORE reading (fail-safe, see _record_load_stamp): a racing write then forces the
    # merge.
    pre_read_stamp = _jobs_file_stamp(jobs_file)
    missing = not jobs_file.exists()
    if missing and not _effective_disk_jobs([]) and (_record_mode() == "0" or not (
            _retired_entries() or _hidden_jobs([], []) or _lost_job_ids({}, []))):  # else no new store
        ensure_dirs()
        _record_load_stamp(None)
        _record_load_baseline([])
        return []

    try:
        data, _strict_retry = (dict[str, Any](jobs=[]), False) if missing else _parse_jobs_file(jobs_file)
    except OSError as e:
        logger.error("IOError reading jobs.json: %s", e)
        raise RuntimeError(f"Failed to read cron database: {e}{_known_jobs_note()}") from e
    except Exception as e:
        logger.error("Failed to auto-repair jobs.json: %s", e)
        raise RuntimeError(f"Cron database corrupted and unrepairable: {e}{_known_jobs_note()}") from e

    # Accept the canonical dict, or a bare list (auto-repair); any other top-level shape is
    # corruption. Repair details are logged only by the locked pass (an unlocked pass re-runs
    # under the lock below), so each warning is emitted once per repair.
    repair = "had invalid control characters" if _strict_retry else None
    notes: list[str] = []
    unmergeable = False  # disk shape _peek_jobs_unlocked cannot read: only a replace save fixes it
    if isinstance(data, dict):
        jobs = data.get("jobs", [])
        if isinstance(jobs, dict):
            # ID-keyed map from external tools: flatten (inline "id" wins, else the key), skip junk.
            # _peek_jobs_unlocked deliberately does NOT flatten, so a merging save refuses this
            # shape; the repair below rewrites it with replace=True.
            skipped = [k for k, v in jobs.items() if not isinstance(v, dict)]
            if skipped:
                notes.append(f"Skipping {len(skipped):d} non-dict entr{('y' if len(skipped) == 1 else 'ies')} in id-keyed jobs map: {', '.join(map(repr, skipped))}")
            jobs = _jobs_from_id_map(jobs)
            repair = "id-keyed jobs map flattened to list"
            unmergeable = True
        elif not isinstance(jobs, list):
            notes.append(f"Replacing invalid jobs.json 'jobs' field ({type(jobs).__name__}) with an empty list")
            jobs = []
            repair = "invalid jobs field replaced with list"
            unmergeable = True
    elif isinstance(data, list):
        jobs = data
        repair = "bare list wrapped as dict"
    else:
        raise RuntimeError(
            f"Cron database corrupted: expected {{'jobs': [...]}}, got {type(data).__name__}{_known_jobs_note()}")
    junk = [j for j in jobs if not isinstance(j, dict)]
    if junk:
        # Every reader and the due scan index records as dicts: one junk entry would crash the
        # whole tick and freeze every healthy sibling job, so skip it like the id-keyed map does.
        # Types only: the raw values are arbitrary file content and must not reach the logs.
        notes.append(f"Skipping {len(junk)} non-object entr{'y' if len(junk) == 1 else 'ies'} in jobs.json (types: {', '.join(sorted({type(j).__name__ for j in junk}))})")
        jobs = [j for j in jobs if isinstance(j, dict)]
        repair = repair or "non-object entries dropped"
    for job in jobs:
        # A hand-edited "completed" that is not a non-negative int (null, "2", 1.0, -5, Infinity)
        # would crash every counter reader (None += 1, "2" + 1), render as "None/3" / "2.0/3", or
        # grant extra runs; normalize it once here so readers can trust a non-negative int.
        # OverflowError: json.loads turns Infinity / 1e999 into float inf, and int(inf) raises.
        rep = job.get("repeat")
        if isinstance(rep, dict) and "completed" in rep and (
                type(rep["completed"]) is not int or rep["completed"] < 0):
            try:
                rep["completed"] = max(int(rep["completed"]), 0)
            except (TypeError, ValueError, OverflowError):
                rep["completed"] = 0
            repair = repair or "invalid repeat.completed normalized"
    locked = bool(getattr(_jobs_lock_state, "depth", 0))
    split = _rs.enabled()
    if not split and _runtime_db_path().exists() and not _kill_switch_orphans_only():
        # Kill switch: fold the rows back BEFORE any repair save, and from the RAW file: the
        # export validates the payload itself and refuses (raises) on a missing or jobless store,
        # which must never be "repaired" to [] first and then exported over the only runtime copy.
        if not locked:
            with _jobs_lock():
                return load_jobs()
        if not _destructive_ok():
            _warn_degraded_fold_once()
        elif not missing:  # else only the records define a job here: shown below first, as in sqlite mode
            try:
                export_runtime_to_json(keep_orphans=True)
            except OpenOccurrencesRefused as exc:
                _warn_kill_switch_refused(exc)
            except RuntimeRecordsUnshown:
                pass  # show records below before folding
            else:
                # A database still there has only rows with no definition and retirements left (never
                # dropped silently): remember its identity so later loads do not re-fold it, say so once.
                _note_kill_switch_orphans_only()
                _warn_json_mode_with_runtime_db()
                return load_jobs()  # re-read the folded file
        # R1: the fold retires rows, which a degraded lock forbids, so the database stays. R3:
        # json mode is in effect only once the fold has happened; until then this store is read
        # (and written, see _split_store) exactly as in sqlite mode.
        split = True
    file_jobs, read_stamp = jobs, pre_read_stamp
    if split:
        # jobs.json is a read-only MIRROR of the merged view (see cron/runtime_state.py): a job
        # with a row takes its runtime ONLY from the row (file runtime keys dropped first). A job
        # with no row but runtime in the file (first load after upgrade, or after the json kill
        # switch) has that runtime ADOPTED into a row under the lock; the file is not rewritten.
        file_gen = data.get("runtime_gen") if isinstance(data, dict) else None
        _refuse_before_first_lock(data, jobs)
        if (repair or _runtime_pending()) and not locked:
            with _jobs_lock():
                return load_jobs()
        jobs, pre_read_stamp, repair, unshown = _effective_view(jobs, pre_read_stamp, repair, data)
        relock = unshown is not None and not locked
        if traceless and not relock:
            ensure_dirs()
        rows = {} if relock else _read_runtime_rows(file_gen)  # that creates the database; the locked load may refuse
        # Records on, a job hidden by an unreadable override too: a repair strips the file and a flush
        # rewrites the mirror, and without a row either one drops the last copy of its runtime.
        known = [*jobs, *_hidden_jobs(jobs, file_jobs)]
        adopt = [j for j in known if str(j.get("id") or "") and str(j.get("id")) not in rows
                 and _rs.has_runtime(j)]
        # t_3c8fa4d6: a definitions-only jobs.json carries no runtime, so the untracked merged
        # mirror is the only runtime copy outside the database. Recovery is per job id (Prism
        # 1885b4c72bf2): every job with NO row adopts its mirror runtime, so a lost database
        # that already holds one fresh row (single-job fast path) still recovers the rest. Not
        # gated on the switch (t_64841549): with HERMES_CRON_DEFINITIONS_ONLY=0 the persisted
        # files can still be definitions-only, and the merged flush that follows removes the
        # mirror, so it must be adopted here first. A merged jobs.json leaves no candidates
        # (runtime-carrying jobs adopt from the file above), and a missing mirror adopts nothing.
        adopt += _runtime_from_mirror(known, rows)
        if relock or (adopt and not locked):
            with _jobs_lock():
                return load_jobs()
        if adopt and not _write_refused_by_r4():
            rows = _adopt_file_runtime(adopt, rows)
        # else (Prism 3aeaad041925, R4): a contended section reads; the file's runtime for these
        # jobs is returned unchanged (no row to overlay) and a later locked load adopts it.
        # Overlay rows BEFORE any repair save below: that save must see the stored runtime, or it
        # would read every row's absence as "cleared" and overwrite the rows with {}.
        jobs = [_rs.overlay_row(job, rows[str(job.get("id"))])
                if str(job.get("id")) in rows else job for job in jobs]
        # The row is the authority for repeat.completed now: apply the same normalization the
        # file value got above, to the merged value (Prism a73bd19ead9a). In memory only: the
        # next runtime save of that job persists the normalized value through the row.
        for job in jobs:
            _normalize_repeat_completed(job)
        if not locked and _jobs_file_stamp(jobs_file) != pre_read_stamp:
            # Unlocked read raced a writer (e.g. a runtime-export that replaced the definitions and
            # dropped the database between our two reads): retry consistently under the lock.
            with _jobs_lock():
                return load_jobs()
        jobs, pre_read_stamp, replaced = _show_records(jobs, file_jobs, unshown, pre_read_stamp, read_stamp)
        if replaced and not _reread:  # a caller that saves what it loaded must not bring the old file back
            return load_jobs(_reread=True)
    # Persist even an empty result, or an all-junk store repeats the repair on every tick.
    if repair:
        if not locked:
            # An unlocked snapshot may predate a locked writer's update to a job it already holds
            # (the shrink-merge only restores missing ids), so re-read and repair under the lock.
            with _jobs_lock():
                return load_jobs()
        for note in notes:
            logger.warning("%s", note)
        # Keep the shrink-merge (a degraded-lock sibling's create may have landed since the read)
        # unless disk is STILL a shape the merge would refuse: a sibling may have rewritten it.
        try:
            replaced = _persist_repair(jobs, file_jobs, read_stamp, repair,
                                       replace=unmergeable and _peek_jobs_unlocked() is None)
            pre_read_stamp = None
        except OSError as exc:  # repaired in memory; the next load retries the persist
            store_health.note_unwritable(exc, f"jobs.json repair ({repair}) not persisted", "load")
        else:
            if replaced and not _reread:  # as above
                return load_jobs(_reread=True)
    _record_load_stamp(pre_read_stamp)
    _record_load_baseline(jobs)
    return jobs


# --- Runtime-state split (t_94e91559): hot runtime fields live in cron/runtime_state.db ---

# json kill switch: (db identity, jobs.json identity) after a fold that kept only orphan rows, so
# load_jobs does not re-fold an unchanged pair on every read. jobs.json is part of the key (Prism
# 6391b0c09102): a definition re-added for an orphan id changes the file, not the db, and must
# trigger a re-fold that carries the row's runtime onto it.
_KILL_SWITCH_ORPHANS_ONLY: dict[str, tuple[Optional[tuple[int, int, int]], ...]] = {}


def _db_identity(path: Path) -> Optional[tuple[int, int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _kill_switch_pair_identity(path: Path) -> tuple[Optional[tuple[int, int, int]], ...]:
    # Prism ec644af502fe: a WAL commit changes the -wal file, not the main db's inode/size/mtime,
    # so the WAL identity is part of the key or a sibling's adopted rows would stay invisible.
    # retired.json too: only a load that does not trust the remembered fold records a new entry.
    return (_db_identity(path), _db_identity(Path(str(path) + "-wal")),
            _db_identity(_current_cron_store().jobs_file), _db_identity(path.with_name(_rs.RETIRED_NAME)))


def _kill_switch_orphans_only() -> bool:
    path = _runtime_db_path()
    known = _KILL_SWITCH_ORPHANS_ONLY.get(str(path))
    return known is not None and known == _kill_switch_pair_identity(path)


def _note_kill_switch_orphans_only() -> None:
    """Cache the db as 'orphans only' ONLY after verifying it: every remaining row must lack a
    definition in jobs.json (Prism 647d59796c3e: the fold also returns successfully when a row
    was kept because it changed mid-export; caching that would hide live runtime behind the
    file). A db with a defined job's row stays a split store until the next locked fold."""
    path = _runtime_db_path()
    ident = _kill_switch_pair_identity(path)
    if ident[0] is None:
        return
    try:
        rows = _rs.read_all(_current_cron_store().cron_dir)
        data, _ = _parse_jobs_file(_current_cron_store().jobs_file)
        file_jobs = data.get("jobs") if isinstance(data, dict) else data
        defined = {str(j.get("id")) for j in (file_jobs or []) if isinstance(j, dict)}
    except Exception:
        return  # unreadable: never cache a state we could not verify
    if any(jid in defined for jid in rows):
        logger.warning("cron runtime-state: %d row(s) for defined job(s) remain in %s after the "
                       "fold; keeping the split store (not cached as orphans-only)",
                       sum(1 for jid in rows if jid in defined), _rs.DB_NAME)
        return
    _KILL_SWITCH_ORPHANS_ONLY[str(path)] = ident


def _runtime_from_mirror(jobs: list[dict[str, Any]],
                         rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Definitions-only mode (t_3c8fa4d6): every row-less, runtime-free job of *jobs* for which the
    untracked mirror holds runtime, as the record to adopt (its definition + that runtime). A
    missing or unreadable mirror adopts nothing, as a fresh store would."""
    candidates = [j for j in jobs if str(j.get("id") or "") and str(j.get("id")) not in rows
                  and not _rs.has_runtime(j)]
    if not candidates:
        return []
    mirror = _mirror_runtime_by_id()
    out = []
    for job in candidates:
        runtime = mirror.get(str(job.get("id")))
        if runtime:
            record = copy.deepcopy(job)
            _rs.apply_runtime(record, copy.deepcopy(runtime))
            out.append(record)
    return out


# ``(path, stamp) -> {job_id: runtime}`` of the last parsed jobs.runtime.json: a job that never
# gets a row (no runtime at all) makes every load consult the mirror; parse it once per version.
_MIRROR_RUNTIME_CACHE: dict[str, Any] = {}


def _mirror_runtime_by_id() -> dict[str, dict[str, Any]]:
    path = _runtime_mirror_file()
    stamp = _mirror_stamp(path)
    if stamp is None:
        return {}
    key = (str(path), stamp)
    if _MIRROR_RUNTIME_CACHE.get("key") == key:
        return _MIRROR_RUNTIME_CACHE["value"]
    value: dict[str, dict[str, Any]] = {}
    try:
        data, _ = _parse_jobs_file(path)
        listed = data.get("jobs") if isinstance(data, dict) else None
        if isinstance(listed, list):
            for m in listed:
                if isinstance(m, dict) and m.get("id"):
                    runtime = _rs.split_job(m)[1]
                    if runtime:
                        value[str(m["id"])] = runtime
    except (OSError, ValueError):
        return {}
    _MIRROR_RUNTIME_CACHE.update(key=key, value=value)
    return value


def _runtime_db_path() -> Path:
    return _rs.db_path(_current_cron_store().cron_dir)


def _record_mode() -> str:
    mode = _rs.overrides_mode()
    if mode == "0" or not _split_store():
        return "0"
    if mode == "only" and not _rs.enabled():
        return "both"  # the kill switch folds only what jobs.json shows, and ``only`` never writes it there
    if mode == "only" and not _rs.definitions_only():
        raise RuntimeError("only mode requires HERMES_CRON_DEFINITIONS_ONLY=1")
    return mode


@contextlib.contextmanager
def _look(*, settle: bool = False, file_gen: Optional[str] = None):
    """The database (None: there is none) for a read. With records on it changes no store file, so whatever is
    decided from it can still refuse (``_rs.reading``), and a database that cannot be read names the known jobs."""
    cron_dir = _current_cron_store().cron_dir
    if _rs.overrides_mode() == "0":
        with _rs.connect(cron_dir, create=False) as conn:
            yield conn
        return
    try:
        with _rs.reading(cron_dir, settle=settle, file_gen=file_gen) as conn:
            yield conn
    except _rs.UNREADABLE as exc:
        if isinstance(exc, sqlite3.Error) and type(exc) is not sqlite3.DatabaseError and getattr(
                exc, "sqlite_errorcode", sqlite3.SQLITE_ERROR) != sqlite3.SQLITE_ERROR:
            raise  # busy, no space: not a property of the file
        raise RuntimeError(f"Cron database corrupted: {_rs.DB_NAME} cannot be read ({exc}){_known_jobs_note()}") from exc


def _stored_records(mode: str) -> Optional[_rs.Records]:
    """The records to apply. None: no database, or mode ``0`` with nothing left over from another mode."""
    with _look() as conn:
        if conn is None or (mode == "0" and not _rs.unsettled(conn)):
            return None
        conn.execute("BEGIN")
        return _rs.read_records(conn, isolate=True)


def _effective_disk_jobs(disk):
    records = None if disk is None else _stored_records(_record_mode())
    return disk if records is None else _rs.effective_jobs(disk, records)[0]


def _effective_view(jobs, stamp, repair, data):
    """load_jobs' *jobs*, stamp and repair with the records applied, then the records ``_show_records`` must write
    (unlocked: the reason to take the lock, also to record a new retirement or to judge a damaged file), else None.
    A locked load that hides a file job gets no stamp: a save then merges its definition back from disk. *repair*
    comes back None when it must stay in memory; one that would lose a job raises (*data*: the parsed file)."""
    mode, locked = _record_mode(), bool(getattr(_jobs_lock_state, "depth", 0))
    if mode == "0":
        return _leftover_view(jobs, stamp, repair, locked)
    listed = data.get("jobs", []) if isinstance(data, dict) else data
    jobs = [j for j in jobs if j]  # a blank entry names no job and must never run as one
    nameless = isinstance(listed, list) and len(listed) != len(jobs)
    jobs, copies = _one_per_id(jobs)
    if nameless or copies:
        repair = repair or "blank or duplicate entries dropped"
    if not locked and (repair or _lost_job_ids(data, jobs)):
        return jobs, stamp, repair, _rs.Records()
    _refuse_lossy_repair(data, jobs)
    if locked:
        _recover_pending_now()  # a replacement jobs.json already names finishes its records first
    if copies:
        logger.warning("jobs.json lists job(s) %s more than once; kept the first entry of each, the one a lookup by "
                       "id finds", copies)
    damaged = bool(repair)  # the records wait for a load of the repaired file
    if repair and (nameless or not _destructive_ok()):
        # An entry that names no job may be a damaged one: the file, which still holds it, is left alone.
        logger.warning("jobs.json %s; repaired in memory only", repair)
        repair = None
    records = _stored_records(mode)
    new = _new_retirements(records)
    if new and not locked:
        return jobs, stamp, repair, records or _rs.Records()
    if new:
        records = _import_retirements(new, jobs, records or _rs.Records())
    if records is None:
        return jobs, stamp, repair, None
    shown, unshown = _rs.effective_jobs(jobs, records)
    due = records if unshown and mode == "both" and not damaged else None
    return shown, _view_stamp(jobs, shown, stamp, locked), repair, due


def _leftover_view(jobs, stamp, repair, locked: bool):
    """``_effective_view`` in mode ``0``: what another mode left behind still counts until jobs.json shows it. The
    file is judged as it always was in this mode; a damaged one is repaired first and shows the records after that."""
    if locked:
        _recover_pending_now()  # a replacement or restore jobs.json already names brings its records first
    records = _stored_records("0")
    if records is None:
        return jobs, stamp, repair, None
    damaged = bool(repair)
    if repair and not _destructive_ok():
        logger.warning("jobs.json %s; repaired in memory only", repair)
        repair = None
    shown, unshown = _rs.effective_jobs(jobs, records)
    # The mark is for the record modes; the mirror flush of this one would write it to the file.
    shown = [{k: v for k, v in job.items() if k != _rs.STALE_KEY} for job in shown]
    due = records if not damaged and (unshown or _rs.foldable(records, shown)) else None
    return shown, _view_stamp(jobs, shown, stamp, locked), repair, due


def _view_stamp(jobs, shown, stamp, locked: bool):
    hides = not {str(j.get("id")) for j in jobs} <= {str(j.get("id")) for j in shown}
    return None if hides and locked else stamp


def _hidden_jobs(jobs: list[dict[str, Any]], file_jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The jobs of jobs.json and ``job_local`` that *jobs*, the effective ones, lack because a record of theirs is
    unreadable."""
    records = _stored_records(_record_mode()) if _traceless() else None
    if records is None or not records.unreadable:
        return []
    ids = records.unreadable - {str(j.get("id")) for j in jobs}
    return [j for j in _one_per_id([*file_jobs, *records.local.values()])[0] if str(j.get("id")) in ids]


def _new_retirements(records: Optional[_rs.Records]) -> list[dict[str, Any]]:
    """The ``retired.json`` entries with no record yet. One dated before the job's last clear is none: whoever
    cleared the job decided after it."""
    return [e for e in _retired_entries()
            if records is None or ((e["id"], e["retired_at"]) not in records.retirements
                                   and e["retired_at"] > records.cleared.get(e["id"], ""))]


def _held_back(records: _rs.Records) -> set[str]:
    """The jobs only a clear keeps running: without its record their ``retired.json`` entry retires them again."""
    listed = {e["id"] for e in _retired_entries()} & records.cleared.keys()
    return listed - records.standing - {e["id"] for e in _new_retirements(records)}


def _lost_job_ids(data, jobs: list[dict[str, Any]]) -> set[str]:
    """The jobs the database or jobs.runtime.json knows, only the file can define, and *jobs* (what is usable of
    *data*, the parsed file) lacks. A new store has none; a removal is recorded or listed in ``retired.json``, so
    a whole file that merely lists fewer jobs has lost them too.
    When *data* is damaged (not ``{"jobs": [...]}``, empty, or with an entry that is not one more job) a record or
    mirror that cannot be read may be about the missing job: such an id counts, and such a mirror raises. Beside a
    whole file they hide nothing it should list: the id is logged (``_rs.read_records``), the mirror rewritten."""
    ids = {str(j["id"]) for j in jobs if j.get("id")}
    listed = data.get("jobs") if isinstance(data, dict) else None
    whole = bool(ids) and isinstance(listed, list) and len(ids) == len(listed)
    if not whole and not _mirror_job_ids()[1] and _runtime_mirror_file().exists():
        raise RuntimeError(f"Cron database corrupted: neither {_current_cron_store().jobs_file} nor "
                           f"{_rs.RUNTIME_MIRROR_NAME} says which jobs there are. "
                           f"Repair one of them first{_known_jobs_note()}")
    file_gen = data.get("runtime_gen") if isinstance(data, dict) else None
    with _look(settle=True, file_gen=file_gen if isinstance(file_gen, str) else None) as conn:
        known, records = _known_jobs(conn, ids)
    if not whole:
        known |= records.unreadable - ids
    return known - set(records.local)


def _known_jobs(conn, present: Collection[str] = ()) -> tuple[set[str], _rs.Records]:
    """The jobs the database (*conn*, None: none) and jobs.runtime.json know beyond *present*, less the removed
    ones, and the records. The mirror trails the store: a job only it knows does not count once its removal is
    journaled."""
    from cron.lifecycle_journal import last_removed
    stored, records = (set(), _rs.Records()) if conn is None else _rs.known_job_ids(conn)
    trailing = _mirror_job_ids()[0] - stored - records.standing - set(present)
    known = (stored - set(present)) | (trailing - last_removed(trailing))
    return known - {e["id"] for e in _new_retirements(records)}, records


def _known_jobs_note() -> str:
    """The end of an error that keeps every job from loading: which jobs those are. Empty with records off."""
    if _rs.overrides_mode() == "0" or not _split_store():
        return ""
    return f"; nothing was written. {_known_jobs_list()}"


def _known_jobs_list() -> str:
    """Every job id that jobs.json, the database, jobs.runtime.json or ``retired.json`` still gives, each store read
    on its own so that a damaged one hides nothing of the others. Ids of no current job are listed apart."""
    cron_dir = _current_cron_store().cron_dir
    in_file, retired = _job_ids_in(_current_cron_store().jobs_file)[0], {e["id"] for e in _retired_entries()}
    found = in_file | _mirror_job_ids()[0] | _rs.every_job_id(cron_dir) | retired
    with contextlib.suppress(OSError, ValueError):
        data = _parse_jobs_file(_current_cron_store().jobs_file)[0]
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            in_file = in_file | _blank_entries(data["jobs"])  # the key of a damaged entry still names its job
            found |= in_file
    try:
        with _rs.reading(cron_dir, settle=True, file_gen=_file_runtime_gen(), drop_unreadable=True) as conn:
            known, records = _known_jobs(conn)
            gone = records.standing | {e["id"] for e in _new_retirements(records)}
            known |= records.unreadable | (in_file - gone)
    except _rs.UNREADABLE:
        known = found - retired
    others = found - known
    return (f"Known job(s): {', '.join(sorted(known)) or '(none by id)'}"
            + (f". Removed, or only in a save that did not finish: {', '.join(sorted(others))}" if others else ""))


def _refuse_before_first_lock(data, jobs: list[dict[str, Any]]) -> None:
    """``_refuse_lossy_repair`` ahead of the lock while the store has no lock file, so that a refusal creates none.
    Whoever writes the store creates that file first and nobody removes it: still absent afterwards, nothing
    changed while this looked. Else the locked load decides."""
    if not _traceless() or getattr(_jobs_lock_state, "depth", 0) or _jobs_lock_file().exists():
        return
    try:
        _refuse_lossy_repair(data, _one_per_id([j for j in jobs if j])[0])
    except (RuntimeError, sqlite3.Error):
        if not _jobs_lock_file().exists():
            raise


def _refuse_lossy_repair(data, jobs: list[dict[str, Any]]) -> None:
    """Raise, naming the jobs, when jobs.json has lost some: ``_lost_job_ids``, or an id-keyed entry that is
    blank or not an object. A ``jobs`` field that is neither list nor map is never a new store."""
    listed = data.get("jobs", []) if isinstance(data, dict) else data
    lost = _lost_job_ids(data, jobs) | (_blank_entries(listed) if isinstance(listed, dict) else set())
    if lost or not isinstance(listed, (dict, list)):
        raise RuntimeError(
            f"Cron database corrupted: {_current_cron_store().jobs_file} no longer defines job(s) "
            f"{', '.join(sorted(lost)) or '(none known by id)'}; nothing was written. Restore the file's job list "
            f"({_rs.RUNTIME_MIRROR_NAME} may still have it), or list jobs that are gone on purpose in {_rs.RETIRED_NAME}. "
            f"{_known_jobs_list()}")


def _refuse_lossy_save() -> None:
    """Raise, before a save spends or writes anything, over a jobs.json a load would refuse: the save would
    write the file without the lost jobs."""
    disk = _peek_jobs_unlocked()
    if disk is None:
        raise RuntimeError(f"Cron database corrupted; refusing to overwrite {_current_cron_store().jobs_file}"
                           f"{_known_jobs_note()}")
    _refuse_lossy_repair({"jobs": disk, "runtime_gen": _file_runtime_gen()}, [j for j in disk if isinstance(j, dict)])


def _blank_entries(listed: dict[str, Any]) -> set[str]:
    """The keys of an id-keyed jobs map whose entry defines nothing."""
    return {str(k) for k, v in listed.items() if not isinstance(v, dict) or not set(v) - {"id"}}


def _one_per_id(jobs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """*jobs* with the first entry of every id, and the ids that had more. Entries without an id stay."""
    kept, copies, seen = [], [], set()
    for job in jobs:
        jid = str(job.get("id") or "")
        if jid and jid in seen:
            copies.append(jid)
        else:
            seen.add(jid)
            kept.append(job)
    return kept, sorted(set(copies))


def _mirror_job_ids() -> tuple[set[str], bool]:
    """The jobs jobs.runtime.json names, and whether it is a job list (False too when it is missing)."""
    return _job_ids_in(_runtime_mirror_file())


def _job_ids_in(path: Path) -> tuple[set[str], bool]:
    stamp = _jobs_file_stamp(path)
    if stamp is None:
        return set(), False
    try:
        return _parsed_job_ids(path, stamp)
    except (OSError, ValueError):
        return set(), False


@lru_cache(maxsize=8)
def _parsed_job_ids(path: Path, stamp) -> tuple[set[str], bool]:
    data = _parse_jobs_file(path)[0]
    listed = data.get("jobs") if isinstance(data, dict) else data
    entries = listed.items() if isinstance(listed, dict) else (
        (None, j) for j in (listed if isinstance(listed, list) else ()))
    ids = {str(j.get("id") or key) for key, j in entries if isinstance(j, dict) and (j.get("id") or key)}
    return ids, isinstance(data, dict) and isinstance(listed, list)


def _persist_repair(jobs, file_jobs, read_stamp, repair: str, *, replace: bool) -> bool:
    """Write load_jobs' repair (caller holds ``_jobs_lock``). With records on, jobs.json gets its OWN
    readable jobs back (*file_jobs*, those a record hides included); no record changes. True, nothing
    written: another file took the place of the one read, and the next load judges it."""
    if _record_mode() == "0" and _stored_records("0") is None:
        save_jobs(jobs, replace=replace, prune_runtime=False)  # a repair never deletes rows (see save_jobs)
    elif _jobs_file_stamp(_current_cron_store().jobs_file) != read_stamp:
        return True
    else:
        rows = _rs.read_all(_current_cron_store().cron_dir)
        # A removed job's runtime went with it: neither its file entry nor the mirror may bring the row back.
        standing = getattr(_stored_records(_record_mode()), "standing", ())
        file_jobs = [_rs.strip_runtime(j) if str(j.get("id")) in standing else j for j in _one_per_id(file_jobs)[0]]
        # Hidden jobs too: load_jobs adopted for the visible ones, and the mirror goes with this write.
        if adopt := _runtime_from_mirror([j for j in file_jobs if str(j.get("id")) not in standing], rows):
            rows = _adopt_file_runtime(adopt, rows)
        wrote = _save_jobs_unlocked(
            file_jobs, replace=True, over=(read_stamp,), definitions_only=_rs.definitions_only(),
            overlay=_strip_runtime_list if _rs.definitions_only() else lambda payload: [
                _rs.overlay_row(j, rows[str(j.get("id"))]) if str(j.get("id")) in rows else j for j in payload])
        if not wrote:
            return True
    logger.warning("Auto-repaired jobs.json (%s)", repair)
    return False


def _replace_with_records(jobs: list[dict[str, Any]], *, removed_ids: Optional[Collection[str]],
                          prune_runtime: bool) -> None:
    """``save_jobs(replace=True)`` with records on (caller holds ``_jobs_lock``): jobs.json becomes *jobs*, and
    the records change with it as one generation the rename commits (``_rs.published_gens``), so an
    interruption leaves the old store or the new one. A supplied job always shows as supplied; one in
    *removed_ids* is retired with its last definition. A job that is neither makes the call refuse, by name,
    before anything is written."""
    from cron.job_definition import retire_paused_drafts
    from cron.lifecycle_journal import _default_actor
    _refuse_write_if_degraded(_rs.DB_NAME)
    if not _destructive_ok():
        raise RuntimeError("cron records require the jobs lock")
    jobs = [{k: v for k, v in j.items() if k != _rs.STALE_KEY} if isinstance(j, dict) else j for j in jobs]
    if copies := _one_per_id([j for j in jobs if isinstance(j, dict)])[1]:
        raise RuntimeError(f"cannot replace the cron store: job(s) {', '.join(copies)} are supplied more than once; "
                           "nothing was written")
    defs = {str(j["id"]): _rs.strip_runtime(j) for j in jobs if isinstance(j, dict) and j.get("id")}
    removed = {str(i) for i in removed_ids or () if i}
    known_records, in_file, existing = _existing_jobs()
    if both := removed & set(defs):
        raise RuntimeError(f"cannot replace the cron store: job(s) {', '.join(sorted(both))} are both supplied and "
                           "in removed_ids; nothing was written")
    if lost := existing - set(defs) - removed:
        raise RuntimeError(f"cannot replace the cron store: job(s) {', '.join(sorted(lost))} exist and are neither "
                           "supplied nor in removed_ids; nothing was written")
    _recover_pending_now()
    last = {**_last_definitions(removed, known_records), **in_file}
    gone = {jid: last.get(jid) for jid in sorted(removed & existing)}
    if unreadable := [jid for jid, definition in gone.items() if definition is None]:
        logger.warning("cron store replaced: no readable definition of removed job(s) %s is left to keep", unreadable)
    retire_paused_drafts([d for d in gone.values() if d], removed)
    if new := _new_retirements(known_records):  # as a load would: *jobs* clears them, omitted ones keep a definition
        _import_retirements(new, list(in_file.values()), known_records)
    with _rs.connect(_current_cron_store().cron_dir) as conn:
        records = _rs.read_records(conn, isolate=True)  # ty: ignore[invalid-argument-type]
        plan = _rs.plan_replacement(conn, records, defs, gone, _default_actor())  # ty: ignore[invalid-argument-type]
    if ignored := (records.unreadable | {jid for jid, _ in records.torn}) & set(defs):
        logger.warning("cron store replaced: unreadable records ignored for supplied job(s) %s", sorted(ignored))
    _save_split_unlocked(jobs, removed_ids=removed, replace=True, prune_runtime=prune_runtime, records=plan)


def _existing_jobs() -> tuple[_rs.Records, dict[str, dict[str, Any]], set[str]]:
    """``(records, definitions jobs.json still holds, ids of every job that is not retired)``: those the file, the
    database or the runtime mirror knows. Raises when the file cannot be read and there is no readable mirror: the
    database alone does not know a job that never ran."""
    try:
        data = _parse_jobs_file(_current_cron_store().jobs_file)[0]
    except FileNotFoundError:
        data = []
    except ValueError:
        data = None
    listed = data.get("jobs", []) if isinstance(data, dict) else data
    if not isinstance(listed, (dict, list)) and not _mirror_job_ids()[1]:
        raise RuntimeError(
            f"cannot replace the cron store: {_current_cron_store().jobs_file} cannot be read and there is no readable "
            f"{_rs.RUNTIME_MIRROR_NAME} to say which jobs it defined. Repair it first, or move it away: then only the "
            f"jobs the database knows have to be supplied or removed{_known_jobs_note()}")
    ids: set[str] = set()
    if isinstance(listed, dict):
        ids = _blank_entries(listed)
        listed = [{**v, "id": v.get("id") or k} for k, v in listed.items() if str(k) not in ids]
    usable = [j for j in listed if isinstance(j, dict) and j] if isinstance(listed, list) else []
    in_file = {str(j["id"]): _rs.strip_runtime(j) for j in _one_per_id(usable)[0] if j.get("id")}
    file_gen = data.get("runtime_gen") if isinstance(data, dict) else None
    records = _rs.Records()
    with _look(settle=True, file_gen=file_gen if isinstance(file_gen, str) else None) as conn:
        if conn is not None:
            records = _rs.read_records(conn, isolate=True)
            ids |= {r[0] for r in conn.execute("SELECT job_id FROM job_local")}
    ids |= set(in_file) | _lost_job_ids(data, list(in_file.values()))
    return records, in_file, ids - records.standing - {e["id"] for e in _new_retirements(records)}


_RETIRED_FILE_CACHE: dict[str, tuple[Any, list[dict[str, Any]]]] = {}


def _retired_entries() -> list[dict[str, Any]]:
    """The removals by PR: ``retired.json``, a list of ``{id, name, retired_at, by, reason, card}``. No file =
    none. A file or an entry that cannot be used is logged once per version and changes nothing."""
    path = _current_cron_store().cron_dir / _rs.RETIRED_NAME
    stamp = _jobs_file_stamp(path)
    if stamp is None:
        return []
    cached = _RETIRED_FILE_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    entries: list[dict[str, Any]] = []
    try:
        data, _ = _parse_jobs_file(path)
        if not isinstance(data, list):
            raise ValueError(f"expected a list, got {type(data).__name__}")
    except (OSError, ValueError) as exc:
        logger.error("cron: %s cannot be read (%s); no retirement taken from it", path, exc)
        if isinstance(exc, OSError):
            return []  # not a property of this version of the file: read it again next time
        data = []
    for i, entry in enumerate(data):
        try:
            entries.append(_rs.retired_entry(entry))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            logger.error("cron: skipped entry %d of %s: %r", i, path, exc)
    _RETIRED_FILE_CACHE[str(path)] = (stamp, entries)
    return entries


def _import_retirements(entries: list[dict[str, Any]], file_jobs: list[dict[str, Any]],
                        records: _rs.Records) -> _rs.Records:
    """Record new ``retired.json`` *entries* (caller holds ``_jobs_lock``); the records after that. A section
    that may not write records nothing, but the jobs do not run in it either."""
    # The PR that retires a job also takes it out of jobs.json.
    present = {**_last_definitions({e["id"] for e in entries}, records),
               **{str(j["id"]): _rs.strip_runtime(j) for j in file_jobs if j.get("id")}}
    if _destructive_ok() and _runtime_write_allowed():
        try:
            _recover_pending_now()  # or a later roll-forward writes a retired job's row back
            with _runtime_txn() as conn:
                _rs.import_retirements(conn, entries, present)
                after = _rs.read_records(conn, isolate=True)
                # Before the commit: a kill in between repeats this line on the next load, the other way loses it.
                for e in {e["id"]: e for e in entries}.values():
                    if e["id"] in present and e["id"] not in records.standing:
                        _journal_removed({e["id"]}, reason=e["reason"], actor=e["by"])
        except OSError as exc:
            store_health.note_unwritable(exc, f"{_rs.RETIRED_NAME} applied but not recorded", "load")
        else:
            return after
    records.retired |= {e["id"] for e in entries}
    return records


def _last_definitions(ids: Collection[str], records: _rs.Records) -> dict[str, dict[str, Any]]:
    """The newest definition of each job of *ids* outside jobs.json. The mirror also has what a PR changed in
    jobs.json, which never reaches job_local; job_local wins once it was written after the last mirror flush."""
    with _look() as conn:
        due = conn is not None and _rs.dirty_since(conn) is not None
    unflushed = {}
    with contextlib.suppress(OSError):  # no mirror: nothing to compare with
        flushed = datetime.fromtimestamp(_runtime_mirror_file().stat().st_mtime, UTC).isoformat()
        unflushed = {jid: job for jid, job in records.local.items() if due and records.local_at[jid] > flushed}
    return {**records.local, **_mirror_definitions(ids), **unflushed}


def _mirror_definitions(ids: Collection[str]) -> dict[str, dict[str, Any]]:
    try:
        data, _ = _parse_jobs_file(_runtime_mirror_file())
    except (OSError, ValueError):
        return {}
    listed = data.get("jobs") if isinstance(data, dict) else None
    return {str(j["id"]): {k: v for k, v in _rs.strip_runtime(j).items() if k != _rs.STALE_KEY}
            for j in (listed if isinstance(listed, list) else ()) if isinstance(j, dict) and str(j.get("id")) in ids}


def _show_records(jobs: list[dict[str, Any]], file_jobs: list[dict[str, Any]], records: Optional[_rs.Records],
                  stamp: Any, read_stamp: Any) -> tuple[list[dict[str, Any]], Any, bool]:
    """Write the effective *jobs* to jobs.json when *records* are due (caller holds ``_jobs_lock``); mode ``0``
    then drops the records the file shows. A retired job leaves *file_jobs* here, so its definition is kept first,
    also a finished one-shot's: whoever put it back in the file may want to clear it. Returns load_jobs' jobs and
    stamp, and whether another file took the place of the one read or written here: that file is left alone, no
    record is dropped, and the next load judges it. A section that may not write leaves this to the next locked load."""
    if records is None or not _runtime_write_allowed() or not _destructive_ok():
        return jobs, stamp, False
    if _jobs_file_stamp(_current_cron_store().jobs_file) != read_stamp:
        return jobs, stamp, True
    dropped = {str(j["id"]): _rs.strip_runtime(j) for j in file_jobs if str(j.get("id")) in records.standing}
    payload = [{k: v for k, v in job.items() if k != _rs.STALE_KEY} for job in jobs]
    try:
        if dropped:
            with _runtime_txn(lands=False) as conn:
                _rs.keep_definitions(conn, dropped, _current_cron_store().jobs_file.name, finished=True)
        if not _write_shown_file(payload, read_stamp, removed_ids=records.standing):
            return jobs, stamp, True
        published = _jobs_lock_state.published_stamp
        with override_scope_read(fresh=True):  # not the section's memo: folding deletes the records
            folds = _record_mode() == "0"
        ids = _rs.foldable(records, payload) if folds else set()
        for job in payload:  # the file's definition wins over a local one: journal what the fold then drops
            if (jid := str(job.get("id"))) in ids and jid in records.local:
                local = _rs._apply_overrides(records.local[jid], records.overrides.get(jid, {}))[0]
                _journal_updated({k: v for k, v in local.items() if k != _rs.STALE_KEY}, _rs.strip_runtime(job))
        with _runtime_txn() as conn:
            replaced = _mirror_stamp(_current_cron_store().jobs_file) != published
            if _destructive_ok() and not replaced:
                _rs.fold_records(conn, ids, records)
            _rs.mark_due(conn)
    except OSError as exc:
        store_health.note_unwritable(exc, "cron records not written to jobs.json", "load")
        return jobs, None, False
    return payload, None, replaced


def _write_shown_file(payload: list[dict[str, Any]], read_stamp: Any, *, removed_ids: Collection[str] = ()) -> bool:
    """*payload* as jobs.json; a job only the file has is merged back, except *removed_ids*. False, nothing written:
    the file is no longer the one *payload* was made from (*read_stamp*)."""
    _jobs_lock_state.load_baseline = None  # nothing to reconcile: planned from the file under this lock
    _record_load_stamp(None)
    defs_only = _rs.definitions_only()
    return _save_jobs_unlocked(payload, removed_ids=removed_ids, over=(read_stamp,), definitions_only=defs_only,
                               overlay=_strip_runtime_list if defs_only else None)


def _refuse_save_over_records(jobs: list[dict[str, Any]]) -> None:
    """Mode ``0``: a record of a job in jobs.json or in *jobs* that is not folded yet, or a standing retirement
    of one in *jobs*, would undo this save on the next load."""
    records = _stored_records("0")
    if records is None:
        return
    ids = _rs.foldable(records, [*_rs.effective_jobs(_peek_jobs_unlocked() or [], records)[0], *jobs])
    ids |= records.standing & {str(j.get("id")) for j in jobs if isinstance(j, dict)}
    if ids:
        raise RuntimeError(f"cron records of {len(ids)} job(s) are not folded into jobs.json yet, or retire a job"
                           f" in this save; refusing to save: {', '.join(sorted(ids))}")


def clear_retired_job(job_id: str, *, by: str, why: str) -> list[str]:
    """Let a retired job run again, with its last definition: mark every standing retirement of *job_id* as
    cleared by *by*, because *why*. Returns their ``at`` values ([] = none stood). The records stay, so the
    same ``retired.json`` entry coming back retires nothing, nor does one dated before the clear; a later
    ``retired_at`` counts. The job starts with no runtime, so one limited to N runs counts them from 0 again."""
    from cron.lifecycle_journal import record_retirement_cleared
    job_id, by, why = str(job_id), (by or "").strip(), (why or "").strip()
    if not by or not why:
        raise ValueError("Clearing a retirement needs who (by) and why.")
    with _jobs_lock():
        if not _destructive_ok():
            raise CronLockDegraded("clearing a retirement needs the cross-process cron jobs lock; nothing written")
        load_jobs()  # takes new retired.json entries in first, so what is listed now is cleared too
        with _look() as conn:
            records = _rs.Records() if conn is None else _rs.read_records(conn, isolate=True)
            if conn is None or job_id not in records.standing:
                return []
            row = conn.execute("SELECT definition_json FROM job_local WHERE job_id=?", (job_id,)).fetchone()
        stamp = _jobs_file_stamp(_current_cron_store().jobs_file)
        disk = _peek_jobs_unlocked()
        if disk is None:
            raise RuntimeError("clearing a retirement needs a readable jobs.json; nothing written")
        # An older jobs.json may list the job: the kept definition replaces that one while it is still hidden.
        kept = _rs._json_object(row[0], f"job_local {job_id!r}") if row else None
        if kept is not None and kept.get("id") != job_id:
            raise ValueError(f"job_local {job_id!r} does not match its definition id; nothing written")
        listed = [j for j in disk if isinstance(j, dict) and str(j.get("id")) == job_id]
        if kept is None and not listed:  # cleared, it would be a job nothing defines: every load would refuse
            raise RuntimeError(_rs.no_definition_message(job_id, _current_cron_store().jobs_file))
        if kept is not None and any(_rs.strip_runtime(j) != kept for j in listed):
            if not _write_shown_file(
                    [kept if isinstance(j, dict) and str(j.get("id")) == job_id else j for j in disk], stamp):
                raise RuntimeError("jobs.json was replaced during the clear; the retirement stands, try again")
        job = None  # still hidden by an override nobody can read
        if not any(jid == job_id for jid, _ in records.torn):
            job = _rs._apply_overrides(listed[0] if kept is None else kept, records.overrides.get(job_id, {}))[0]
        with _runtime_txn() as conn:
            _rs.upsert_rows(conn, {job_id: {}})  # empty: no load adopts the old runtime of a file or the mirror
            cleared = _rs.clear_retirements(conn, job_id, by, why)
            record_retirement_cleared(job_id, cleared, job, by=by, why=why)  # before the commit, as the removal's
        return cleared


def _save_with_records(jobs: list[dict[str, Any]], mode: str, *, removed_ids: Optional[Collection[str]],
                       finished: bool) -> None:
    """``both``/``only`` save (caller holds ``_jobs_lock``): what changed since the load goes to the
    records; jobs.json follows in ``both``, in ``only`` just for a definition field that has no record (a prompt).
    Records commit first: a crash before the rename keeps the change, a save that fails puts them back."""
    _refuse_write_if_degraded(_rs.DB_NAME)
    _recover_pending_now()
    jobs = [{k: v for k, v in j.items() if k != _rs.STALE_KEY} if isinstance(j, dict) else j for j in jobs]
    disk = _peek_jobs_unlocked()
    if disk is None:
        raise RuntimeError(f"Cron database corrupted; refusing to overwrite {_current_cron_store().jobs_file}")
    with _rs.connect(_current_cron_store().cron_dir) as conn:
        records = _rs.read_records(conn, isolate=True)  # ty: ignore[invalid-argument-type]
    baseline = getattr(_jobs_lock_state, "load_baseline", None)
    file_defs = (_strip_runtime_list(disk) if mode == "only"  # adopts the runtime of a job this read hides
                 else [_rs.strip_runtime(j) if isinstance(j, dict) else j for j in disk])
    plan = _rs.plan_records(
        file_defs, records,
        [_rs.strip_runtime(j) if isinstance(j, dict) else j for j in jobs],
        None if baseline is None else {jid: _rs.strip_runtime(j) for jid, j in baseline.items()},
        removed=removed_ids or (), finished=finished)
    if mode == "only" and plan.file_changed:
        refuse_tracked_edits(_current_cron_store().jobs_file, file_defs, plan.file_defs, resumed={
            jid for (jid, group), row in plan.overrides.items() if group == "pause" and row["value"]["enabled"]})
    if plan.local and not _current_cron_store().jobs_file.exists():
        plan.file_changed = True  # no jobs.json reads as "no store": a local job needs one, if empty
    before, stamp = None, _jobs_file_stamp(_current_cron_store().jobs_file)
    if plan.ids():
        from cron.lifecycle_journal import _default_actor
        if _destructive_ok():
            with _runtime_txn(lands=False) as conn:
                before = _rs.snapshot_records(conn, plan.ids())
                _rs.write_records(conn, plan, _default_actor())
        else:
            raise RuntimeError("cron records require the jobs lock")
    try:
        _save_split_unlocked(jobs, removed_ids=removed_ids, file_plan=plan if mode == "only" else None)
    except BaseException:  # once jobs.json is replaced the save has landed: its records stay
        if before is not None and _jobs_file_stamp(_current_cron_store().jobs_file) == stamp and _destructive_ok():
            with _runtime_txn(lands=False) as conn:
                _rs.restore_records(conn, before)
        raise


def _split_store() -> bool:
    """Apollo ruling R3 (t_94e91559): json mode is in effect only once the fold has happened.
    While runtime_state.db exists (and is not the orphans-only remainder of a fold), every read
    and write behaves as in sqlite mode whatever ``HERMES_CRON_RUNTIME_STATE`` says: the kill
    switch changes what the next successful fold does (load_jobs, R1-gated), not what the store
    is now. A json-only write next to the rows would be overlaid by an older row on the next
    read and overwritten by the fold (Prism b696f63bccc1, ef86e5d00d84)."""
    if _rs.enabled():
        return True
    return _runtime_db_path().exists() and not _kill_switch_orphans_only()


def _fast_split() -> bool:
    """Single-job fast paths (caller holds ``_jobs_lock``): sqlite mode, or json mode while the db
    stays because the fold cannot run now (degraded lock, R1 + R3). With the cross-process lock in
    json mode the full ``load_jobs()`` path runs instead, and it folds first."""
    return _rs.enabled() or (not _destructive_ok() and _split_store())


def _normalize_repeat_completed(job: dict[str, Any]) -> bool:
    """Same rule load_jobs applies to the file's value, for a value merged from a runtime row:
    a non-negative int, else 0. Returns True when it changed the record."""
    rep = job.get("repeat")
    if not (isinstance(rep, dict) and "completed" in rep and (
            type(rep["completed"]) is not int or rep["completed"] < 0)):
        return False
    try:
        rep["completed"] = max(int(rep["completed"]), 0)
    except (TypeError, ValueError, OverflowError):
        rep["completed"] = 0
    return True


def _runtime_write_allowed() -> bool:
    """False when the test-context live-store guard would refuse a write to this store."""
    try:
        _guard_against_test_write_to_live_store(_current_cron_store().jobs_file)
        return True
    except RuntimeError:
        return False


def _read_runtime_rows(file_gen: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """All rows, after recovering an interrupted two-phase save (see ``_save_split_unlocked``):
    a pending generation the definitions file names is rolled forward, any other is dropped."""
    cron_dir = _current_cron_store().cron_dir
    existed = _rs.db_path(cron_dir).exists()
    if not existed and not _runtime_write_allowed():
        return {}
    # Open first, then decide (Prism 8cd4fa44c9bb): the rows come from the same connection that
    # created or found the database, so a sibling that creates it and writes rows after our
    # existence check is read, not answered with {}.
    with _rs.connect(cron_dir) as conn:  # creates it when absent (0600, see runtime_state.connect)
        conn.execute("BEGIN")
        pending = _rs.pending_gens(conn)
        rows = _rs._rows_of(conn)
        if pending and _write_refused_by_r4():
            # Prism 5fef6ead34bb: a contended section may not resolve the journal (R4), but it must
            # still SEE a committed generation's rows, or it reads (and a later save re-merges
            # from) pre-commit runtime. Same in-memory resolution merged_jobs uses; one snapshot.
            rows = _rs.resolve_committed_in_memory(conn, rows, file_gen)
        conn.execute("COMMIT")
    if not existed:
        _secure_runtime_db()
    if pending and _runtime_write_allowed() and getattr(_jobs_lock_state, "depth", 0) \
            and not _write_refused_by_r4():
        # Locked only: an unlocked reader cannot tell a crashed save from one in flight. A
        # contended section (R4) keeps the in-memory resolution above instead.
        _recover_pending_runtime(file_gen)
        return _rs.read_all(cron_dir)
    return rows


def _runtime_pending() -> bool:
    if not _runtime_db_path().exists():
        return False
    with _look() as conn:
        return conn is not None and bool(_rs.pending_gens(conn))


_DEGRADED_FOLD_WARNED: set[str] = set()


def _warn_degraded_fold_once() -> None:
    path = _runtime_db_path()
    if str(path) in _DEGRADED_FOLD_WARNED:
        return
    _DEGRADED_FOLD_WARNED.add(str(path))
    logger.error("cron runtime-state: %s=json but the cron jobs lock is degraded; not folding %s "
                 "back into jobs.json (that retires rows). Reading the merged view until a load "
                 "holds the cross-process lock", _rs.ENV_MODE, path)


def _discard_pending(conn, gen: str) -> None:
    """Drop pending generation *gen* (caller owns the transaction and has checked
    ``_destructive_ok()``, ruling R1)."""
    conn.execute("DELETE FROM pending_runtime WHERE gen=?", (gen,))


def _gen_lock_path(gen: str) -> Path:
    return _current_cron_store().cron_dir / f".runtime-gen-{gen}.lock"


@contextlib.contextmanager
def _gen_owner_lock(gen: str):
    """Held (flock LOCK_EX) by the save that owns generation *gen* from BEFORE its stage until
    after its apply/discard, so recovery can tell a live in-flight sibling (lock busy) from a
    crashed one (lock free) without guessing from age. Best effort: with no flock backend or no
    fd to spare it yields without a lock, and recovery falls back to the age bound."""
    path = _gen_lock_path(gen)
    fd = None
    if fcntl is not None:
        try:
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if fd is not None:
                os.close(fd)
            fd = None
            _unlink_quiet(str(path))
    try:
        yield
    finally:
        if fd is not None:
            _unlink_quiet(str(path))  # unlink while held: no reader can lock a stale file
            os.close(fd)


def _gen_owner_alive(gen: str) -> Optional[bool]:
    """True = the owning save holds its lock (in flight); False = the lock file exists and is free
    (owner died); None = no lock file (staged by an earlier build, or no flock): unknown."""
    if fcntl is None:
        return None
    try:
        fd = os.open(str(_gen_lock_path(gen)), os.O_RDWR)  # never create: absence is the signal
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _recover_pending_runtime(file_gen: Optional[str]) -> None:
    """Roll forward every COMMITTED generation: one whose commit marker is set in the database
    (``published_at``, ruling R2) or that the file names, oldest publication first; merge3 makes
    a replay of rows already applied harmless. An unpublished generation is discarded ONLY when
    the jobs lock is not degraded (R1) and its owner is provably dead: its owner's lock file is
    free (the owner died before publishing), or, when no lock file exists, it is older than
    ``_rs.pending_discard_after()`` by its staged_at. A generation whose owner still holds its
    lock is a sibling between its stage and its publish, whatever its age: it is left alone."""
    with _defs_cache_lock:
        _defs_cache.clear()  # entries parsed while a generation was pending are marked unusable
    if _write_refused_by_r4():
        # R4: recovery applies or discards rows, i.e. writes. A degraded section reads the merged
        # view with the generation still pending; the next section holding the lock resolves it.
        logger.warning("cron runtime-state: pending generation(s) left for the next locked "
                       "section (jobs lock degraded, ruling R4)")
        return
    with _runtime_txn() as conn:
        ages = _rs.pending_gen_ages(conn)
        committed = _rs.published_gens(conn)
        if file_gen and file_gen in ages and file_gen not in committed:
            committed.append(file_gen)
        bound = _rs.pending_discard_after()
        now = _rs._now()
        for gen in committed:
            n = _rs.apply_pending(conn, gen)
            logger.warning("cron runtime-state: rolled interrupted save %s forward "
                           "(%d row(s))", gen, n)
        for gen, staged_at in ages.items():
            if gen in committed:
                continue
            alive = _gen_owner_alive(gen)
            dead = alive is False or (alive is None and (
                staged_at is None or now - staged_at >= bound))
            if dead and _destructive_ok():
                _discard_pending(conn, gen)
                _unlink_quiet(str(_gen_lock_path(gen)))
                logger.warning("cron runtime-state: discarded interrupted save %s (its "
                               "definitions never reached jobs.json)", gen)


def _secure_runtime_db() -> None:
    """chmod 600 like jobs.json (the file is already created 0600; this also covers a database
    an older build or an operator created), and hand a root-created database back to the cron
    dir's owner so a root CLI write cannot lock the gateway user out."""
    cron_dir = _current_cron_store().cron_dir
    try:
        owner = os.stat(cron_dir)
    except OSError:
        owner = None
    base = _rs.db_path(cron_dir)
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(base) + suffix)
        if path.exists():
            _secure_file(path)
            with contextlib.suppress(OSError):
                current = os.stat(path)
                if owner is not None and (current.st_uid, current.st_gid) != (
                        owner.st_uid, owner.st_gid):
                    _preserve_file_ownership(path, owner)


def _unwritable_store_error(exc: Optional[BaseException]) -> Optional[OSError]:
    """The OSError a full disk or read-only mount means, for a SQLite write that hit one, else None.
    Looks through ``__context__``: SQLite rolls back by itself on a full disk, so the ROLLBACK that
    follows raises its own error. CANTOPEN is left alone: it is also what fd exhaustion gives."""
    while isinstance(exc, sqlite3.Error):
        code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
        if code in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_READONLY):
            return OSError(errno.ENOSPC if code == sqlite3.SQLITE_FULL else errno.EROFS, str(exc))
        exc = exc.__context__
    return None


@contextlib.contextmanager
def _runtime_txn(*, lands: bool = True, busy_timeout_s: Optional[float] = None):
    """Guarded runtime-db write transaction (the same test-context live-store guard every
    jobs.json write takes), then the permission/ownership pass when the db or a sidecar is new
    or we are root.

    Store health (cron/store_health.py): an unwritable store surfaces as OSError, like a failed
    jobs.json save, and a commit ends an outage that stopped dispatch. ``lands=False`` marks a step
    of a two-phase save, where jobs.json can still fail."""
    _guard_against_test_write_to_live_store(_current_cron_store().jobs_file)
    _refuse_write_if_degraded(_rs.DB_NAME)
    base = _runtime_db_path()
    fresh = not all(Path(str(base) + s).exists() for s in ("", "-wal", "-shm"))
    cron_dir = _current_cron_store().cron_dir
    try:
        with _rs.transaction(cron_dir, **({} if busy_timeout_s is None else {"busy_timeout_s": busy_timeout_s})) as conn:
            yield conn
    except sqlite3.Error as exc:
        unwritable = _unwritable_store_error(exc)
        if unwritable is None:
            raise
        raise unwritable from exc
    if lands:
        record = store_health.degraded_record(cron_dir)
        # last_probe is set once an advance/claim failed. An outage only jobs.json reported ends with
        # the next jobs.json write: SQLite can still commit into its WAL on a disk that is full.
        if record is not None and record.last_probe is not None:
            store_health.note_writable(cron_dir)
    if fresh or (hasattr(os, "geteuid") and os.geteuid() == 0):
        _secure_runtime_db()


def _write_runtime_rows(rows: dict[str, dict[str, Any]], *, delete_ids: Collection[str] = (),
                        current: Optional[dict[str, dict[str, Any]]] = None) -> int:
    with _runtime_txn() as conn:
        return _rs.upsert_rows(conn, rows, delete_ids=delete_ids, current=current)


def _adopt_file_runtime(adopt: list[dict[str, Any]],
                        rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Adopt the runtime fields of row-less jobs from jobs.json into rows (caller holds
    ``_jobs_lock``); returns the updated rows. This is the one-shot migration on first load after
    upgrade, and also covers a file the json kill switch wrote. jobs.json is NOT rewritten: it
    already carries exactly these values, so the rows are written without marking the mirror
    dirty. Idempotent: an adopted job has a row, and a row always wins over the file."""
    new_rows = {str(j["id"]): _rs.split_job(j)[1] for j in adopt}
    with _runtime_txn() as conn:
        existing = _rs._rows_of(conn)
        new_rows = {jid: r for jid, r in new_rows.items() if jid not in existing}
        _rs.upsert_rows(conn, new_rows, dirty=False)
        if new_rows:
            _record_mirror_stamp_if_unknown(conn)
        out = {**existing, **new_rows}
    if new_rows:
        logger.warning("cron runtime-state: adopted runtime fields of %d job(s) from jobs.json "
                       "into %s", len(new_rows), _rs.DB_NAME)
    return out


def _file_runtime_gen() -> Optional[str]:
    """The pending-generation id the on-disk jobs.json names, or None (error paths only: this
    parses the whole file)."""
    try:
        data, _ = _parse_jobs_file(_current_cron_store().jobs_file)
    except Exception:
        return None
    gen = data.get("runtime_gen") if isinstance(data, dict) else None
    return gen if isinstance(gen, str) else None


def _recover_pending_now() -> None:
    """Resolve an interrupted two-phase save before anything reads or replaces rows (caller holds
    ``_jobs_lock``): roll forward the generation the file names, drop any other."""
    if _runtime_pending():
        _recover_pending_runtime(_file_runtime_gen())


def _mirror_stamp(jobs_file: Path) -> Optional[tuple[float, float, float]]:
    """``(inode, size, mtime_ns)`` of jobs.json: an equal-length in-place rewrite keeps inode and
    size, only the mtime moves (Prism a131d31922ac)."""
    try:
        return _mirror_stamp_of(jobs_file.stat())
    except OSError:
        return None


def _mirror_stamp_of(st: os.stat_result) -> tuple[float, float, float]:
    return float(st.st_ino), float(st.st_size), float(st.st_mtime_ns)


_MIRROR_STAMP_KEYS = ("file_ino", "file_size", "file_mtime_ns")


def _store_mirror_stamp(conn, stamp: tuple[float, float, float]) -> None:
    conn.executemany("INSERT OR REPLACE INTO mirror_state(k, v) VALUES (?, ?)",
                     list(zip(_MIRROR_STAMP_KEYS, stamp)))


def _known_mirror_stamp(conn) -> Optional[tuple[Optional[float], ...]]:
    """The recorded identity, or None when none was recorded. A database from an earlier PR head
    recorded no mtime: that reads as a mismatch once, and the next flush records all three."""
    known = tuple(_rs._state(conn, k) for k in _MIRROR_STAMP_KEYS)
    return None if known[0] is None and known[1] is None else known


def _record_mirror_written(conn, seq: float) -> None:
    """jobs.json now reflects every row write up to *seq* (read in the snapshot whose rows were
    written into the file); remember the file's identity so an out-of-band replacement (a git
    level) is detected as a stale mirror."""
    # Prism 001ff3e96a30: a degraded sibling can publish and certify a NEWER mirror between our
    # pre-rename newer-mirror check and our rename. Our file is then stale: certifying its stamp
    # would make every later flush see "clean rows, known file" and leave the stale file on disk
    # for good. Record the stamp only when nothing newer was flushed; otherwise leave the
    # identity mismatched so the next flush repairs the file.
    already = _rs._state(conn, "flushed")
    _rs.mark_flushed(conn, seq)
    if already is not None and float(already) > float(seq):
        return
    published = getattr(_jobs_lock_state, "published_stamp", None)
    _jobs_lock_state.published_stamp = None
    on_disk = _mirror_stamp(_current_cron_store().jobs_file)
    # Prism 82966426a22c: certify the file THIS flush published, and only while it still occupies
    # the path. A sibling's rename that landed over it (or under it) means the file on disk is not
    # the one *seq* describes: leave the identity unrecorded so the next flush repairs it.
    if on_disk is not None and published is not None and on_disk == published:
        _store_mirror_stamp(conn, on_disk)


def _record_mirror_stamp_if_unknown(conn) -> None:
    """First adoption (Prism 79bacc90b295): jobs.json carries exactly the adopted values, so record
    its identity and an out-of-band replacement is detected from the first tick. Only when no
    identity is known yet: a known one that no longer matches is a replacement the next flush
    must repair, and the seq is untouched (other rows may still be ahead of the file)."""
    if _known_mirror_stamp(conn) is not None:
        return
    stamp = _mirror_stamp(_current_cron_store().jobs_file)
    if stamp is not None:
        _store_mirror_stamp(conn, stamp)


def maybe_flush_runtime_mirror(*, force: bool = False) -> bool:
    """Rewrite jobs.json as the merged view when the rows moved past it and the coalescing window
    (``HERMES_CRON_MIRROR_INTERVAL_S``, default 30 s, ``0`` = every touch) has elapsed, or when
    the file was replaced out of band. Runs from the scheduler tick and after each write section
    (never inside one: it would clobber the caller's load baseline). Writes nothing when the
    file already equals the merged view. Returns True when the file was rewritten."""
    if getattr(_jobs_lock_state, "depth", 0) or not _rs.enabled():
        return False
    store = _current_cron_store()
    if not _rs.db_path(store.cron_dir).exists() or not _runtime_write_allowed():
        return False
    with _look() as conn:
        if conn is None:
            return False
        since = _rs.dirty_since(conn)
        known = _known_mirror_stamp(conn)
    # A mode mismatch makes CLEAN rows due (Prism 3af0ec297c1c) but never skips the coalescing
    # window for dirty ones: their pending flush repairs the mode anyway, and bypassing the window
    # loads the whole registry on the first fire after every restart (t_14b3fa1d guard).
    replaced = (known is not None and _mirror_stamp(store.jobs_file) != known) \
        or (since is None and _runtime_mirror_out_of_mode())
    if since is None and not replaced:
        return False
    interval = _rs.mirror_interval()
    if since is not None and not replaced and not force and interval > 0 \
            and _rs._now() - since < interval:
        return False
    # Single-flight (t_45a4bee2): the due test above runs unlocked and every outermost section
    # exit runs it, so once the window elapses every exiting thread passes it and convoys on the
    # global lock, each re-reading the whole file just to find nothing to write. One flusher per
    # process: the in-flight one reads seq under the lock before the rows, so any write it misses
    # stays dirty for the next due call. ``force`` waits for the in-flight flush instead.
    if not _mirror_flush_gate.acquire(blocking=force):
        return False
    try:
        return _flush_runtime_mirror_locked(store)
    finally:
        _mirror_flush_gate.release()


# Process-local single-flight gate for the jobs.json mirror flush (see maybe_flush_runtime_mirror).
_mirror_flush_gate = threading.Lock()


def _flush_runtime_mirror_locked(store) -> bool:
    with _jobs_lock():
        with _look() as conn:
            if conn is None:
                return False
            seq = _rs.mirror_seq(conn)  # BEFORE the rows are read: a later write stays dirty
            epoch = _rs.mirror_epoch(conn)
            # Double-checked under the lock: a sibling process (or the flusher we waited behind)
            # may have published the merged view while we queued. Clean rows and a known file
            # mean nothing to do: skip the full load and parse of jobs.json.
            since = _rs.dirty_since(conn)
            known = _known_mirror_stamp(conn)
        defs_only = _rs.definitions_only()
        if since is None and not _runtime_mirror_out_of_mode() and not (
                known is not None and _mirror_stamp(store.jobs_file) != known):
            return False
        # Prism 39cce804d9e4: the identity of the definitions file the snapshot is BUILT from,
        # sampled before load_jobs reads it. Certification binds to these bytes, never to
        # whatever occupies the path after the publish.
        defs_stamp = _mirror_stamp(store.jobs_file)
        jobs = load_jobs()  # merged view; recovers a pending generation under the lock
        try:
            data, _ = _parse_jobs_file(store.jobs_file)
        except Exception:
            data = None
        rows = _rs.read_all(store.cron_dir)

        def to_mirror(payload: list[Any]) -> list[Any]:
            # After the shrink-merge (a degraded-lock sibling's create is kept): every job
            # with a row shows exactly its row, never a runtime value merged from disk.
            return [_rs.overlay_row(j, rows[str(j.get("id"))])
                    if isinstance(j, dict) and str(j.get("id")) in rows else j
                    for j in payload]

        mark = (epoch, seq) if epoch is not None else None
        if defs_only:
            # t_3c8fa4d6: the merged view goes to the untracked jobs.runtime.json; jobs.json is
            # rewritten only to strip a legacy merged file (once: after this it never carries
            # runtime, so later flushes leave its bytes alone).
            if not _publish_runtime_mirror(to_mirror(jobs), mark):
                return False  # a newer mirror is on disk: stays dirty
            wrote = True
            _rs.MIRROR_WRITES += 1
            if data is None or _rs.file_has_runtime(data) or (
                    isinstance(data, dict) and "runtime_gen" in data):
                if _record_mode() == "only":
                    raw = _peek_jobs_unlocked()
                    if raw is None:
                        return wrote  # never rewritten here; the mirror stays due
                    jobs = raw  # let the overlay adopt quarantined rows before stripping
                _save_jobs_unlocked(jobs, overlay=_strip_runtime_list, definitions_only=True)
            else:
                # jobs.json is not a mirror any more: certify the definitions file the mirror was
                # built from, so an out-of-band replacement (git level) is detected once, not on
                # every call. If it was replaced while we published (Prism 39cce804d9e4), the
                # mirror carries the OLD definitions: record nothing and leave the mirror due, so
                # the next flush rebuilds it from the new file.
                if defs_stamp is None or _mirror_stamp(store.jobs_file) != defs_stamp:
                    _jobs_lock_state.published_stamp = None
                    with _runtime_txn() as conn:
                        _rs.mark_due(conn)
                    return wrote
                _jobs_lock_state.published_stamp = defs_stamp
        else:
            if _record_mode() != "0":
                jobs = [{k: v for k, v in job.items() if k != _rs.STALE_KEY} for job in jobs]
            current = data.get("jobs") if isinstance(data, dict) else None
            wrote = not (isinstance(current, list) and current == jobs
                         and "runtime_gen" not in data and _rs.file_has_runtime(data))
            if not wrote:
                _unlink_quiet(str(_runtime_mirror_file()))  # switched off: no stale mirror (I5)
            if wrote:
                if not _save_jobs_unlocked(jobs, overlay=to_mirror, mirror_mark=mark,
                                           mirror_only=True):
                    return False  # a newer mirror is on disk: stays dirty (Prism e5b0da3eb246)
                _rs.MIRROR_WRITES += 1
        with _runtime_txn() as conn:
            _record_mirror_written(conn, seq)
    return wrote


def _strip_runtime_list(payload: list[Any]) -> list[Any]:
    """Definitions-only view of a jobs list (overlay for a definitions-only jobs.json write; runs
    under ``_jobs_lock`` BEFORE the rename). Runtime that a job with NO row still carries here (the
    shrink-merge read it from a legacy merged file, or an old-code sibling wrote it) is adopted into
    a row first, as ``load_jobs`` would, so stripping it from the file never loses it (I1)."""
    pulled = {str(j["id"]): _rs.split_job(j)[1] for j in payload
              if isinstance(j, dict) and j.get("id") and _rs.has_runtime(j)}
    if pulled and _record_mode() != "0":
        with _rs.connect(_current_cron_store().cron_dir) as conn:
            for jid, in conn.execute(  # ty: ignore[missing-union-attribute]
                    "SELECT job_id FROM job_retired WHERE cleared_at IS NULL"):
                pulled.pop(jid, None)
    if pulled:
        with _runtime_txn() as conn:
            existing = _rs._rows_of(conn)
            _rs.upsert_rows(conn, {jid: r for jid, r in pulled.items() if jid not in existing})
    return [_rs.strip_runtime(j) if isinstance(j, dict) else j for j in payload]


def _runtime_mirror_out_of_mode() -> bool:
    """t_3c8fa4d6: the PERSISTED files disagree with the mode (Prism 3af0ec297c1c: the shape of
    jobs.json decides, not only whether the mirror exists). On: jobs.json still carries runtime
    (legacy merged file) or the mirror is missing: publish/strip. Off: jobs.json is
    definitions-only or a stale mirror is present: the flush writes jobs.json merged, and that
    publish removes the mirror. A missing or unparsable jobs.json is never out of mode by shape."""
    merged = _jobs_file_carries_runtime()
    if _rs.definitions_only():
        mirror = _runtime_mirror_file()
        return merged is True or not mirror.exists() or (
            _record_mode() != "0" and _rs.mirror_overrides_mode(mirror) != _record_mode())
    return merged is False or _runtime_mirror_file().exists()


_TOP_UPDATED_AT_RE = re.compile(
    r'"updated_at"\s*:\s*"[^"]*"\s*(?:,\s*"runtime_gen"\s*:\s*"[^"]*"\s*)?\}\s*$')


def _jobs_file_carries_runtime() -> Optional[bool]:
    """Shape of the PERSISTED jobs.json, from a short prefix and suffix (never a full parse: this
    runs on every flush check, under the lock too): True when it carries a merged write's
    top-level keys (the leading mirror mark, or the trailing top-level ``updated_at`` every merged
    save writes and a definitions-only save never does), False when it has neither, None when
    missing. A hand-made merged file with neither is caught by the full parse of the next real
    flush (``_rs.file_has_runtime``)."""
    path = _current_cron_store().jobs_file
    if _file_mirror_mark(path) is not None:
        return True
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 512))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    return bool(_TOP_UPDATED_AT_RE.search(tail))


def _mirror_after_section() -> None:
    """Coalesced mirror flush when an outermost ``_jobs_lock`` section exits (every write path
    and the scheduler tick's due scan run inside one). Never re-entered from its own section and
    never fails the caller."""
    if getattr(_jobs_lock_state, "mirror_flushing", False):
        return
    _jobs_lock_state.mirror_flushing = True
    try:
        maybe_flush_runtime_mirror()
    except Exception:
        logger.warning("cron runtime-state: jobs.json mirror flush failed", exc_info=True)
    finally:
        _jobs_lock_state.mirror_flushing = False


@contextlib.contextmanager
def _no_mirror_flush():
    """No mirror flush when a ``_jobs_lock`` section inside this block exits."""
    prior = getattr(_jobs_lock_state, "mirror_flushing", False)
    _jobs_lock_state.mirror_flushing = True
    try:
        yield
    finally:
        _jobs_lock_state.mirror_flushing = prior


def _write_definitions_file(defs: list[dict[str, Any]], *, removed_ids: Collection[str] = (),
                            authoritative_rows: Optional[dict[str, dict[str, Any]]] = None) -> None:
    """Atomic temp+rename of *defs* as jobs.json. Used by the migration and the export only.
    Prism d925dce7cb01: the caller holds the lock, but a sibling whose lock acquisition timed out
    proceeds DEGRADED and can create a job after the caller read the file; the shrink-merge
    (``_merge_unexpected_disk_jobs``, the same guard every save takes) keeps that job."""
    jobs_file = _current_cron_store().jobs_file
    _guard_against_test_write_to_live_store(jobs_file)
    stat_before = None
    with contextlib.suppress(OSError):
        stat_before = os.stat(jobs_file)
    tmp_path = None
    try:
        for attempt in range(_SAVE_JOBS_MERGE_ATTEMPTS + 1):
            defs = _merge_unexpected_disk_jobs(defs, removed_ids=removed_ids)
            if authoritative_rows:
                # Prism 7b52062e31e5: the shrink-merge reconciles DEFINITIONS against a concurrent
                # file; runtime comes from the rows, never from a file the merge saw. Re-overlay so
                # an out-of-band file replacement cannot rewind a counter the db still holds.
                defs = [_rs.overlay_row(d, authoritative_rows[str(d.get("id"))])
                        if isinstance(d, dict) and str(d.get("id")) in authoritative_rows else d
                        for d in defs]
            tmp_path = _stage_jobs_payload(jobs_file, defs)
            # Verify-after-stage, as _save_jobs_unlocked does: a sibling landing during
            # serialization forces another merge round.
            if attempt < _SAVE_JOBS_MERGE_ATTEMPTS and _unmerged_disk_jobs(defs, removed_ids):
                _unlink_quiet(tmp_path)
                tmp_path = None
                continue
            break
        replaced = _publish_jobs_json(tmp_path, jobs_file)
    except BaseException:
        _unlink_quiet(tmp_path)
        raise
    fsync_directory(replaced.parent)
    _secure_file(replaced)
    _preserve_file_ownership(replaced, stat_before)
    _record_load_stamp(None)


class RuntimeRetireRefused(RuntimeError):
    """``runtime-export --retire`` refused (operator rollback step, nothing written)."""


class RuntimeExportNotWritten(CronLockDegraded):
    """``runtime-export`` on a degraded jobs lock (ruling R1, Prism 0e7b265dc160): the export may
    READ but not PUBLISH, since the definitions it read may already be stale. ``jobs`` is the
    merged payload it would have written; nothing is on disk."""

    def __init__(self, jobs: list[Any]):
        self.jobs = jobs
        super().__init__(
            f"lock degraded: not written (no cross-process lock on {_jobs_lock_file()}); jobs.json "
            f"and {_rs.DB_NAME} are unchanged")


class OpenOccurrencesRefused(RuntimeRetireRefused):
    """The database is the only portable copy of an open slot."""


class RuntimeOrphansRefused(RuntimeRetireRefused):
    """``runtime-export --retire`` refused: rows with no definition in jobs.json would be lost."""

    def __init__(self, ids: list[str]):
        self.ids = ids
        super().__init__(
            f"{len(ids)} runtime row(s) or override(s) have no definition in jobs.json ({', '.join(ids)}); "
            f"refusing to retire {_rs.DB_NAME} (rows kept). Re-add the definitions, or pass "
            "--drop-orphans to discard them")


class RuntimeRecordsUnshown(RuntimeRetireRefused):
    """``runtime-export`` refused: jobs.json does not show every record of the database, or the database does
    not have every entry of ``retired.json``."""

    def __init__(self, unreadable: Collection[str], unrecorded: Collection[str] = ()):
        if unrecorded:
            super().__init__(
                f"{_rs.RETIRED_NAME} retires job(s) {', '.join(sorted(unrecorded))}, and no load has recorded that; "
                f"refusing to retire {_rs.DB_NAME} (nothing written). Load the store once (`hermes cron list`) first")
            return
        super().__init__(
            f"{_rs.DB_NAME} holds changes made through the cron API that jobs.json does not show; refusing to "
            "export (nothing written). " + (
                f"Records of job(s) {', '.join(sorted(unreadable))} cannot be read: repair them first" if unreadable
                else "A load with the records switched off writes them there; export after that"))


def _export_snapshot(conn) -> tuple:
    """``(records, records as stored, occurrences that are over, rows, ids of unreadable rows, row texts)``, one snapshot: what is parsed AND
    what retire compares. The unreadable rows are counted (Prism 61ba1c33f294): a row that is not a JSON
    object has no record to fold into, and dropping the database would delete it unread."""
    conn.execute("BEGIN")
    out = (_rs.read_records(conn, isolate=True), _rs.record_rows(conn), occurrence_store.closed_count(conn),
           *_rs._rows_and_unreadable(conn), _rs.row_texts(conn))
    conn.execute("COMMIT")
    return out


def _refuse_export_over_records(jobs: list[Any], records: _rs.Records, stored: dict[str, list[tuple]], over: int, *,
                                retire: bool, drop_orphans: bool, keep_orphans: bool) -> Collection[str]:
    """Raise, before the export writes anything, when jobs.json (*jobs*) does not show the *records* or *retire*
    would lose one, or one of the *over* occurrences. Returns the finished one-shots jobs.json must no longer list once the database that hides
    them is gone; they never stop an export."""
    finished = set() if keep_orphans else records.standing - records.removed  # the kill switch's load takes them out
    listed = [j for j in jobs if not (isinstance(j, dict) and str(j.get("id")) in finished)]
    unreadable = records.unreadable | {jid for jid, _ in records.torn}
    if unreadable or _rs.effective_jobs(listed, records)[1] or (retire and _local_text_differs(listed, records)):
        raise RuntimeRecordsUnshown(unreadable)
    if retire and _rs.overrides_mode() != "0" and (new := _new_retirements(records)):  # mode 0 runs those jobs
        raise RuntimeRecordsUnshown((), {e["id"] for e in new})
    if retire and not keep_orphans and (held := _held_back(records)):  # --drop-orphans too: nobody asked to lose these
        raise RuntimeRetireRefused(
            f"{_rs.RETIRED_NAME} still lists job(s) {', '.join(sorted(held))}, and only the clear recorded in "
            f"{_rs.DB_NAME} keeps them running; refusing to retire it (nothing written). Take those entries out of "
            f"{_rs.RETIRED_NAME} first")
    removals = [row for row in stored["job_retired"] if row[3] != "finished"]
    if removals and retire and not (drop_orphans or keep_orphans):
        raise RuntimeRetireRefused(
            f"{_rs.DB_NAME} holds {len(removals)} retirement(s) of removed jobs, cleared ones included "
            f"({', '.join(sorted({row[0] for row in removals}))}); refusing to retire it (nothing written). Pass "
            "--drop-orphans to discard them")
    if over and retire and not (drop_orphans or keep_orphans):
        raise RuntimeRetireRefused(
            f"{_rs.DB_NAME} holds {over} cron occurrence(s) that are over (done, missed or cancelled), and jobs.json has "
            "no place for them; refusing to retire it (nothing written). Pass --drop-orphans to discard them")
    return finished if retire else ()


def _local_text_differs(jobs: list[Any], records: _rs.Records) -> bool:
    """Whether a local definition says something else than jobs.json. The file wins; the mode ``0`` load that
    drops the local one journals it first (``_show_records``), an export does not."""
    for job in jobs:
        jid = str(job.get("id")) if isinstance(job, dict) else ""
        if jid in records.local:
            local = _rs._apply_overrides(records.local[jid], records.overrides.get(jid, {}))[0]
            if {k: v for k, v in local.items() if k != _rs.STALE_KEY} != _rs.strip_runtime(job):
                return True
    return False


def _retire_runtime_rows(conn, folded: dict[str, str]) -> list[str]:
    """Compare-and-delete the rows folded into jobs.json (caller checked ``_destructive_ok()``,
    R1): ``folded`` maps each job id to the row text the export snapshot read. A row a
    degraded-lock sibling rewrote since is kept (its newer value is not in the file); returns
    those ids (Prism c10b8ca4d934 / fb81a100b27c)."""
    return _rs.delete_rows_if_unchanged(conn, folded)


def _retire_folded(folded: dict[str, str], stored: dict[str, list[tuple]], shown: Optional[Collection[str]],
                   stays: bool) -> list[str]:
    """Drop from the database what jobs.json now holds: the rows *folded*, the records of the jobs *shown* and, when
    the database *stays*, the open occurrences. Returns the ids a sibling changed since. The kill switch comes by
    after every save: with nothing to drop it takes no write lock, which a locked database would refuse."""
    records = any(shown is None or row[0] in shown for table in ("job_override", "job_local") for row in stored[table])
    if stays and not folded and not records:
        with _rs.connect(_current_cron_store().cron_dir) as conn:
            assert conn is not None  # create=True
            if not occurrence_store.holds_slots(conn):
                return []
    changed: list[str] = []
    if _destructive_ok():  # compare-and-delete the folded rows only
        with _runtime_txn() as conn:
            changed = _retire_runtime_rows(conn, folded) + _rs.delete_records_if_unchanged(conn, stored, shown)
            if stays and not changed:
                occurrence_store.hand_back(conn)
    return changed


def _unfolded(conn, drop_orphans: bool) -> list[str]:
    """What removing the database would lose."""
    left = [r[0] for r in conn.execute(
        "SELECT job_id FROM job_runtime UNION SELECT job_id FROM job_override"
        " UNION SELECT job_id FROM job_local UNION SELECT job_id FROM job_retired").fetchall()]
    if not drop_orphans and occurrence_store.closed_count(conn):
        left.append("occurrences that are over")
    return left


def export_runtime_to_json(jobs: Optional[list[dict[str, Any]]] = None, *, retire: bool = True,
                           drop_orphans: bool = False, keep_orphans: bool = False) -> int:
    """Reverse of the migration (kill switch ``HERMES_CRON_RUNTIME_STATE=json`` and
    ``hermes cron runtime-export --to-json``): write every row back into its job in jobs.json.
    With *retire*, then remove the database. For a job with a row (even an empty one) the row is
    authoritative: the file's runtime keys are dropped first, so a cleared value cannot be
    resurrected. Refuses (raises, writes nothing, deletes nothing) on a missing jobs.json or a
    payload without a jobs list while the database exists: the definitions may only be temporarily
    missing, and the rows are the only copy of the runtime state.

    Rows whose job is not in jobs.json (a git level dropped the definition) have no record to
    carry them: their ids are logged and the rows stay in the database. *retire* then REFUSES
    (``RuntimeOrphansRefused``, nothing written) unless *drop_orphans* (Prism 747baaf507d1), or,
    with *keep_orphans* (the json kill switch's automatic fold in load_jobs, which must not raise),
    retires every row that HAS a definition and keeps only the orphan rows in the database.
    *retire* on a degraded jobs lock refuses on EVERY path, *keep_orphans* included (ruling R1;
    load_jobs checks ``_destructive_ok()`` before it calls here). Returns the number of jobs that
    had a row.

    Definition records (``_refuse_export_over_records``): refuses while jobs.json does not show them. *retire*
    drops those it shows, and refuses over a removed job's retirement unless *drop_orphans* discards it
    or *keep_orphans* keeps it. The same goes for the occurrence rows of runs that are over: a job's newest one is
    the proof that its slot must not fire again."""
    with _jobs_lock():
        jobs_file = _current_cron_store().jobs_file
        cron_dir = _current_cron_store().cron_dir
        if not _rs.db_path(cron_dir).exists():
            return 0
        if retire and not _destructive_ok():
            # Prism 21c210e015e8, ruling R1: without the cross-process lock a sibling's committed
            # row write between our read and the delete below would be lost with the database.
            raise RuntimeRetireRefused(
                f"the cron jobs lock is degraded (no cross-process lock on {_jobs_lock_file()}); "
                f"refusing to retire {_rs.DB_NAME} (nothing written, rows kept). Retry when no "
                "other process holds the lock")
        if jobs is None:
            if not jobs_file.exists():
                raise RuntimeError(
                    f"{jobs_file} is missing; refusing runtime export (rows kept in {_rs.DB_NAME})")
            data, _ = _parse_jobs_file(jobs_file)
            jobs = data.get("jobs") if isinstance(data, dict) else data
            if not isinstance(jobs, list):
                raise RuntimeError(
                    f"{jobs_file} has no jobs list; refusing runtime export "
                    f"(rows kept in {_rs.DB_NAME})")
            # Prism 4f29022e225a: record what we read as this section's baseline, so the publish's
            # shrink-merge reconciles a degraded sibling's edit to an EXISTING job (a pause) per
            # field instead of republishing our stale definition over it.
            _record_load_baseline(jobs)
        _guard_against_test_write_to_live_store(jobs_file)
        _recover_pending_now()  # a generation the file names is part of the rows to export
        with _rs.connect(cron_dir) as conn:
            if retire and _rs.has_authoritative_open_occurrences(conn, cron_dir.parent):
                raise OpenOccurrencesRefused(_rs.OPEN_OCCURRENCES_HINT)
            records, stored, over, rows, unreadable, texts = _export_snapshot(conn)
        gone = _refuse_export_over_records(jobs, records, stored, over, retire=retire, drop_orphans=drop_orphans,
                                           keep_orphans=keep_orphans)
        jobs = [j for j in jobs if not (isinstance(j, dict) and str(j.get("id")) in gone)]
        rows = {jid: row for jid, row in rows.items() if jid not in records.standing}
        if unreadable and retire and not keep_orphans:
            raise RuntimeError(
                f"{len(unreadable)} runtime row(s) in {_rs.DB_NAME} are not readable JSON objects "
                f"({', '.join(unreadable)}); refusing to retire it (nothing written, rows kept)")
        file_ids = {str(j.get("id")) for j in jobs if isinstance(j, dict)}
        orphans = sorted((rows.keys() | records.overrides.keys()) - records.standing - file_ids)
        if orphans:
            if retire and not (drop_orphans or keep_orphans):
                raise RuntimeOrphansRefused(orphans)
            logger.warning("cron runtime-state: %d runtime row(s) or override(s) have no definition in jobs.json"
                           " (%s); %s", len(orphans), ", ".join(orphans),
                           "dropped with the database" if retire and drop_orphans
                           else "kept in the database")
        # keep_orphans (kill switch, must not raise): unreadable rows are kept like orphans.
        kept = ([] if drop_orphans else orphans) + unreadable + (sorted(records.standing) if keep_orphans else [])
        no_place = len(stored["job_retired"]) + over
        stays = bool(kept or (keep_orphans and no_place))
        if unreadable:
            logger.error("cron runtime-state: %d unreadable runtime row(s) kept in %s: %s",
                         len(unreadable), _rs.DB_NAME, ", ".join(unreadable))
        applied = 0
        merged: list[Any] = []
        for job in jobs:
            row = rows.get(str(job.get("id"))) if isinstance(job, dict) else None
            if row is not None:
                job = _rs.overlay_row(job, row)
                applied += 1
            merged.append(job)
        if not _destructive_ok():
            # Only reachable without retire (retire refused above). The jobs list may predate a
            # sibling's write (the read is outside any cross-process lock): never publish it.
            raise RuntimeExportNotWritten(merged)
        if applied or gone or not stays:
            _write_definitions_file(merged, authoritative_rows=rows, removed_ids=gone)
        changed: list[str] = []
        if retire:
            changed = _retire_folded({j: text for j, text in texts.items() if j not in kept}, stored,
                                     file_ids - records.standing if keep_orphans else None, stays)
        if retire and changed:
            # A sibling wrote these rows after our snapshot: jobs.json carries the older value,
            # so the database (still the source of truth for them) is kept.
            msg = (f"{len(changed)} runtime row(s) or record(s) changed while exporting "
                   f"({', '.join(changed)}); {_rs.DB_NAME} kept (those rows are newer than "
                   "jobs.json). Re-run the export")
            if keep_orphans:
                logger.warning("cron runtime-state: %s", msg)
                return applied
            raise RuntimeRetireRefused(msg)
        if retire and stays:
            _occ_brought_up.discard(str(_runtime_db_path()))
            logger.log(logging.WARNING if applied + len(kept) else logging.DEBUG,
                       "cron runtime-state: exported runtime fields of %d job(s) back into jobs.json; %s kept for %d "
                       "row(s) and %d retirement(s) or occurrence(s) that are over",
                       applied, _rs.DB_NAME, len(kept), no_place)
            return applied
        if retire and _destructive_ok():
            # Prism 40994c5a66e9: compare-and-delete covers only the rows in OUR snapshot. A sibling
            # that entered degraded mode can commit a row we never read (a job with no row before)
            # between the snapshot and here; dropping the file would lose it unfolded. Drop only an
            # EMPTY table, else keep the db and refuse/log exactly as a changed row does.
            # Prism 1756ca4cf04c: the empty check and the unlink happen inside ONE write
            # transaction (BEGIN IMMEDIATE holds the db's single writer slot). A degraded sibling's
            # write waits on that slot (or fails busy) and cannot commit between the check and the
            # removal; after the unlink its retry recreates a fresh empty db, no row is lost.
            # Prism 8f84982f235d: Windows cannot unlink a database SQLite holds open, so the drop
            # runs AFTER the check's connection closes. Exclusion holds anyway: we are inside a
            # NON-degraded section (_destructive_ok), so every other writer takes the same flock
            # and, under R4, a contended one refuses before writing. The txn only gives the check
            # a consistent read.
            with _runtime_txn() as conn:
                left = _unfolded(conn, drop_orphans)
            if left:
                msg = (f"{len(left)} runtime row(s) or record(s) appeared while exporting "
                       f"({', '.join(left)}); {_rs.DB_NAME} kept (not folded into jobs.json). "
                       "Re-run the export")
                if keep_orphans:
                    logger.warning("cron runtime-state: %s", msg)
                    return applied
                raise RuntimeRetireRefused(msg)
            _rs.release_anchor(cron_dir)  # and this section's kept connection
            _rs.drop_database(cron_dir)
        logger.warning("cron runtime-state: exported runtime fields of %d job(s) back into "
                       "jobs.json%s", applied, f" and removed {_rs.DB_NAME}" if retire else "")
        return applied


# Parsed definitions keyed by jobs.json stamp, for the single-job fast path: a runtime touch then
# costs one stat() instead of a 1.4 MB parse + whole-store deepcopy. Never handed out: callers get
# a deepcopy of ONE record.
_defs_cache: dict[str, tuple[tuple[Any, Optional[int]], dict[str, dict[str, Any]], bool]] = {}
_defs_cache_lock = threading.Lock()
_defs_parse_lock = threading.Lock()


def _cached_definition(job_id: Any) -> tuple[bool, Optional[dict[str, Any]], bool]:
    """``(usable, definition_copy, file_has_runtime)``. ``usable`` is False when the fast path
    must not be used (file missing/unreadable/non-canonical, duplicate ids, pending generation):
    the caller then takes the full load_jobs() path, which repairs/recovers. A job whose
    ``file_has_runtime`` is True and that has NO row also needs that path (adoption).

    The cache holds what jobs.json says. With records on, this job's own are read on every call and
    applied to the copy (``_recorded_definition``), so a pause from another process counts at once."""
    mode, job_id = _record_mode(), str(job_id)
    jobs_file = _current_cron_store().jobs_file
    stamp = _jobs_file_stamp(jobs_file)
    if stamp is None:
        return False, None, False
    # Prism f92e5396970e: a generation published (R2 marker) by a save that crashed before its
    # rename leaves jobs.json's stamp unchanged; key the cache on the newest published pending
    # rowid too, so the reparse below sees the pending generation and the full path recovers it.
    records = _rs.Records()
    with _look() as conn:
        token = _rs.published_token(conn) if conn is not None else None
        if mode == "0":
            if conn is not None and _rs.unsettled(conn, job_id):  # left over from another mode
                return False, None, False
        elif conn is not None:
            conn.execute("BEGIN")  # its override and its local definition from one snapshot
            records = _rs.read_records(conn, isolate=True, job_id=job_id)
            conn.execute("COMMIT")
    stamp = (stamp, token)
    key = str(jobs_file)
    with _defs_cache_lock:
        cached = _defs_cache.get(key)
    if cached is None or cached[0] != stamp:
        # One parse per stamp: claim heartbeats no longer queue on _jobs_lock, so without this
        # every concurrent heartbeat would re-parse the 1.4 MB file after a mirror rewrite.
        with _defs_parse_lock:
            with _defs_cache_lock:
                cached = _defs_cache.get(key)
            if cached is None or cached[0] != stamp:
                try:
                    data, strict_retry = _parse_jobs_file(jobs_file)
                except Exception:
                    return False, None, False
                jobs = data.get("jobs") if isinstance(data, dict) else None
                by_id: dict[str, dict[str, Any]] = {}
                # A pending two-phase generation needs the full load_jobs() recovery first.
                usable = not strict_retry and isinstance(jobs, list) and not _runtime_pending()
                for job in jobs if isinstance(jobs, list) else ():
                    if not isinstance(job, dict) or not job.get("id") or str(job["id"]) in by_id:
                        usable = False
                        break
                    # jobs.json is the merged MIRROR: keep the definition half, and remember
                    # whether the file carried runtime (a job with no row must then be adopted
                    # by load_jobs first).
                    by_id[str(job["id"])] = (_rs.strip_runtime(job), _rs.has_runtime(job))
                cached = (stamp, by_id, usable)
                with _defs_cache_lock:
                    _defs_cache[key] = cached
    if not cached[2]:
        return False, None, False
    found = cached[1].get(job_id)
    if mode != "0":
        return _recorded_definition(job_id, None if found is None else found[0], records)
    if found is None:
        return True, None, False
    return True, copy.deepcopy(found[0]), found[1]


def _recorded_definition(job_id: str, in_file: Optional[dict[str, Any]],
                         records: _rs.Records) -> tuple[bool, Optional[dict[str, Any]], bool]:
    """``_cached_definition`` with records on: what ``_rs.effective_jobs`` shows for this one job. Only a full
    load can answer for a job that is retired, has an unreadable record or is defined nowhere (it may be lost:
    ``_refuse_lossy_repair``), and only that adopts the runtime of one with no row, so ``file_has_runtime`` is
    True for every job here."""
    definition = records.local.get(job_id) if in_file is None else in_file
    if (definition is None or job_id in records.retired or job_id in records.unreadable
            or any(e["id"] == job_id for e in _new_retirements(records))):
        return False, None, False
    return True, _rs._apply_overrides(copy.deepcopy(definition), records.overrides.get(job_id, {}))[0], True


def _read_one_row(job_id: Any) -> Optional[dict[str, Any]]:
    """The job's row, or ``None`` when it has none.

    A ``create=True`` read can be the FIRST opener of the database (Prism 2c3f3aae44ab): a root
    process reading a runtime-free job would otherwise leave a root-owned 0600 db that the profile
    owner cannot open. Run the same permission/ownership pass ``_runtime_txn`` runs when the db or a
    sidecar is new or we are root."""
    base = _runtime_db_path()
    fresh = not Path(base).exists()  # a read opens no -wal/-shm, so key freshness on the db file alone
    create = _runtime_write_allowed()
    with _rs.connect(_current_cron_store().cron_dir, create=create) as conn:
        row = _rs.read_row(conn, str(job_id)) if conn is not None else None
    if create and (fresh or (hasattr(os, "geteuid") and os.geteuid() == 0)):
        _secure_runtime_db()
    return row


class _SingleJobScope:
    """Marks a ``_with_job`` fast-path list so ``save_jobs`` records the save instead of writing.
    ``after_save`` holds journal appends made inside *fn*: they run only once the deferred save has
    actually persisted (Prism 4d551ee5b115), never for a write that then refused or raised."""

    def __init__(self, jobs: list[dict[str, Any]]):
        self.jobs = jobs
        self.saved = False
        self.removed: Optional[Collection[str]] = None
        self.finished = False
        self.after_save: list[Callable[[], None]] = []


def _after_store_write(call: Callable[[], None]) -> None:
    """Run a journal append after the store write it describes has landed. Inside a ``_with_job``
    fast-path callback the ``save_jobs`` there only marks the scope, so the append waits for the
    scope's real persist; everywhere else the write already happened and it runs now."""
    scope = getattr(_jobs_lock_state, "single_job_scope", None)
    if scope is not None:
        scope.after_save.append(call)
    else:
        call()


def _folded_runtime_rows() -> dict[str, dict[str, Any]]:
    """Runtime halves of every record in jobs.json on disk (the folded values after an export
    retired the database). Empty when the file is unreadable."""
    try:
        data, _ = _parse_jobs_file(_current_cron_store().jobs_file)
    except Exception:
        return {}
    file_jobs = data.get("jobs") if isinstance(data, dict) else data
    return {str(j.get("id")): _rs.split_job(copy.deepcopy(j))[1]
            for j in (file_jobs or []) if isinstance(j, dict) and j.get("id")}


def _with_job_runtime(job_id: Any, fn: Callable, missing: Any) -> Any:
    """``_with_job`` fast path (sqlite mode, caller holds ``_jobs_lock``): build ONE record from
    the cached definition + its row, run *fn* on a one-element list, then persist only the row
    when *fn*'s save left the definition half untouched. The row write re-reads the row inside its
    IMMEDIATE transaction and three-way merges per key against what *fn* started from, so a
    degraded-lock sibling's concurrent write to a key *fn* did not touch survives. Any definition
    change or removal takes the full load/save path with the record *fn* produced."""
    usable, definition, file_runtime = _cached_definition(job_id)
    if not usable:
        return _MISSING_FAST
    if definition is None:
        return missing
    base_runtime = _read_one_row(job_id)
    if base_runtime is None:
        if file_runtime:
            return _MISSING_FAST  # load_jobs adopts the file's runtime into a row first
        base_runtime = {}
    job = definition
    _rs.apply_runtime(job, copy.deepcopy(base_runtime))
    _normalize_repeat_completed(job)  # same view load_jobs hands out (a73bd19ead9a)
    _before_job_edit(job)
    original_def = _rs.strip_runtime(copy.deepcopy(job))
    original_job = copy.deepcopy(job)  # the baseline *fn* started from (definition + row)
    jobs = [job]
    scope = _SingleJobScope(jobs)
    prior = getattr(_jobs_lock_state, "single_job_scope", None)
    _jobs_lock_state.single_job_scope = scope
    try:
        result = fn(jobs, 0, job)
    finally:
        _jobs_lock_state.single_job_scope = prior
    if not scope.saved:
        return result
    if scope.removed or len(jobs) != 1 or str(jobs[0].get("id")) != str(job_id):
        with _shallow_baseline():
            full = [j for j in load_jobs() if str(j.get("id")) != str(job_id)] + list(jobs)
            save_jobs(full, removed_ids=scope.removed, finished=scope.finished)
        _flush_after_save(scope)
        return result
    new_def, new_runtime = _rs.split_job(jobs[0])
    if new_def != original_def:
        with _shallow_baseline():
            full = load_jobs()
            for i, existing in enumerate(full):
                if str(existing.get("id")) == str(job_id):
                    # Reconcile against the ORIGINAL baseline *fn* started from, not this fresh
                    # load: a degraded-lock sibling's write since then (e.g. a pause) is in the
                    # fresh baseline, so a plain replace would read our stale copy of it as our
                    # own change. A new record: the loaded one is never edited in place.
                    full[i] = _reconcile_job_fields(jobs[0], existing, original_job)
            save_jobs(full)
        _flush_after_save(scope)
        return result
    with _runtime_txn() as conn:
        disk = _rs.read_row(conn, str(job_id))
        if disk is None and base_runtime is not None:
            # Prism 736d658ee6b2 (+ ee01a8d9dc87: an EMPTY baseline row is still a row that was
            # folded; recover whenever the row is absent, never on truthiness): the row we started from is GONE (an export folded and retired it
            # while *fn* ran; its values now live in jobs.json). Merging against {} would read every
            # unchanged baseline field as a concurrent delete and write a partial row that then
            # overrides the folded file. Reconcile against the folded record instead.
            folded = _folded_runtime_rows().get(str(job_id))
            disk = folded if folded is not None else dict(base_runtime)
        disk = disk or {}
        merged = _reconcile_job_fields(new_runtime, disk, base_runtime) if disk != base_runtime \
            else new_runtime
        _rs.upsert_rows(conn, {str(job_id): merged})
        records = {str(job_id): _rs.overlay_row(jobs[0], merged)}
        authoritative = _commit_occurrences(conn, records)
    if not authoritative:
        _write_occurrences(records)
    _flush_after_save(scope)
    return result


_MISSING_FAST = object()


# --- Occurrence rows beside the slot fields (docs/ontology/a1-providers-messages-cron.md, section 9, slice C2) ---
#
# ``records.cron_occurrences``: ``off`` (shipped) writes nothing; ``shadow`` keeps the ``occurrences`` table of
# runtime_state.db in step with the slot fields and logs ``record_mismatch`` where it is not. The fields decide what
# fires in shadow. In on, scans and claims read the rows; runtime writes commit both together.
#
# In shadow a row follows the committed fields, in a transaction of its own: a full disk makes SQLite drop the
# whole transaction, savepoints too, so a shared one could lose a claim or a completion. A crash between the two
# commits leaves the rows one step behind; the first scan of the next process brings them up.
#
# The points that change a slot only say what the fields cannot (``_note_occurrence``): how the old slot ended, which
# slot a claim took, how a run ended. A writer that says nothing still gets rows that agree; a slot it gave up reads
# ``cancelled``.
#
# ``done`` means the run is over, whatever its result: that is in the executions row of the same job and slot.
# ``claimed`` covers the whole run: no writer in this module sees it start.

_OCC_WAITING = ("due", "held")
_OCC_IN_FLIGHT = ("claimed", "running")
_OCC_BUSY_S = 0.25  # how long the write of a shadow row waits for the database, its open included
_OCC_SCAN_BUSY_S = 2.0  # in on, how long a due scan waits for it before it goes by the job fields
_OCC_PRUNE_INTERVAL_S = 3600.0
_OCC_KEEP_CLOSED = 10  # per job. The store's 50 makes one prune hold the database for 1.2 s with 900 jobs.
_occ_said: set[tuple[str, ...]] = set()  # mismatches (store, job, field) and failures (store, text) already logged
_occ_brought_up: set[str] = set()  # stores whose rows this process has checked against every job
_occ_pruned_at: dict[str, float] = {}


@dataclass(frozen=True)
class _Slots:
    """What a job's fields say about its occurrences. Instants are UTC ISO text, as in the table."""

    next_at: Optional[str] = None
    pending: Optional[str] = None
    restore: Optional[str] = None  # the scheduled slot under a queued run-now
    owner: Optional[str] = None  # of the fire claim
    refire_owed: bool = False  # an interrupted run waits for its restart_requeue / replay_pending
    cause: occurrence_store.Cause = "schedule"  # of ``next_at``
    prompt: Optional[str] = None
    key: str = ""  # the expression ``next_at`` was computed from
    key_stamped: bool = False  # else it is only the job's present one

    def waiting(self, rows: list[occurrence_store.Occurrence]) -> list[str]:
        """The slots still to run. A run-now of a one-shot past its time keeps ``next_run_at`` and the saved slot
        while it runs, and uses that slot up."""
        taken = any(r.state in _OCC_IN_FLIGHT and r.due_at == self.next_at and r.cause != "schedule" for r in rows)
        return sorted({at for at in (self.next_at, self.pending, None if taken else self.restore) if at})


def _occ_instant(value: Any) -> Optional[str]:
    at = _parse_aware(value) if isinstance(value, str) else None
    return at.astimezone(UTC).isoformat() if at is not None else None


def _slots_of(job: Optional[dict[str, Any]]) -> _Slots:
    if job is None:
        return _Slots()
    schedule, claim, pending = job.get("schedule") or {}, job.get("fire_claim"), job.get("pending_slot")
    next_run = job.get("next_run_at")
    retry, owed = job.get("unreachable_retry") or {}, job.get(RESTART_REQUEUE_KEY) or job.get("replay_pending")
    cause: occurrence_store.Cause = "schedule"
    failed_expr = job.get("quota_hold_cron_expr") if job.get("quota_hold_until") == next_run else None
    if next_run and job.get("manual_run_at") == next_run:
        cause = "manual"
    elif next_run and (retry.get("at") == next_run or failed_expr):
        cause = "retry"
    return _Slots(
        next_at=_occ_instant(next_run),
        pending=_occ_instant(pending.get("scheduled_at")) if isinstance(pending, dict) else None,
        restore=_occ_instant(job.get(extra_fire.RESTORE_KEY)) if extra_fire.queued(job) else None,
        owner=str(claim["by"]) if isinstance(claim, dict) and claim.get("by") else None,
        refire_owed=bool(owed), cause=cause,
        prompt=job.get("manual_run_prompt") if cause == "manual" else None,
        # a recovery fire belongs to the schedule of the run that failed, also after an edit
        key=str((cause == "retry" and failed_expr)
                or (schedule.get("kind") == "cron" and job.get(NEXT_RUN_EXPR_KEY)) or schedule.get("expr")
                or schedule.get("run_at") or f"every {schedule.get('minutes')}m"),
        key_stamped=schedule.get("kind") == "cron" and bool(job.get(NEXT_RUN_EXPR_KEY)))


def _occurrence_mode() -> str:
    """The switch of the profile that owns the store, not of the caller: two writers of one store must agree."""
    from hermes_cli.record_switch import profile_mode

    return profile_mode("cron_occurrences", _current_cron_store().cron_dir.parent)


def _occurrences_on() -> bool:
    return _occurrence_mode() != "off"


def _note_occurrence(job_id: Any, **said: Any) -> None:
    """For the next save in this jobs-lock section: ``ended`` (state of a slot the job gives up), ``claimed`` (the
    ``next_run_at``-style value and cause a fire claim takes), ``finished`` (a run ended; its success), ``unclaimed`` (the slot
    that run used up and its cause, when it held no fire claim: ``cron run --wait``)."""
    notes = getattr(_jobs_lock_state, "occ_notes", None)
    if notes is not None:
        notes.setdefault(str(job_id), {}).update(said)


@contextlib.contextmanager
def _occurrence_txn():
    """A write transaction that gives up fast. As in ``_runtime_txn``, a file it made as root goes to the owner."""
    base = _runtime_db_path()
    fresh = not all(Path(str(base) + s).exists() for s in ("", "-wal", "-shm"))
    try:
        with _rs.connect(_current_cron_store().cron_dir, busy_timeout_s=_OCC_BUSY_S) as conn:
            assert conn is not None  # create=True
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    finally:
        if fresh or (hasattr(os, "geteuid") and os.geteuid() == 0):
            _secure_runtime_db()


def _occ_failed(exc: Exception) -> None:
    said = (str(_runtime_db_path()), f"{type(exc).__name__}: {exc}")
    if said not in _occ_said:
        _occ_said.add(said)
        logger.warning("cron_occurrences: rows not written to %s (%s); cron goes on by the job fields", *said)


def _write_occurrences(records: dict[str, Optional[dict[str, Any]]], *, named_rows_only: bool = False) -> None:
    """Bring the rows of *records* (merged job by id, None: removed) in step with their committed fields, then
    compare. Never raises: nothing here may stop a fire. Caller holds ``_jobs_lock``."""
    try:
        notes = getattr(_jobs_lock_state, "occ_notes", None) or {}
        said = {jid: notes.pop(jid, {}) for jid in records}
        if not _occurrences_on():
            _occ_brought_up.discard(str(_runtime_db_path()))  # the rows fall behind from here
            return
        if not records or not _split_store() or _write_refused_by_r4():
            return  # json mode in effect: no slot has a row, and those a fold kept are history
        from cron.runs_on import rows_for_this_host

        # A job another computer runs keeps its rows in that computer's file.
        here = {str(j["id"]) for j in rows_for_this_host(
            [j for j in records.values() if j is not None], named_rows_only=named_rows_only)}
        differ: list[tuple] = []
        with _occurrence_txn() as conn:
            for jid, job in records.items():
                if job is None or jid in here:
                    slots = _slots_of(job)
                    _follow_slots(conn, jid, slots, said[jid], job or {})
                    differ += [(jid, *found) for found in _occurrence_mismatches(conn, jid, slots, job or {})]
            occurrence_store.record_comparison(conn, len(differ))
        _log_mismatches(differ)
    except Exception as exc:  # health: allow BLE001 -- whatever fails here, the fields are committed and decide; it is logged
        _occ_failed(exc)


def _log_mismatches(differ: list[tuple]) -> None:
    for jid, what, old, new in differ:
        if (seen := (str(_runtime_db_path()), jid, what)) not in _occ_said:
            _occ_said.add(seen)
            logger.warning("record_mismatch name=cron_occurrences key=%s field=%s old=%r new=%r", jid, what, old, new)


def _commit_occurrences(conn, records):
    """In on mode a lost row claim must roll back the fire_claim too."""
    from cron.runs_on import rows_for_this_host
    for jid in records:
        _jobs_lock_state.occ_rows.pop(jid, None)  # read before this write
    if _occurrence_mode() != "on":
        # A legacy writer can run before the first off/shadow scan. Its committed
        # fields now decide for this id, even if the shadow mirror later fails.
        if conn.execute("SELECT 1 FROM mirror_state WHERE k GLOB 'occ:*' LIMIT 1").fetchone():
            conn.executemany("DELETE FROM mirror_state WHERE k=?", [('occ:' + jid,) for jid in records])
        # Here, with last_run_at: a crash before the rows are written must not read as the end of the claimed run.
        conn.executemany("UPDATE occurrences SET lease_until=NULL WHERE job_id=? AND state IN ('claimed','running')",
                         [(jid,) for jid in records if "unclaimed" in (_jobs_lock_state.occ_notes or {}).get(jid, {})])
        return False
    if getattr(_jobs_lock_state, "occ_unavailable", False):
        conn.executemany("DELETE FROM mirror_state WHERE k=?", [('occ:' + jid,) for jid in records])
        return True
    local = {str(j['id']) for j in rows_for_this_host([j for j in records.values() if j])}
    for jid, job in records.items():
        if job is None or jid in local:
            _follow_slots(conn, jid, _slots_of(job), _jobs_lock_state.occ_notes.pop(jid, {}), job or {})
            if job is not None:
                conn.execute("INSERT OR IGNORE INTO mirror_state(k,v) VALUES (?,1)", ('occ:' + jid,))
                # Only after the matching occurrence is durable in this transaction.
                # A generation interrupted before apply still needs the field stamps.
                if NEXT_RUN_EXPR_KEY in job or "quota_hold_cron_expr" in job:
                    conn.execute("UPDATE job_runtime SET fields=json_remove(fields, '$.next_run_expr',"
                                 " '$.quota_hold_cron_expr') WHERE job_id=?", (jid,))
        if job is None or jid not in local:
            conn.execute("DELETE FROM mirror_state WHERE k=?", ('occ:' + jid,))
    return True


def _occurrence_records(jobs, rows, deletes):
    """``_write_occurrences`` for what one save changed: *rows* as committed, and every job somebody noted."""
    by_id = {str(j["id"]): j for j in jobs if isinstance(j, dict) and j.get("id")}
    noted = getattr(_jobs_lock_state, "occ_notes", None) or {}
    records: dict[str, Optional[dict[str, Any]]] = {jid: by_id[jid] for jid in noted if jid in by_id}
    records.update({jid: _rs.overlay_row(by_id[jid], row) for jid, row in rows.items() if jid in by_id})
    records.update(dict.fromkeys(deletes))
    return records


def _follow_slots(conn, jid: str, slots: _Slots, said: dict[str, Any], job: dict[str, Any]) -> None:
    now = _hermes_now().astimezone(UTC)
    rows = occurrence_store.open_for(conn, jid)
    move = occurrence_store.move
    finished = "finished" in said
    in_flight = [r for r in rows if r.state in _OCC_IN_FLIGHT]
    over = None  # the run that ended in this write
    for row in in_flight:
        if row.owner == slots.owner:
            continue
        if slots.refire_owed:
            to: occurrence_store.State = "interrupted"
        elif "unclaimed" not in said if finished else _occ_ran(row, job):
            to, over = "done", row.id
        else:  # released before it started, or its owner died
            to = "due" if row.due_at in slots.waiting([]) else "cancelled"
        move(conn, row.id, expect=row.state, to=to)
    repeats = _occ_interrupted(conn, jid, slots, rows, bool(in_flight), job)
    if slots.refire_owed:
        occurrence_store.stamp_interruption(conn, jid, job, slots.key)
    quota = _occ_instant(job.get("quota_hold_until"))
    if quota != slots.next_at:
        quota = None  # advance keeps the marker until completion, not on the next slot
    if not quota and not finished and slots.next_at and (job.get("schedule") or {}).get("kind") == "cron":
        # An edit releases the legacy marker in shadow. Keep the provider deadline
        # on the replacement row, even across the next process's bring-up.
        ran = _occ_instant(job.get("last_run_at")) or ""  # a run since the row was written ended the hold
        ends = _occ_instant(quota_hold.deadline_of(job))  # the row waits for its slot, which can be later
        quota = next((until for r in rows if r.hold_reason == "quota" and r.not_before and r.updated_at >= ran
                      and (until := min(r.not_before, ends or r.not_before)) > now.isoformat()
                      and (r.schedule_key != slots.key or r.due_at == slots.next_at)), None)
    if slots.owner and not any(r.owner == slots.owner for r in in_flight):
        slot, cause = said.get("claimed") or _occ_running_slot(job)
        taken = _occ_ensure(conn, jid, _occ_instant(slot) or now.isoformat(), cause, slots.key, rerun=True)
        assert taken is not None  # rerun=True
        move(conn, taken, expect="held", to="due")
        until = now + timedelta(seconds=FIRE_CLAIM_TTL_SECONDS)
        if not occurrence_store.claim(conn, taken, owner=slots.owner, lease_until=until.isoformat()):
            raise occurrence_store.ClaimLost(jid)
        if said.get("execution_id"):
            conn.execute("UPDATE occurrences SET execution_id=? WHERE id=?", (said["execution_id"], taken))
    ended = said.get("ended") or (("missed" if in_flight or "unclaimed" in said else "done") if finished else "cancelled")
    slot, cause = said.get("unclaimed") or (None, "manual")
    alone = (_occ_instant(slot) or now.isoformat()) if "unclaimed" in said else None  # until a row takes it
    rows = occurrence_store.open_for(conn, jid)
    waiting = slots.waiting(rows)
    for row in rows:
        if row.state in _OCC_WAITING and row.due_at not in waiting:
            # A slot still ahead was not missed, and no run used it up: it was only moved.
            passed = row.due_at <= now.isoformat() or said.get("ended") == "done"
            if row.due_at == alone:
                to, over, alone = "done", row.id, None
            else:
                to = ended if passed else "cancelled"
            move(conn, row.id, expect=row.state, to=to)
    if alone:  # no slot, or ahead of the job's slot: a run of its own; else its slot has no waiting row
        extra = _occ_ensure(conn, jid, alone, cause if slot else "manual", slots.key, rerun=True)
        assert extra is not None  # rerun=True
        move(conn, extra, expect="due", to="done")
        over = extra
    for at in waiting:
        cause, retry_of = "schedule", None
        if at == slots.next_at and slots.cause != "schedule":
            cause, retry_of = slots.cause, over if slots.cause == "retry" else None
            if repeats and cause == "manual":
                cause, retry_of = "replay" if (job.get("schedule") or {}).get("kind") == "once" else "requeue", repeats
        taken = _occ_ensure(conn, jid, at, cause, slots.key, retry_of=retry_of, rekey=slots.key_stamped and at == slots.next_at,
                            rerun=finished and not said["finished"])
        if taken and at == slots.next_at:
            if quota:
                occurrence_store.set_hold(conn, taken, "quota", max(quota, at))
            elif cause == "retry":
                occurrence_store.set_hold(conn, taken, "unreachable", at)
            else:
                occurrence_store.end_quota_hold(conn, taken)
        if taken and at == slots.next_at and cause != "schedule":
            conn.execute("UPDATE occurrences SET prompt=? WHERE id=? AND prompt IS NOT ?",
                         (slots.prompt, taken, slots.prompt))


def _occ_ran(row: occurrence_store.Occurrence, job: dict[str, Any]) -> bool:
    """The job's fields hold the end of the run that claimed *row*: its scheduler died before the row said so. Only
    the end of a run sets ``last_run_at``. A claim is as old as its lease, by the clock ``last_run_at`` is from;
    a run that held no claim takes the lease off (``_commit_occurrences``)."""
    ran, lease = _parse_aware(job.get("last_run_at") or ""), _parse_aware(row.lease_until or "")
    return bool(ran and lease and ran >= lease - timedelta(seconds=FIRE_CLAIM_TTL_SECONDS))


def _occ_interrupted(conn, jid: str, slots: _Slots, rows: list[occurrence_store.Occurrence],
                     was_in_flight: bool, job: dict[str, Any]) -> Optional[str]:
    """Keep a killed run's row ``interrupted`` while its re-fire is owed. Returns the row a re-fire now repeats."""
    cut = [r.id for r in rows if r.state == "interrupted"]
    if not slots.refire_owed:
        for occ_id in cut:
            occurrence_store.move(conn, occ_id, expect="interrupted", to="done")
        return cut[-1] if cut else None
    # request_restart_requeue comes after the killed run was recorded; a replay marker takes a run that was not. A row
    # closed before the job's last run is an older run's: the killed one had no row (json mode, or a lost write). So is
    # every row while the claim stands: recording a run ends its claim, and the watchdog asks without recording.
    if not cut and not was_in_flight and not slots.owner and not job.get("replay_pending"):
        last = conn.execute("SELECT id FROM occurrences WHERE job_id=? AND state='done' AND updated_at>=?"
                            " ORDER BY updated_at DESC LIMIT 1",
                            (jid, _occ_instant(job.get("last_run_at")) or "")).fetchone()
        if last is not None:
            occurrence_store.move(conn, last[0], expect="done", to="interrupted")
    return None


def _occ_running_slot(job: dict[str, Any]) -> tuple[Any, occurrence_store.Cause]:
    """The slot of a claim taken before the rows were kept."""
    claim = job["fire_claim"]
    if extra_fire.is_extra(job):
        return claim.get("at"), "manual"
    if (job.get("schedule") or {}).get("kind") == "once":
        return job.get("next_run_at") or claim.get("at"), "schedule"
    stamp = job.get("last_dispatch") or {}
    dispatched, ran = _parse_aware(stamp.get("dispatched_at") or ""), _parse_aware(job.get("last_run_at") or "")
    if dispatched and ran and ran >= dispatched:  # that dispatch has run; a provider's claim leaves no stamp
        return claim.get("at"), "schedule"
    return stamp.get("scheduled_at") or claim.get("at"), "schedule"


def _occ_ensure(conn, jid: str, at: str, cause: occurrence_store.Cause, key: str, *, retry_of: Optional[str] = None,
                rekey: bool = False, rerun: bool = False) -> Optional[str]:
    """The id of a waiting row at *at*, made when there is none. *rekey*: *key* also goes on a row that is there.
    None: the slot's row is in flight or over, and nothing says it runs again (*rerun*)."""
    here = [row for row in occurrence_store.open_for(conn, jid) if row.due_at == at]
    for row in here:
        if row.state in _OCC_WAITING:
            if retry_of and row.retry_of != retry_of:
                # Stagger can land exactly on the natural slot. It is one fire,
                # but its row must name the interrupted attempt it repeats.
                occurrence_store.move(conn, row.id, expect=row.state, to="cancelled")
                continue
            if rekey and row.schedule_key != key and row.cause == "schedule":
                conn.execute("UPDATE occurrences SET schedule_key=? WHERE id=?", (key, row.id))
            return row.id
    if here and not rerun and not retry_of:  # a one-shot's next_run_at stays on the slot, or the run-now, that is running
        return None
    if cause == "manual" and rerun:  # a restart re-fire: the tick's advance gave its slot up before this claim
        left = conn.execute("SELECT id FROM occurrences WHERE job_id=? AND due_at=? AND cause<>'schedule'"
                            " AND state='missed'", (jid, at)).fetchone()
        if left is not None:
            occurrence_store.move(conn, left[0], expect="missed", to="due")
            return left[0]
    try:
        return occurrence_store.plan(conn, jid, at, cause, schedule_key=key, retry_of=retry_of).id
    except sqlite3.IntegrityError:
        occ_id, state = _occ_slot_row(conn, jid, at)
        if occ_id is None:
            raise  # refused for another reason than the slot's one row
    if state in ("missed", "cancelled"):  # the job is back on a slot it had left
        conn.execute("UPDATE occurrences SET state='due', schedule_key=?, updated_at=? WHERE id=?",
                     (key, datetime.now(UTC).isoformat(), occ_id))
        return occ_id
    if not rerun and occurrence_store.slot_kept(conn, jid, at):
        return None
    return occurrence_store.plan(conn, jid, at, "retry", schedule_key=key, retry_of=occ_id).id


def _occ_slot_row(conn, jid: str, at: str) -> tuple[Optional[str], Optional[str]]:
    return conn.execute("SELECT id, state FROM occurrences WHERE job_id=? AND due_at=? AND cause='schedule'",
                        (jid, at)).fetchone() or (None, None)


def _occurrence_mismatches(conn, jid: str, slots: _Slots, job: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    """``(field, by the fields, by the rows)`` where the two disagree; read back, not taken from the write.

    Not a disagreement: an expression edit drops the fields' quota hold and the row keeps the provider's deadline
    (``_follow_slots``). Such a row is ``held`` for ``quota`` with ``not_before`` past ``due_at``."""
    rows = occurrence_store.open_for(conn, jid)
    waiting = [r for r in rows if r.state in _OCC_WAITING]
    others = [r for r in rows if r.state not in _OCC_WAITING]
    # A one-shot keeps its slot in next_run_at while it runs, and a slot that ran early comes up once more for the
    # executions ledger to drop: the slot's own row says so already.
    old = [at for at in slots.waiting(rows) if any(r.due_at == at for r in waiting)
           or not (any(r.due_at == at for r in others) or _occ_slot_row(conn, jid, at)[1] == "done")]
    ran = _occ_instant(job.get("last_run_at")) or ""
    kept = {r.id for r in waiting if r.hold_reason == "quota" and r.due_at == slots.next_at and r.updated_at >= ran
            and not job.get("quota_hold_until")}
    pairs = [
        ("open", old, sorted(r.due_at for r in waiting)),
        ("next_run_at", min([*old, *(r.due_at for r in others)], default=None),
         min((r.due_at if r.id in kept else r.not_before or r.due_at for r in rows), default=None)),
        ("fire_claim", [slots.owner] if slots.owner else [], [r.owner for r in others if r.state in _OCC_IN_FLIGHT]),
    ]
    if not slots.refire_owed:  # the other way round is a run killed before the rows were kept
        pairs.append(("refire_owed", 0, sum(r.state == "interrupted" for r in others)))
    for row in waiting:
        if row.due_at == slots.next_at and row.due_at != slots.pending:
            if row.cause == "schedule" and slots.key_stamped:
                pairs.append(("next_run_expr", slots.key, row.schedule_key))
            pairs.append(("manual_run_prompt", bool(slots.prompt), bool(row.prompt)))  # its text stays out of the log
    return [pair for pair in pairs if pair[1] != pair[2]]


def deciding_rows(jid: str) -> list[occurrence_store.Occurrence]:
    """The open rows of a job in ``on``; ``[]`` when the fields decide. Never raises. Inside a jobs-lock section, what
    its ``_read_slots`` read; else one short look at the database."""
    if (rows := (getattr(_jobs_lock_state, "occ_rows", None) or {}).get(jid)) is not None:
        return rows
    if getattr(_jobs_lock_state, "occ_unavailable", False) or _occurrence_mode() != "on":
        return []
    try:
        with _rs.connect(_current_cron_store().cron_dir, create=False, busy_timeout_s=_OCC_SCAN_BUSY_S) as conn:
            if conn is None or not conn.execute("SELECT 1 FROM mirror_state WHERE k=?", (f"occ:{jid}",)).fetchone():
                return []
            return occurrence_store.open_for(conn, jid)
    except Exception as exc:  # health: allow BLE001 -- as in _write_occurrences
        _occ_failed(exc)
        return []


def _read_slots(local, enabled, *, named=None, scan=False):
    """Bring *local* in step with the rows that decide (``occurrence_store.reconcile``). A *scan* waits
    ``_OCC_SCAN_BUSY_S`` for a locked database and goes on by the fields when it cannot write (locked, full, R4); an
    edit or a claim waits as long as its own write would, and raises as that write does."""
    if not local or not _split_store() or (not enabled and not _runtime_db_path().exists()):
        return {}
    try:
        if not enabled:
            with _rs.connect(_current_cron_store().cron_dir, create=False) as conn:
                if not conn or not conn.execute("SELECT 1 FROM mirror_state WHERE k GLOB 'occ:*' LIMIT 1").fetchone():
                    return {}
        with _runtime_txn(busy_timeout_s=_OCC_SCAN_BUSY_S if enabled and scan else None) as conn:
            found = occurrence_store.reconcile(conn, local, enabled=enabled, named=named)
        for job in local:
            if str(job['id']) in found.changed:
                merged = _rs.overlay_row(job, found.changed[str(job['id'])])
                job.clear()
                job.update(merged)
        _jobs_lock_state.occ_rows.update(found.rows)
        _log_mismatches(found.behind)
        if found.lost:
            logger.warning("cron_occurrences: %d job(s) had no row for the slot they wait for; made again from the job"
                           " fields: %s%s", len(found.lost), ", ".join(found.lost[:10]), ", ..." * (len(found.lost) > 10))
        return found.decisions
    except (sqlite3.Error, occurrence_store.LedgerUnavailable, OSError, CronLockDegraded) as exc:
        if not enabled and isinstance(exc, (sqlite3.Error, occurrence_store.LedgerUnavailable)):
            raise occurrence_store.LedgerUnavailable(str(exc)) from exc
        busy = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if not enabled or not scan and (busy or isinstance(exc, (OSError, CronLockDegraded))):
            raise  # the write this read belongs to meets the same: do not wait for a lock twice
        _jobs_lock_state.occ_unavailable = True
        _occ_failed(exc)
        return {}


def _bring_up_occurrences(jobs: list[dict[str, Any]], named_rows_only: bool) -> None:
    """Once per process and store, and again after ``off``: the rows of every job, for a switch just turned on or a
    crash between a field's commit and its row's."""
    store = str(_runtime_db_path())
    try:
        if not _occurrences_on():
            _occ_brought_up.discard(store)
            return
        if store in _occ_brought_up or not _split_store():
            return
        _occ_brought_up.add(store)  # before the write: a store that refuses rows must not cost every scan a try
        records: dict[str, Optional[dict[str, Any]]] = {
            str(j["id"]): j for j in jobs if j.get("id")}  # the scan gives the others an id, and its save their rows
        with _rs.connect(_current_cron_store().cron_dir, create=False, busy_timeout_s=_OCC_BUSY_S) as conn:
            for (jid,) in conn.execute("SELECT DISTINCT job_id FROM occurrences WHERE state IN"
                                       " ('due','claimed','running','held','interrupted')").fetchall() if conn else ():
                records.setdefault(jid, None)
    except Exception as exc:  # health: allow BLE001 -- as in _write_occurrences
        _occ_failed(exc)
        return
    _write_occurrences(records, named_rows_only=named_rows_only)


def prune_occurrences() -> None:
    """Drop old closed rows, at most hourly per store. The tick calls it once its jobs are dispatched."""
    store = str(_runtime_db_path())
    try:
        if time.monotonic() - _occ_pruned_at.get(store, -_OCC_PRUNE_INTERVAL_S) < _OCC_PRUNE_INTERVAL_S:
            return
        # Not in json mode: the rows a fold kept are all there is until the switch goes back.
        if not _occurrences_on() or not _rs.enabled() or not _runtime_db_path().exists() or not _runtime_write_allowed():
            return
        _occ_pruned_at[store] = time.monotonic()
        with _occurrence_txn() as conn:
            occurrence_store.prune(conn, keep_per_job=_OCC_KEEP_CLOSED)
    except Exception as exc:  # health: allow BLE001 -- as in _write_occurrences
        _occ_failed(exc)


def _flush_after_save(scope: _SingleJobScope) -> None:
    """The scope's deferred save has persisted: append the journal records it describes."""
    for call in scope.after_save:
        call()


def _fast_job_view(job_id: Any) -> tuple[bool, Optional[dict[str, Any]]]:
    """``(usable, record)``: the cached definition + its committed row, with no ``_jobs_lock``
    needed (the definition cache has its own lock; the row is one SQLite read). ``usable`` is
    False when only the full ``load_jobs()`` path can answer (repair, pending generation, a
    row-less job whose runtime still sits in jobs.json).

    Prism d580516d5fa5: without ``_jobs_lock`` an export (``retire=True``) can fold the row into
    jobs.json and delete it between the definition read and the row read; the stale
    ``file_runtime`` would then hand out a record without its claim. jobs.json is replaced by
    rename on every write, so an unchanged stamp across both reads proves the pair is one
    generation; a changed one falls back to the locked path."""
    jobs_file = _current_cron_store().jobs_file
    stamp = _jobs_file_stamp(jobs_file)  # BEFORE the definition read (fail-safe on a race)
    usable, definition, file_runtime = _cached_definition(job_id)
    if not usable:
        return False, None
    if definition is None:
        return True, None
    row = _read_one_row(job_id)
    if stamp is None or _jobs_file_stamp(jobs_file) != stamp:
        return False, None
    if row is None and file_runtime:
        return False, None
    _rs.apply_runtime(definition, row or {})
    _normalize_repeat_completed(definition)
    return True, definition


def _locked_job_view(job_id: Any) -> Optional[dict[str, Any]]:
    """One merged record (caller holds ``_jobs_lock``): the cached definition + its row in sqlite
    mode (same view the ``_with_job`` writers use), else a full ``load_jobs()`` scan."""
    if _fast_split():
        usable, view = _fast_job_view(job_id)
        if usable:
            return view
    return next((item for item in load_jobs() if item.get("id") == job_id), None)


def _guard_against_test_write_to_live_store(jobs_file: Path) -> None:
    """Refuse a TEST-context cron write that targets a NON-TEMP (real) store.

    A test/e2e harness that imports ``cron.jobs`` while ``HERMES_HOME`` points at
    the real ``~/.hermes`` (a real-agent blackbox session, or a kanban worker
    booted from a worktree that shares the live home, running the cron test suite
    OUTSIDE pytest's hermetic conftest) would write its fixture jobs
    (``name=brief``/``claim job``/``paused job``, one-word prompts) straight into
    the LIVE ``cron/jobs.json`` — re-arming cron-config-lint and paging
    cron-health (2026-07-15 incident; recurred after the import-freeze fix
    because the harness runs with the live home, not a stale snapshot).

    Discriminator: a correctly-isolated test ALWAYS writes under the system temp
    dir (pytest's ``tmp_path`` lives under ``tempfile.gettempdir()`` — ``/tmp``,
    ``/var/folders``, ``/private/tmp``). The leak writes to a NON-temp home. So
    we fire ONLY when ``PYTEST_CURRENT_TEST`` is set (a genuine test context),
    no explicit ``use_cron_store()`` override is active, AND the target is NOT
    under the system temp dir. This is env-independent (unlike a ``Path.home()``
    check, which well-behaved tests legitimately monkeypatch to a tmp home), so
    it never false-fires on an isolated test while still catching the real leak.
    """
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if _cron_store_override.get() is not None:
        return  # an explicit use_cron_store() scope is a deliberate target
    try:
        target = jobs_file.resolve()
        tmp_root = Path(tempfile.gettempdir()).resolve()
        try:
            target.relative_to(tmp_root)
            return  # under the system temp dir → a correctly-isolated test
        except ValueError:
            pass
        raise RuntimeError(
            f"Refusing to write the cron store to a NON-TEMP home ({jobs_file}) "
            f"from a pytest context ({os.environ.get('PYTEST_CURRENT_TEST')}). "
            "This is a test/e2e harness bypassing HERMES_HOME isolation — "
            "redirect HERMES_HOME to a tmp_path (pytest's autouse hermetic "
            "fixture) or wrap the write in use_cron_store(tmp_home)."
        )
    except RuntimeError:
        raise
    except Exception:
        # Temp-dir discovery is best-effort; never block a legitimate write.
        return


def _peek_jobs_unlocked() -> Optional[list[dict[str, Any]]]:
    """Repair-free read under ``_jobs_lock()``: ``[]`` if missing, ``None`` if corrupt (never
    shrink-merge against an unknown baseline). Never saves — that would recurse."""
    jobs_file = _current_cron_store().jobs_file
    if not jobs_file.exists():
        return []
    try:
        data, _ = _parse_jobs_file(jobs_file)
    except Exception:
        return None
    if isinstance(data, dict):
        jobs = data.get("jobs", [])
        return jobs if isinstance(jobs, list) else None
    return data if isinstance(data, list) else None


def _jobs_file_stamp(jobs_file: Path) -> Optional[tuple[int, int, int]]:
    """Shrink-merge fast-path stamp ``(mtime_ns, size, ino)``; ``None`` if unstatable. ``st_ino`` is
    included because every writer uses mkstemp+rename, so a same-size write in one mtime quantum
    can't false-match."""
    try:
        st = jobs_file.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _record_load_stamp(stamp: Optional[tuple[int, int, int]]) -> None:
    """Remember jobs.json's stamp for the enclosing _jobs_lock() section (no-op outside one) so the
    save path can skip the shrink-merge when disk provably hasn't changed. Capture it BEFORE
    reading: a mid-read sibling then mismatches (fail-safe); stamping after would certify an
    unseen write.

    Stamping after the read would let that sibling's write be certified as "seen" without being in the
    loaded payload, wrongly suppressing the recovery. See #80703.
    """
    if getattr(_jobs_lock_state, "depth", 0):
        _jobs_lock_state.load_stamp = stamp


def _unmerged_disk_jobs(
    jobs: list[dict[str, Any]], removed_ids: Optional[Collection[str]]
) -> list[dict[str, Any]]:
    """On-disk jobs missing from *jobs* and not intentionally removed. Stamp match => nothing
    landed, return without parsing; unreadable store => raise RuntimeError (fail closed: writing
    over an unknown baseline would silently drop every job in it)."""
    stamp = getattr(_jobs_lock_state, "load_stamp", None)
    if stamp is not None and _jobs_file_stamp(_current_cron_store().jobs_file) == stamp:
        return []
    disk_jobs = _peek_jobs_unlocked()
    if disk_jobs is None:
        raise RuntimeError(
            f"Cron database corrupted; refusing to overwrite {_current_cron_store().jobs_file}")
    seen = {str(j["id"]) for j in jobs if isinstance(j, dict) and j.get("id")}
    seen |= {str(i) for i in (removed_ids or ()) if i}
    recovered: list[dict[str, Any]] = []
    for disk_job in disk_jobs:
        if not isinstance(disk_job, dict) or not disk_job.get("id"):
            continue
        disk_id = str(disk_job["id"])
        if disk_id not in seen:
            recovered.append(disk_job)
            seen.add(disk_id)
    return recovered


def _record_load_baseline(jobs: Optional[list[dict[str, Any]]]) -> None:
    """Snapshot what this critical section READ, keyed by job id.

    The stamp above answers "did disk move?"; this answers the follow-up
    the save path actually needs — "which fields did *we* change?". Without
    it, a save is a whole-file read-modify-write from an in-memory copy:
    every field of every job in the payload overwrites disk, so a stale
    writer silently reverts a sibling's run-state update (``last_run_at``,
    ``last_status``, ``state``) even though neither writer touched the same
    field. That is the instance-3 shape: a one-shot ran, ``mark_job_run``
    wrote ``last_run_at``, and a concurrent editor holding a pre-run
    snapshot wrote it straight back to ``None``.

    Stored as a deep copy because every caller mutates the list ``load_jobs``
    handed back, in place. No-op outside a critical section (an unlocked
    load has no save to reconcile against).
    """
    if not getattr(_jobs_lock_state, "depth", 0):
        return
    if jobs is None:
        _jobs_lock_state.load_baseline = None
        return
    _jobs_lock_state.load_baseline = _baseline_of(jobs)


def _baseline_of(jobs: list[Any]) -> dict[str, dict[str, Any]]:
    """``{id: record}`` deep copies, or shallow ones inside ``_shallow_baseline``."""
    shallow = getattr(_jobs_lock_state, "shallow_baseline", False)
    return {str(j["id"]): (_shallow_record(j) if shallow else copy.deepcopy(j))
            for j in jobs if isinstance(j, dict) and j.get("id")}


def _shallow_record(job: dict[str, Any]) -> dict[str, Any]:
    # ``repeat`` is the one nested value the save path writes IN PLACE (rs.apply_runtime /
    # _normalize_repeat_completed set ``completed`` on it); every other key is replaced, never edited.
    out = dict(job)
    if isinstance(out.get("repeat"), dict):
        out["repeat"] = dict(out["repeat"])
    return out


@contextlib.contextmanager
def _shallow_baseline():
    """t_14b3fa1d: a load -> save section whose loaded records are never handed to arbitrary code
    (``_with_job_runtime``'s full-save branches: they only swap list entries for new records) keeps
    a shallow baseline instead of deep-copying the whole registry under the GIL on every cron fire.
    Outermost ``_jobs_lock`` section only; an enclosing section keeps deep copies."""
    prior = getattr(_jobs_lock_state, "shallow_baseline", False)
    _jobs_lock_state.shallow_baseline = getattr(_jobs_lock_state, "depth", 0) == 1
    try:
        yield
    finally:
        _jobs_lock_state.shallow_baseline = prior


def _reconcile_job_fields(
    payload_job: dict[str, Any],
    disk_job: dict[str, Any],
    baseline_job: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """Three-way merge ONE job record: baseline -> (ours, disk).

    Returns the record to persist. A field we did not change since the
    baseline yields to disk (the sibling wrote it); a field we did change
    wins. A field we deleted stays deleted; a field only disk added is
    adopted. When both sides changed the same field there is no ordering
    information available, so ours wins (last-writer-wins) — the case is
    logged so a genuinely contended field is visible rather than silent.

    Without a baseline we cannot tell "unchanged" from "deliberately reset",
    so the payload is returned untouched (pre-existing behaviour).
    """
    if baseline_job is None:
        return payload_job

    merged = dict(payload_job)
    conflicts: list[str] = []
    for key in set(disk_job) | set(baseline_job):
        in_payload = key in payload_job
        base_val = baseline_job.get(key)
        if key == "repeat" and all(isinstance(v, dict) for v in (
                payload_job.get(key), disk_job.get(key), base_val)):
            # Prism 60d10bb9ae09: ``repeat`` mixes a definition key (``times``) with a runtime
            # counter (``completed``, a row field). Merge per sub-key, so editing the limit keeps
            # a sibling's concurrent completion instead of reverting it with our stale copy.
            merged[key] = _reconcile_job_fields(payload_job[key], disk_job[key], base_val)
            continue
        ours_changed = (
            (key in baseline_job) != in_payload
            or (in_payload and payload_job[key] != base_val)
        )
        if ours_changed:
            if key in disk_job and disk_job[key] != base_val:
                conflicts.append(key)
            continue
        # We left this field alone since the baseline — defer to disk.
        if key in disk_job:
            merged[key] = disk_job[key]
        else:
            merged.pop(key, None)

    if conflicts:
        logger.warning(
            "Cron job %s: concurrent edits to the same field(s) %s — keeping "
            "this writer's values (no ordering information available)",
            payload_job.get("id"),
            sorted(conflicts),
        )
    return merged


def _merge_unexpected_disk_jobs(
    jobs: list[dict[str, Any]], *, removed_ids: Optional[Collection[str]] = None,
) -> list[dict[str, Any]]:
    """Return *jobs* reconciled against on-disk state (#80624).

    Two distinct losses are repaired here, both caused by a save being a
    whole-file read-modify-write from a possibly-stale in-memory copy:

    * **Vanished jobs** — an id present on disk but absent from the payload
      is a concurrent create, and is merged back.
    * **Reverted fields** — an id present in BOTH is reconciled field by
      field against this section's load baseline, so a field this writer
      never touched keeps the sibling's value instead of being overwritten
      with our stale copy. This is the run-state loss (``last_run_at``,
      ``last_status``, ``state`` reverting to their pre-run values).

    Under ``_jobs_lock()``'s degraded flock-timeout path (#60703), two
    processes can both believe they own the store. A writer that loaded an
    older snapshot then calls ``save_jobs`` and would otherwise clobber
    concurrent work (the filed ``no_agent`` watchdog pattern: CLI/tool
    create succeeds, then a gateway tick/remove rewrites ``jobs.json``
    empty or without the new id).

    Intentional deletes pass ``removed_ids`` and are never resurrected. The
    caller's list is never mutated — a new list is returned when anything
    was recovered or reconciled. An unreadable store raises RuntimeError
    (fail closed: writing over an unknown baseline would silently drop every
    job in it).

    Fast path: when the enclosing critical section recorded a load stamp
    and the file's ``(mtime_ns, size, ino)`` still matches, nothing can have
    changed underneath us, so the read+parse is skipped entirely — one
    ``stat()`` on the healthy no-race save.
    """
    stamp = getattr(_jobs_lock_state, "load_stamp", None)
    if stamp is not None and _jobs_file_stamp(_current_cron_store().jobs_file) == stamp:
        return jobs

    disk_jobs = _peek_jobs_unlocked()
    if disk_jobs is None:
        raise RuntimeError(
            f"Cron database corrupted; refusing to overwrite {_current_cron_store().jobs_file}")

    baseline = getattr(_jobs_lock_state, "load_baseline", None)
    disk_by_id: dict[str, dict[str, Any]] = {}
    for disk_job in disk_jobs:
        if isinstance(disk_job, dict) and disk_job.get("id"):
            disk_by_id[str(disk_job["id"])] = disk_job

    intended_remove = {str(i) for i in (removed_ids or ()) if i}

    # Pass 1: by-id field reconciliation for jobs present on both sides.
    reconciled: list[dict[str, Any]] = []
    reconciled_ids: list[str] = []
    new_ids: set[str] = set()
    changed = False
    # t_0cae2938: an id this section LOADED that is gone from disk now, and whose last journal
    # event is `removed`, was removed through the API by a sibling after our load. Writing our
    # stale copy back would resurrect it with no `created` event (Studio 10-26: ffe40c023e7f was
    # journaled removed at 04:12, back on disk and firing at 06:39).
    vanished = [str(j["id"]) for j in jobs
                if isinstance(j, dict) and j.get("id") and str(j["id"]) not in disk_by_id
                and baseline is not None and str(j["id"]) in baseline
                and str(j["id"]) not in intended_remove]
    sibling_removed: set[str] = set()
    if vanished:
        from cron.lifecycle_journal import last_removed
        sibling_removed = last_removed(vanished)
    for job in jobs:
        if not isinstance(job, dict) or not job.get("id"):
            reconciled.append(job)
            continue
        jid = str(job["id"])
        if jid in sibling_removed:
            changed = True
            logger.warning(
                "Cron job %s was removed through the API after this writer's load; not "
                "writing the stale copy back (t_0cae2938)", jid)
            continue
        new_ids.add(jid)
        disk_job = disk_by_id.get(jid)
        if disk_job is None or baseline is None:
            reconciled.append(job)
            continue
        merged = _reconcile_job_fields(job, disk_job, baseline.get(jid))
        if merged != job:
            changed = True
            reconciled_ids.append(jid)
        reconciled.append(merged)

    if reconciled_ids:
        logger.warning(
            "Reconciled %d cron job record(s) against a concurrent writer's "
            "on-disk state; fields this writer did not modify kept the "
            "sibling's values instead of being reverted (#80624): %s",
            len(reconciled_ids),
            reconciled_ids,
        )

    # Pass 2: resurrect ids that exist on disk but not in the payload.
    recovered: list[dict[str, Any]] = []
    for disk_id, disk_job in disk_by_id.items():
        if disk_id in new_ids or disk_id in intended_remove:
            continue
        recovered.append(disk_job)
        new_ids.add(disk_id)

    if recovered:
        logger.warning(
            "Preserved %d cron job(s) present on disk but missing from the "
            "in-memory save payload (concurrent create under degraded lock "
            "or stale writer) (#80624): %s",
            len(recovered),
            [j.get("id") for j in recovered],
        )
        return reconciled + recovered
    if changed:
        return reconciled
    return jobs


def _unlink_quiet(path: Optional[str]) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _stage_jobs_payload(jobs_file: Path, jobs: list[dict[str, Any]],
                        runtime_gen: Optional[str] = None,
                        overlay: Optional[Callable[[list[Any]], list[Any]]] = None,
                        mirror_mark: Optional[tuple[float, float]] = None,
                        definitions_only: bool = False) -> str:
    """Serialize the store payload to a fsynced temp file beside the resolved *jobs_file*; return
    its path.
    ``runtime_gen`` (sqlite mode) names the pending runtime generation this definitions write
    pairs with (see ``cron.runtime_state.stage_pending``); ``overlay`` (sqlite mode) turns the
    merged definitions into the mirror's merged view just before serialization; ``mirror_mark``
    ``(epoch, seq)`` is embedded FIRST so ``_file_mirror_mark`` reads it from a short prefix.
    ``definitions_only`` (t_3c8fa4d6): no ``updated_at`` (a FILE_RUNTIME_KEY), so equal definitions
    serialize to equal bytes."""
    if overlay is not None:
        jobs = overlay(jobs)
    payload: dict[str, Any] = {}
    if mirror_mark is not None:
        payload[_rs.MIRROR_EPOCH_KEY], payload[_rs.MIRROR_SEQ_KEY] = mirror_mark
    if jobs_file == _runtime_mirror_file() and _record_mode() != "0":
        payload["_overrides"] = _record_mode()
    payload["jobs"] = jobs
    if not definitions_only:
        payload["updated_at"] = _hermes_now().isoformat()
    if runtime_gen:
        payload["runtime_gen"] = runtime_gen
    fd, tmp_path = mkstemp_beside(jobs_file, suffix=".tmp", prefix=".jobs_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            try:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            except UnicodeEncodeError:  # a lone surrogate in one job's text
                if _record_mode() == "0" and _stored_records("0") is None:
                    raise
                f.seek(0)  # records are shown or folded by writing the file: one job must not stop that for all
                f.truncate()
                json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        _unlink_quiet(tmp_path)
        raise
    return tmp_path


_SAVE_JOBS_MERGE_ATTEMPTS = 5


def _save_jobs_unlocked(
    jobs: list[dict[str, Any]], *, removed_ids: Optional[Collection[str]] = None,
    replace: bool = False, runtime_gen: Optional[str] = None,
    overlay: Optional[Callable[[list[Any]], list[Any]]] = None,
    mirror_mark: Optional[tuple[float, float]] = None, mirror_only: bool = False,
    definitions_only: bool = False, over: Optional[tuple[Any]] = None,
) -> bool:
    """Save all jobs; caller must hold _jobs_lock(). ``removed_ids`` = intentional deletes;
    ``replace=True`` skips the shrink-merge guard and the corrupt-store refusal (wholesale
    rewrite for tests, disaster recovery and load_jobs' auto-repair of unmergeable shapes).
    The rename goes through ``_publish_jobs_json`` (sibling generation recovery in sqlite mode).
    ``mirror_only`` (the coalesced mirror flush): skip the rename when the file already carries a
    newer ``mirror_mark``; returns False then, True when the file was replaced. ``over`` holds the
    ``_jobs_file_stamp`` (None: no file) of the only file this save may replace; over another: False."""
    jobs_file = _current_cron_store().jobs_file
    _guard_against_test_write_to_live_store(jobs_file)
    ensure_dirs()
    # Owner snapshot BEFORE replace so a root writer can hand the file back to the gateway user.
    _stat_before = None
    for probe in (jobs_file, jobs_file.parent):
        with contextlib.suppress(OSError):
            _stat_before = os.stat(probe)
            break

    # Shrink-merge loop: merge, stage, re-peek, repeat; the last attempt writes without a re-peek.
    tmp_path = None
    try:
        for attempt in range(_SAVE_JOBS_MERGE_ATTEMPTS + 1):
            if not replace:
                jobs = _merge_unexpected_disk_jobs(jobs, removed_ids=removed_ids)
            tmp_path = _stage_jobs_payload(jobs_file, jobs, runtime_gen, overlay, mirror_mark,
                                           definitions_only)
            # Verify-after-stage: a sibling landing during serialization forces another merge round.
            if (
                not replace
                and over is None
                and attempt < _SAVE_JOBS_MERGE_ATTEMPTS
                and _unmerged_disk_jobs(jobs, removed_ids)
            ):
                _unlink_quiet(tmp_path)
                tmp_path = None
                continue
            # fsync the directory the rename actually landed in (atomic_replace resolves symlinks).
            replaced = _publish_jobs_json(tmp_path, jobs_file, own_gen=runtime_gen,
                                          newer_than=mirror_mark if mirror_only else None, over=over)
            if replaced is None:
                return False  # a newer mirror, or not the file of *over*; _publish_jobs_json dropped tmp
            tmp_path = None
            fsync_directory(replaced.parent)
            _secure_file(replaced)
            _preserve_file_ownership(replaced, _stat_before)
            # Invalidate (never refresh) the stamp: a refresh would let a nested save certify disk
            # against an OUTER caller's stale payload. Later saves take the full merge (fail-safe).
            _record_load_stamp(None)
            store_health.note_writable(jobs_file.parent)
            return True
    except BaseException:
        _unlink_quiet(tmp_path)
        raise


def _save_split_unlocked(
    jobs: list[dict[str, Any]], *, removed_ids: Optional[Collection[str]] = None,
    replace: bool = False, prune_runtime: bool = False,
    file_plan=None, records: Optional[dict[str, Any]] = None,
) -> None:
    """sqlite-mode save (caller holds ``_jobs_lock``): runtime fields -> one row per CHANGED job;
    jobs.json -> rewritten only when a definition changed (or ids were added/removed/reordered),
    and then as the MERGED view (definitions + the rows as committed), which also resets the
    mirror's coalescing window. A tick that only stamped ``pending_slot``/``last_dispatch``
    therefore writes rows and leaves the file to the coalesced mirror flush.

    Changed rows are three-way merged per key (load baseline -> ours, disk) inside the IMMEDIATE
    transaction, as ``_reconcile_job_fields`` does for the file; a ``replace`` save is
    authoritative and skips that. A save that changes BOTH halves is a two-phase commit: rows
    staged under a generation id, jobs.json renamed carrying that id, then rows applied;
    ``_recover_pending_runtime`` rolls a crash forward or back on next load."""
    # A sibling that crashed after its rename left a generation the file names: roll it forward
    # BEFORE we replace the file (a write without its runtime_gen would orphan it).
    _recover_pending_now()
    baseline = getattr(_jobs_lock_state, "load_baseline", None)
    stamp = getattr(_jobs_lock_state, "load_stamp", None)
    defs: list[dict[str, Any]] = []
    runtime_rows: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not isinstance(job, dict):
            defs.append(job)
            continue
        definition, runtime = _rs.split_job(job)
        defs.append(definition)
        if job.get("id"):
            runtime_rows[str(job["id"])] = runtime
    base_defs: Optional[dict[str, dict[str, Any]]] = None
    base_runtime: Optional[dict[str, dict[str, Any]]] = None
    if baseline is not None:
        base_defs, base_runtime = {}, {}
        for jid, record in baseline.items():
            base_defs[jid], base_runtime[jid] = _rs.split_job(record)
    defs_unchanged = (
        not replace and not removed_ids and base_defs is not None and stamp is not None
        and _jobs_file_stamp(_current_cron_store().jobs_file) == stamp
        and [str(d.get("id")) for d in defs if isinstance(d, dict)] == list(base_defs)
        and all(base_defs.get(str(d.get("id"))) == d for d in defs if isinstance(d, dict))
    )
    if file_plan is not None:
        defs, defs_unchanged = file_plan.file_defs, not file_plan.file_changed
        base_defs = None
    if replace:
        changed = dict(runtime_rows)  # wholesale: the supplied runtime is authoritative
    else:
        changed = {jid: row for jid, row in runtime_rows.items()
                   if base_runtime is None or base_runtime.get(jid) != row}

    def merged_changes(conn) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, Any]]:
        disk_rows = _rs._rows_of(conn)
        out: dict[str, dict[str, Any]] = {}
        folded_rows: Optional[dict[str, dict[str, Any]]] = None
        for jid, row in changed.items():
            if not replace and base_runtime is not None and jid in base_runtime:
                if jid in disk_rows:
                    row = _reconcile_job_fields(row, disk_rows[jid], base_runtime[jid])
                else:
                    # Prism c2d58ecce953 (+ ee01a8d9dc87: regardless of baseline truthiness): our baseline row is GONE (an export folded and retired
                    # it; its newer values live in jobs.json). Rebase against the folded record,
                    # as _with_job_runtime does, instead of resurrecting our stale copy.
                    if folded_rows is None:
                        folded_rows = _folded_runtime_rows()
                    if jid in folded_rows:
                        row = _reconcile_job_fields(row, folded_rows[jid], base_runtime[jid])
            out[jid] = row
        deletes = [str(i) for i in (removed_ids or ()) if i]
        if replace and prune_runtime:
            # Intentional wholesale replace only: rows for ids no longer in the store go with
            # them. Never on load_jobs' auto-repair, whose payload is whatever survived a
            # malformed file (an empty list for {"jobs": "invalid"}): pruning there would wipe
            # every row, i.e. the only copy of the runtime state.
            deletes += [jid for jid in disk_rows if jid not in runtime_rows]
        return out, deletes, disk_rows

    def refresh_baseline() -> None:
        # The section's baseline becomes exactly the payload we just saved, BOTH halves, every
        # job (Prism 60b9541dae29): a later save of the same list then diffs against what we
        # persisted, so restoring a value we changed (definition or runtime) is a change again,
        # while a key we never touched still yields to a sibling's value on disk. Not the merged
        # rows: a sibling's key folded in from disk would then read as OUR change and revert it.
        if getattr(_jobs_lock_state, "load_baseline", None) is None:
            return
        _jobs_lock_state.load_baseline = _baseline_of(jobs)

    # A degraded store is confirmed writable by a real jobs.json save (store_health.recheck_idle
    # saves an unchanged list for exactly that), so an empty save is not a no-op then.
    if defs_unchanged and (
            changed or store_health.degraded_record(_current_cron_store().cron_dir) is None):
        if changed or (file_plan is not None and removed_ids):
            with _runtime_txn() as conn:
                rows, deletes, disk_rows = merged_changes(conn)
                _rs.upsert_rows(conn, rows, delete_ids=deletes, current=disk_rows)
                updates = _occurrence_records(jobs, rows, deletes)
                authoritative = _commit_occurrences(conn, updates)
            if not authoritative:
                _write_occurrences(updates)
            refresh_baseline()
        return

    saved_baseline = baseline
    if file_plan is not None:
        _jobs_lock_state.load_baseline = None
    gen = uuid.uuid4().hex
    with _gen_owner_lock(gen):  # held until the generation is applied or discarded
        _save_split_two_phase(gen, defs, merged_changes, jobs=jobs, removed_ids=removed_ids,
                                              replace=replace, base_defs=base_defs,
                                              saved_baseline=saved_baseline, records=records)
    refresh_baseline()


def _save_split_two_phase(gen, defs, merged_changes, *, jobs, removed_ids, replace, base_defs,
                          saved_baseline, records) -> None:
    """Stage -> rename -> apply for ``_save_split_unlocked`` (caller holds the generation's owner
    lock). Each staged row records the row it was computed from, so ``apply_pending`` merges a
    sibling's intervening write instead of replacing it (Prism 682ece27eb8b)."""
    with _runtime_txn(lands=False) as conn:
        rows, deletes, disk_rows = merged_changes(conn)
        rows = {jid: r for jid, r in rows.items()
                if jid not in disk_rows or disk_rows[jid] != r}
        if rows or deletes or records:
            _rs.stage_pending(conn, gen, rows, deletes,
                              bases={jid: disk_rows.get(jid) for jid in rows}, records=records)
        else:
            gen = None
        seq = _rs.mirror_seq(conn)
        epoch = _rs.mirror_epoch(conn)
    final_rows = {jid: r for jid, r in {**disk_rows, **rows}.items() if jid not in set(deletes)}

    def to_mirror(payload: list[Any]) -> list[Any]:
        # After the shrink-merge (which may have pulled a sibling's mirror runtime back in):
        # every job with a row shows exactly the row it will have once this save commits.
        merged = [_rs.overlay_row(j, final_rows[str(j.get("id"))])
                  if isinstance(j, dict) and str(j.get("id")) in final_rows else j
                  for j in payload]
        if _occurrence_mode() == "on" and not _jobs_lock_state.occ_unavailable:
            from cron.runs_on import rows_for_this_host
            for job in rows_for_this_host([j for j in merged if isinstance(j, dict) and str(j.get("id")) in rows]):
                job.pop(NEXT_RUN_EXPR_KEY, None)
                job.pop("quota_hold_cron_expr", None)
        return merged

    if base_defs is not None:
        # The shrink-merge reconciles DEFINITIONS against disk; give it a definitions view.
        _jobs_lock_state.load_baseline = base_defs
    defs_only = _rs.definitions_only()
    try:
        if defs_only:
            # t_3c8fa4d6: jobs.json gets definitions only (the shrink-merge may pull runtime back in
            # from a legacy merged file: strip after it); the merged view is the runtime mirror's.
            _save_jobs_unlocked(defs, removed_ids=removed_ids, replace=replace, runtime_gen=gen,
                                overlay=_strip_runtime_list, definitions_only=True)
        else:
            _save_jobs_unlocked(defs, removed_ids=removed_ids, replace=replace, runtime_gen=gen,
                                overlay=to_mirror,
                                mirror_mark=(epoch, seq) if epoch is not None else None)
    except BaseException:
        if gen is not None:
            with contextlib.suppress(Exception), _runtime_txn(lands=False) as conn:
                named = _file_runtime_gen() == gen
                if named or (gen in _rs.published_gens(conn) and not _destructive_ok()):
                    # The rename landed before the failure (fsync/chmod/chown, or a signal), or,
                    # on a degraded lock, a sibling's rename may since have erased the file's
                    # name for it: the marker (R2) says committed. Roll forward.
                    _rs.apply_pending(conn, gen)
                elif _destructive_ok():
                    # With the cross-process lock no sibling renamed over us, so a file that does
                    # not name gen means our rename never landed: the marker set just before it
                    # is withdrawn with the generation.
                    _discard_pending(conn, gen)
        raise
    finally:
        _jobs_lock_state.load_baseline = saved_baseline
    with _runtime_txn() as conn:
        if gen is not None:
            _rs.apply_pending(conn, gen)
        if defs_only:
            # The runtime mirror does not carry these definitions yet: certify the jobs.json we
            # published (identity only, the mirror is not flushed) and make the mirror due NOW, so
            # the section-exit flush republishes the merged view at once, as a merged save did.
            published = getattr(_jobs_lock_state, "published_stamp", None)
            _jobs_lock_state.published_stamp = None
            if published is not None and _mirror_stamp(_current_cron_store().jobs_file) == published:
                _store_mirror_stamp(conn, published)
            _rs.mark_due(conn)
        else:
            _record_mirror_written(conn, seq)
        updates = _occurrence_records(jobs, rows, deletes)
        authoritative = _commit_occurrences(conn, updates)
    if not authoritative:
        _write_occurrences(updates)


_MIRROR_MARK_RE = re.compile(
    r'^\{\s*"%s":\s*(-?[0-9.eE+]+),\s*"%s":\s*(-?[0-9.eE+]+)'
    % (re.escape(_rs.MIRROR_EPOCH_KEY), re.escape(_rs.MIRROR_SEQ_KEY)))


def _file_mirror_mark(jobs_file: Path) -> Optional[tuple[float, float]]:
    """``(epoch, seq)`` a mirror write embedded at the top of jobs.json, or None (no mark, or a
    file not written by a mirror-aware save). Reads a short prefix, never the whole file."""
    try:
        with open(jobs_file, "r", encoding="utf-8-sig") as fh:
            head = fh.read(256)
    except OSError:
        return None
    m = _MIRROR_MARK_RE.match(head)
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def _publish_jobs_json(tmp_path: str, jobs_file: Path, *, own_gen: Optional[str] = None, settled: bool = False,
                       newer_than: Optional[tuple[float, float]] = None,
                       over: Optional[tuple[Any]] = None) -> Optional[Path]:
    """The one rename over jobs.json for every save (two-phase definition save AND the coalesced
    mirror flush, Prism 093e1acfc350). In sqlite mode it first rolls forward a generation a sibling
    published since our recovery, because the rename erases the marker that commits it (*settled*: the caller
    has applied it, and what is left of it cannot be read). Returns
    the path the rename landed on (``atomic_replace`` resolves symlinks).

    ``newer_than`` (mirror flush, Prism e5b0da3eb246): our ``(epoch, seq)``. When the file on disk
    already carries a NEWER seq of the same database epoch (a concurrent flush under a degraded
    lock published a later snapshot), the stale tmp is dropped and None returned: the caller leaves
    the mirror dirty. ``over`` (``_save_jobs_unlocked``): the same when another file is on disk."""
    try:
        _refuse_write_if_degraded(jobs_file.name)  # R4: the one jobs.json write choke point
    except CronLockDegraded:
        _unlink_quiet(tmp_path)
        raise
    if newer_than is not None:
        on_disk = _file_mirror_mark(jobs_file)
        if on_disk is not None and on_disk[0] == newer_than[0] and on_disk[1] > newer_than[1]:
            _unlink_quiet(tmp_path)
            logger.info("cron runtime-state: skipped a stale jobs.json mirror (seq %s < %s on "
                        "disk)", newer_than[1], on_disk[1])
            return None
    if not settled and _split_store() and _runtime_db_path().exists():
        _roll_forward_published_sibling(own_gen)
    if over is not None and _jobs_file_stamp(jobs_file) != over[0]:
        _unlink_quiet(tmp_path)
        logger.info("cron: jobs.json was replaced while it was being rewritten; the next load takes the new file")
        return None
    if own_gen:
        # R2: the commit marker lives in the database, set in its own transaction BEFORE the
        # rename; a sibling's later rename can erase the file's "runtime_gen", never this.
        with _runtime_txn(lands=False) as conn:
            _rs.mark_published(conn, own_gen)
    # Prism 82966426a22c: remember the identity of the file WE publish (inode, size and mtime
    # survive the rename) so certification can bind to it, never to a later occupant of the path.
    # A copy (EBUSY on a bind-mounted file, EXDEV) or in-place rewrite keeps jobs.json's own inode,
    # so there the identity is the written file's (Prism 7109b0eba010).
    _jobs_lock_state.published_stamp = _mirror_stamp(Path(tmp_path))

    def rewritten(written: os.stat_result) -> None:
        _jobs_lock_state.published_stamp = _mirror_stamp_of(written)
    landed = Path(atomic_replace(tmp_path, jobs_file, on_rewrite=rewritten))
    if not _rs.definitions_only():
        # t_3c8fa4d6: jobs.json carries the merged view again (switch off / json mode / export):
        # drop the untracked mirror so an out-of-process reader falls back to jobs.json (I5)
        # instead of reading runtime the scheduler no longer refreshes.
        _unlink_quiet(str(_runtime_mirror_file()))
    return landed


def _runtime_mirror_file() -> Path:
    return _current_cron_store().cron_dir / _rs.RUNTIME_MIRROR_NAME


def _publish_runtime_mirror(jobs: list[Any], mirror_mark: Optional[tuple[float, float]]) -> bool:
    """Atomic tmp+rename of the merged view *jobs* to ``jobs.runtime.json`` (definitions-only mode,
    t_3c8fa4d6; caller holds ``_jobs_lock``). Same payload shape the merged jobs.json had (mark
    first, ``jobs``, ``updated_at``). Returns False, writing nothing, when the file already carries
    a NEWER seq of the same epoch (a degraded-lock sibling flushed a later snapshot)."""
    path = _runtime_mirror_file()
    _refuse_write_if_degraded(path.name)
    if mirror_mark is not None:
        on_disk = _file_mirror_mark(path)
        if on_disk is not None and on_disk[0] == mirror_mark[0] and on_disk[1] > mirror_mark[1]:
            return False
    stat_before = None
    for probe in (path, path.parent):
        with contextlib.suppress(OSError):
            stat_before = os.stat(probe)
            break
    tmp_path = _stage_jobs_payload(path, jobs, mirror_mark=mirror_mark)
    if mirror_mark is not None:
        # Prism 39036b443c1f: a sibling may have published a newer seq while we serialized.
        # Re-read right before the rename and drop our stale staged file.
        on_disk = _file_mirror_mark(path)
        if on_disk is not None and on_disk[0] == mirror_mark[0] and on_disk[1] > mirror_mark[1]:
            _unlink_quiet(tmp_path)
            logger.info("cron runtime-state: skipped a stale %s (seq %s < %s on disk)",
                        path.name, mirror_mark[1], on_disk[1])
            return False
    try:
        replaced = Path(atomic_replace(tmp_path, path))
    except BaseException:
        _unlink_quiet(tmp_path)
        raise
    fsync_directory(replaced.parent)
    _secure_file(replaced)
    _preserve_file_ownership(replaced, stat_before)
    return True


def _roll_forward_published_sibling(own_gen: Optional[str]) -> None:
    """Right before our rename replaces jobs.json: if the file on disk names ANOTHER generation
    that is still pending, a degraded-lock sibling published it after our entry recovery ran
    (I3: a generation the file names is committed). Apply it now, merged (I2), because our rename
    erases the only marker that commits it; recovery would later find it unnamed and, with its
    owner gone, discard it (Prism 9083dea60b86). Marked dirty: the mirror we are about to write was
    computed before these rows, so the next flush rewrites it. A live sibling's own later apply
    then finds nothing left to apply."""
    if not _runtime_pending():  # cheap: no pending generation, nothing the rename could erase
        return
    file_gen = _file_runtime_gen()
    if not file_gen or file_gen == own_gen:
        return
    with _runtime_txn() as conn:
        if file_gen in _rs.pending_gens(conn):
            n = _rs.apply_pending(conn, file_gen)
            logger.warning("cron runtime-state: rolled sibling save %s forward before replacing "
                           "jobs.json (%d row(s))", file_gen, n)


def _journal_created(job: dict[str, Any]) -> None:
    """Journal an intentional create. Never raises into the caller."""
    try:
        from cron.lifecycle_journal import record_created

        record_created(str(job.get("id") or ""), name=job.get("name"),
                       enabled=bool(job.get("enabled", True)))
    except Exception:
        logger.debug("cron lifecycle journal (create) unavailable", exc_info=True)


def _journal_toggled(before: Any, job: dict[str, Any], reason: Optional[str] = None) -> None:
    """Journal a pause/resume when an API write flipped ``enabled`` (t_3436a10c). Call INSIDE the
    jobs lock, after the save landed (same causality rule as removals). Never raises."""
    after = bool(job.get("enabled", True))
    if before is not None and bool(before) == after:
        return
    job_id, name, why = str(job.get("id") or ""), job.get("name"), reason or job.get("paused_reason")

    def append() -> None:
        try:
            from cron.lifecycle_journal import record_toggled

            record_toggled(job_id, after, name=name, reason=why)
        except Exception:
            logger.debug("cron lifecycle journal (toggle) unavailable", exc_info=True)

    _after_store_write(append)


def _journal_repaused(before: dict[str, Any], job: dict[str, Any]) -> None:
    """Journal a re-pause (t_643f008f): an API write that rewrites ``paused_at``/``paused_reason`` on a row that
    was already paused and stays paused. ``enabled`` does not flip, so _journal_toggled writes nothing, and the
    rewritten pause keys in jobs.json then have no event to explain them. Journalled as another ``paused`` event
    carrying the new reason: a new kind would be counted malformed by every lifecycle reader. Never raises."""
    if bool(before.get("enabled", True)) or bool(job.get("enabled", True)) or job.get("state") != "paused":
        return
    if all(before.get(k) == job.get(k) for k in ("paused_at", "paused_reason")):
        return
    _journal_toggled(True, job)


# Keys an edit journal record never carries: scheduler runtime (cron/runtime_state.py) and the toggle state the
# pause/resume events already journal.
_EDIT_JOURNAL_SKIP = frozenset(_rs.RUNTIME_FIELDS) | {"enabled", "state", "paused_at", "paused_reason"}


def _journal_updated(before: dict[str, Any], after: dict[str, Any]) -> None:
    """Journal an API edit of a row's definition (t_71499bfa): one ``edits.jsonl`` record naming every
    changed key with its ``from``/``to``. Call INSIDE the jobs lock, after the save landed. Never raises."""
    try:
        # Membership as well as value (Prism fc51eed19617): adding or dropping a null-valued key is an
        # edit too. Snapshot now: the record must name the write, not a later mutation of the dicts.
        fields = copy.deepcopy({
            k: {"from": before.get(k), "to": after.get(k)}
            for k in sorted(set(before) | set(after))
            if k not in _EDIT_JOURNAL_SKIP and ((k in before) != (k in after) or before.get(k) != after.get(k))
        })
        if not fields:
            return
        job_id, name = str(after.get("id") or ""), after.get("name")
    except Exception:
        logger.debug("cron lifecycle journal (update) unavailable", exc_info=True)
        return

    def append() -> None:
        try:
            from cron.lifecycle_journal import record_updated

            record_updated(job_id, fields, name=name)
        except Exception:
            logger.debug("cron lifecycle journal (update) unavailable", exc_info=True)

    _after_store_write(append)


def _journal_removed(removed_ids: Optional[Collection[str]],
                     reason: Optional[str] = None, actor: Optional[str] = None) -> None:
    """Journal intentional removals. Never raises into the caller.

    Called from ``save_jobs`` rather than from each deletion site, because
    ``removed_ids`` is already the single argument every intentional delete
    must thread through (the shrink-merge guard refuses to drop an id that
    was not declared). Journalling here therefore cannot drift from the
    store: an unjournalled removal is one the store would have resurrected.
    """
    if not removed_ids:
        return
    try:
        from cron.lifecycle_journal import record_removed

        for jid in removed_ids:
            if jid:
                record_removed(str(jid), reason=reason, actor=actor)
    except Exception:
        logger.debug("cron lifecycle journal (remove) unavailable", exc_info=True)


def _resolve_removed_incidents(removed_ids: Optional[Collection[str]]) -> None:
    """End the open incidents of jobs this save removed (best effort, like the journal). Called from ``save_jobs`` for the
    same reason: every intentional delete passes ``removed_ids`` through it."""
    if not removed_ids:
        return
    try:
        from cron.incidents import resolve_incidents_of_removed_jobs

        resolve_incidents_of_removed_jobs({str(i) for i in removed_ids if i}, _current_cron_store().cron_dir)
    except Exception:
        logger.warning("Open incidents of removed jobs %s not resolved", sorted(map(str, removed_ids)), exc_info=True)


def save_jobs(
    jobs: list[dict[str, Any]], *, removed_ids: Optional[Collection[str]] = None,
    replace: bool = False, prune_runtime: bool = False, finished: bool = False,
):
    """Save all jobs to storage.

    See ``_save_jobs_unlocked`` for ``removed_ids`` / ``replace`` semantics
    (shrink-merge guard against concurrent-create clobber, #80624). ``prune_runtime`` (sqlite
    mode, only with ``replace=True``) also deletes the runtime rows of ids absent from *jobs*:
    pass it only for an intentional wholesale replace (definition import, CLI), never a repair.
    With cron records on, a replace must account for every existing job: supplied, or in ``removed_ids``. With
    them off it drops an omitted job without a word, as it always has.
    """
    # Fire the test-context guard BEFORE acquiring _jobs_lock() (which calls
    # ensure_dirs() and touches the advisory .jobs.lock). This keeps a blocked
    # leak from leaving ANY filesystem side effect in the target home, not just
    # from skipping the jobs.json write. _save_jobs_unlocked re-checks as the
    # shared chokepoint for the other (non-save_jobs) write paths; the guard is
    # idempotent and cheap so the double-check is harmless.
    _guard_against_test_write_to_live_store(_current_cron_store().jobs_file)
    scope = getattr(_jobs_lock_state, "single_job_scope", None)
    if scope is not None and jobs is scope.jobs and not replace:
        # _with_job fast path: the scope persists (row only, or a full save) once fn returns.
        scope.saved = True
        if removed_ids:
            scope.removed = set(scope.removed or ()) | {str(i) for i in removed_ids}
            scope.finished = finished
        return
    with _jobs_lock():
        mode = _record_mode()
        if mode != "0" and not replace:
            _refuse_lossy_save()
        elif mode == "0" and _split_store():
            _refuse_save_over_records(jobs)
        if removed_ids and not (mode != "0" and replace):  # that one spends the keys itself, once it cannot refuse
            from cron.job_definition import retire_paused_drafts
            _refuse_write_if_degraded(_current_cron_store().jobs_file.name)
            retire_paused_drafts(_effective_disk_jobs(_peek_jobs_unlocked()), removed_ids)
        if mode != "0" and replace:
            _replace_with_records(jobs, removed_ids=removed_ids, prune_runtime=prune_runtime)
        elif mode != "0":
            _save_with_records(jobs, mode, removed_ids=removed_ids, finished=finished)
        elif _split_store():  # R3: json mode with the db present saves as sqlite mode
            _save_split_unlocked(jobs, removed_ids=removed_ids, replace=replace,
                                 prune_runtime=prune_runtime)
        else:
            _warn_json_mode_with_runtime_db()
            _save_jobs_unlocked(jobs, removed_ids=removed_ids, replace=replace)
        # Journal INSIDE the lock, after the write lands. After, because a
        # removal that raised never happened and must not leave an audit
        # record claiming it did. Inside, because the journal's append order
        # is what the vanished-job guard reads as causality: released first,
        # a concurrent creator holding the same id could interleave its
        # create AFTER our removal, and the guard would then report an
        # intentionally-removed job as vanished.
        _journal_removed(removed_ids)
        _resolve_removed_incidents(removed_ids)


_JSON_MODE_DB_WARNED: set[str] = set()


def _warn_json_mode_with_runtime_db() -> None:
    """Kill switch (json mode) while runtime_state.db still exists: it holds what jobs.json has no place for (rows
    without a definition, retirements, runs that are over). Say so, once per store per process."""
    path = _runtime_db_path()
    if str(path) in _JSON_MODE_DB_WARNED or not path.exists():
        return
    _JSON_MODE_DB_WARNED.add(str(path))
    logger.error("cron runtime-state: %s=json but %s still exists, with rows that have "
                 "no place in jobs.json. `hermes cron runtime-export --to-json --retire` says which, and how to "
                 "discard them", _rs.ENV_MODE, path)


_MISSING = object()


def _before_job_edit(job):
    # An edit can be the first operation after rollback. Start from the
    # authoritative slot, not the possibly stale runtime copy.
    from cron.runs_on import rows_for_this_host
    if rows_for_this_host([job]):
        _read_slots([job], _occurrence_mode() == 'on')


def _with_job(
    job_id: Any, fn: Callable[[list[dict[str, Any]], int, dict[str, Any]], Any], missing: Any = None
) -> Any:
    """Run ``fn(jobs, i, job)`` on the first match under ``_jobs_lock()``; ``fn`` saves. *missing*
    if none."""
    with _jobs_lock():
        if _fast_split():
            result = _with_job_runtime(job_id, fn, missing)
            if result is not _MISSING_FAST:
                return result
        jobs = load_jobs()
        for i, job in enumerate(jobs):
            if job.get("id") == job_id:
                _before_job_edit(job)
                return fn(jobs, i, job)
    return missing


# What a job's last run leaves behind and its next computer needs: when it ran, how, and what is due next.
CARRIED_FIELDS = (
    "last_run_at", "next_run_at", "next_run_expr", "last_status", "last_error", "last_failure", "last_delivery_error",
    "last_outcome", "failure_streak", "error_repeat_streak")


def carry_run(job_id: str, runtime: dict[str, Any]) -> bool:
    """Take over the last run a job made on another computer (``runs_on``, t_087e291a), so this scheduler does not run
    that slot again. The count of a job with a run limit comes along, and a job that used up its runs there is finished
    here. False, with nothing written, when this store knows a newer run or has no such job."""
    def apply(jobs, _i, job):
        theirs, ours = _parse_aware(runtime.get("last_run_at")), _parse_aware(job.get("last_run_at"))
        if theirs is None or (ours is not None and _instant_after(ours, theirs)):
            return False
        job.pop("pending_slot", None)
        job.update({k: runtime.get(k) for k in CARRIED_FIELDS})
        repeat, done = job.get("repeat"), runtime.get("repeat.completed")
        if isinstance(repeat, dict) and done is not None:
            repeat["completed"] = done
            _normalize_repeat_completed(job)
            if 0 < (repeat.get("times") or 0) <= repeat["completed"]:
                _complete_job_record(job)
        save_jobs(jobs)
        return True

    return bool(_with_job(job_id, apply, False))


def _complete_job_record(job: dict[str, Any]) -> None:
    """Retire *job* in place as a terminal completion (record kept for `cronjob list`)."""
    job.update(enabled=False, state="completed", next_run_at=None)


def _activate_job_record(job: dict[str, Any]) -> None:
    """Clear pause markers in place so *job* is runnable again. A row that was not enabled is graded
    by the home write guard first (op "activate"): a row created paused is never graded, and
    rearm_oneshot / claim_job_for_fire(force=True) enable it without going through update_job."""
    activated = dict(enabled=True, state="scheduled", paused_at=None, paused_reason=None)
    if not job.get("enabled", True):
        _run_cron_write_guard({**job, **activated}, "activate")
    job.update(activated)
    job.pop(SKIP_MISSED_ON_RESUME, None)


def _normalize_workdir(workdir: Optional[str]) -> Optional[str]:
    """Workdir -> absolute path, or None when empty. ``~`` expands; relative paths are rejected
    (cron runs detached from any cwd); must be an existing dir now but is deliberately NOT
    re-checked at run time (scheduler falls back with a warning). ValueError when invalid."""
    if workdir is None:
        return None
    raw = str(workdir).strip()
    if not raw:
        return None
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise ValueError(
            f"Cron workdir must be an absolute path (got {raw!r}). "
            f"Cron jobs run detached from any shell cwd, so relative paths are ambiguous.")
    resolved = expanded.resolve()
    if not resolved.exists():
        raise ValueError(f"Cron workdir does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"Cron workdir is not a directory: {resolved}")
    return str(resolved)


def _resolve_stored_model_pair(
    model: Optional[str], provider: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """Resolve a config `model.aliases` key / `provider/model` pair at WRITE time.

    A cron job PINS its model for later runs, so an unresolved alias (e.g.
    ``grok`` from ``model.aliases``) reaches the scheduler's provider at fire
    time, 400s, and the fallback chain silently serves a different provider
    AND model (measured 2026-09-18). Resolving here — the shared normalization
    point for both ``create_job`` and ``update_job`` — also pins the record:
    retargeting the alias later cannot change what an existing job runs.

    Best-effort: anything unresolvable is stored verbatim (previous
    behaviour), and a resolution failure never blocks a job write.
    """
    if not model:
        return model, provider
    try:
        from hermes_cli.model_switch import resolve_model_pair_for_storage

        return resolve_model_pair_for_storage(model, provider)
    except Exception:  # pragma: no cover - a job write must never fail here
        logger.debug("cron model alias resolution failed for %r", model, exc_info=True)
        return model, provider


# Sentinel the ``cronjob`` tool (and config ``cron.default_model``) use to mean
# "pin to the CREATING agent's own model". It is an instruction, never a model
# id: the scheduler has no "auto" handling, so a persisted "auto" fires against
# a model that does not exist. Mirrors ``tools.cronjob_tools._AUTO_MODEL``.
_AUTO_MODEL_SENTINEL = "auto"
_AUTO_PIN_FLAGSHIP_REASON = "auto-pin: inherited creating agent's own elected model"


def _is_auto_model_sentinel(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == _AUTO_MODEL_SENTINEL


def _resolve_auto_model_sentinel(
    model: Any, provider: Any, no_agent: Any
) -> tuple[Any, Any, bool]:
    """Store-level guarantee: the ``"auto"`` sentinel never reaches jobs.json.

    ONE owner for the class, called by both ``create_job`` and ``update_job``
    so no entry point (tool create/update, CLI, API, direct Python) can persist
    it. Returns ``(model, provider, auto_pinned)``:

    - not the sentinel: inputs unchanged, ``auto_pinned=False``;
    - script-mode (``no_agent``) job: no LLM runs, so there is nothing to pin —
      the sentinel AND the provider that rode along with it drop to None, so a
      later ``no_agent=False`` flip yields a plain unpinned LLM job rather than
      one pinned to the literal model "auto";
    - LLM job: resolved via ``tools.cronjob_tools._resolve_cron_llm_model``
      (the creating agent's published model, or unpinned when none is
      published). ``auto_pinned`` is True when it resolved to a real model.
    """
    if not _is_auto_model_sentinel(model):
        return model, provider, False
    if bool(no_agent):
        return None, None, False
    try:
        from tools.cronjob_tools import _resolve_cron_llm_model

        resolved_model, resolved_provider = _resolve_cron_llm_model(model, provider)
    except Exception:  # pragma: no cover - resolution must never write "auto"
        logger.debug("cron auto-model resolution failed", exc_info=True)
        resolved_model, resolved_provider = None, None
    if not resolved_model or _is_auto_model_sentinel(resolved_model):
        return None, None, False
    return resolved_model, resolved_provider, True


def _revalidate_resolved_provider(before: Any, provider: Any, base_url: Any) -> None:
    """Re-run the tool's base_url/provider exfil guard when store-level model
    resolution (auto sentinel, alias, legacy heal) CHANGED the provider.

    ``cronjob_tools`` validates the pair it was handed; the resolution here can
    rewrite the provider afterwards, and the stored pair was then never checked
    (FleetReview #1032). The scheduler's fire-time backstop still refuses such a
    pair, so the job would only fail on every run -- refuse it at write time.
    """
    before = _normalize_job_optional_text(before)
    after = _normalize_job_optional_text(provider)
    if before == after or not _normalize_job_optional_text(base_url):
        return
    from tools.cronjob_tools import _validate_cron_base_url

    err = _validate_cron_base_url(after, base_url)
    if err:
        raise ValueError(err)


def _normalize_enabled_toolsets(value: Any) -> Optional[list[str]]:
    """Per-job toolset allowlist. An explicitly-set EMPTY list means 'nothing allowed' and must
    persist as [] — normalizing it to None would read back as 'no restriction' (#82010). Absent
    or None stays None (the unrestricted default); a non-list raises before anything is stored."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("enabled_toolsets must be a list of toolset names (or [] for none).")
    return [str(j).strip() for j in value if str(j).strip()]


def _normalize_reasoning_effort(value: Any) -> Optional[str]:
    """Spelling-only validation via the shared parser (cron knob never stricter/looser than
    config.yaml); model capability is deliberately NOT checked (model unknowable at create time,
    transports clamp at send time). None for unset, lowercase level, or ValueError."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    from hermes_constants import parse_reasoning_effort

    if parse_reasoning_effort(text) is None:
        raise ValueError(
            f"Invalid reasoning_effort {value!r}. Valid levels: "
            "none, minimal, low, medium, high, xhigh, max, ultra "
            "(empty string clears the override).")
    if text in {"false", "disabled"}:
        return "none"
    return text


# Normalizers for create_job (all fields) / update_job (present fields). Invalid values raise BEFORE
# storing.
_CREATE_FIELD_NORMALIZERS: dict[str, Callable[[Any], Any]] = {
    "model": _normalize_job_optional_text,
    "provider": _normalize_job_optional_text,
    "base_url": _normalize_base_url,
    "script": _normalize_job_optional_text,
    "monitor_script": _normalize_job_optional_text,
    "monitor_url": _normalize_job_optional_text,
    "enabled_toolsets": _normalize_enabled_toolsets,
    "workdir": _normalize_workdir,
    "no_agent": bool,
    "context_from": _normalize_context_from,
    "failure_deliver": _normalize_failure_deliver,
    "interpreter": _normalize_job_optional_text,
    "timezone": jobs_time.normalize_timezone,
    "grace_minutes": jobs_time.normalize_grace_minutes,
    "jitter_seconds": jobs_time.normalize_jitter_seconds,
    "catch_up": _normalize_catch_up,
    "wrap_response": normalize_wrap_response,
}
_UPDATE_FIELD_NORMALIZERS: dict[str, Callable[[Any], Any]] = {
    # [] is an explicit zero-tool allowlist and must survive the update path as [] too (#82010).
    "enabled_toolsets": _normalize_enabled_toolsets,
    "workdir": lambda v: None if v in {None, "", False} else _normalize_workdir(v),
    "monitor_script": _normalize_job_optional_text,
    "monitor_url": _normalize_job_optional_text,
    "interpreter": _normalize_job_optional_text,
    "reasoning_effort": _normalize_reasoning_effort,
    # ``0`` is a real grace value (never catch up), so this normalizer must never use an
    # ``in {None, "", False}`` test — ``0 == False`` would silently clear it.
    "timezone": jobs_time.normalize_timezone,
    "grace_minutes": jobs_time.normalize_grace_minutes,
    "jitter_seconds": jobs_time.normalize_jitter_seconds,
    "catch_up": _normalize_catch_up,
    "wrap_response": normalize_wrap_response,
}


# Optional home-owned write guard (t_0a8548cf). The fleet's cron lint (one sender per lane, #alerts is
# fail-only) used to run only at reconcile/commit time, hours after the API had stored a row it rejects.
# When <home>/scripts/cron-write-guard exists and is executable it is run on every create, and on every
# update that touches a lint-relevant field of a row that stays enabled: candidate row as JSON on stdin,
# the operation as argv[1]. rc 0 saves; rc 1 refuses with the guard's stderr; anything else (crash,
# timeout, exec failure) refuses as "cron write guard unavailable" (fail closed). No guard file = no
# fleet policy in the runtime, today's behavior.
CRON_WRITE_GUARD_NAME = "cron-write-guard"
CRON_WRITE_GUARD_TIMEOUT_S = 5.0
_CRON_WRITE_GUARD_FIELDS = frozenset({"deliver", "script", "no_agent", "enabled", "state", "schedule"})


def _cron_write_guard_path() -> Path:
    """The guard beside the store being written: <home>/scripts/cron-write-guard."""
    return _current_cron_store().cron_dir.parent / "scripts" / CRON_WRITE_GUARD_NAME


def _run_cron_write_guard(job: dict[str, Any], op: str) -> None:
    """Raise ValueError when the home's write guard refuses (or cannot grade) this candidate row."""
    guard = _cron_write_guard_path()
    if not (guard.is_file() and os.access(guard, os.X_OK)):
        return
    import subprocess

    try:
        proc = subprocess.run(
            [str(guard), op], input=json.dumps(_apply_skill_fields(job), default=str), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=CRON_WRITE_GUARD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ValueError(
            f"cron write guard unavailable: {guard} did not answer in "
            f"{CRON_WRITE_GUARD_TIMEOUT_S:g}s; refusing the {op}") from None
    except OSError as exc:
        raise ValueError(f"cron write guard unavailable: {guard}: {exc}; refusing the {op}") from None
    if proc.returncode == 0:
        return
    detail = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode == 1 and detail:
        raise ValueError(detail)
    raise ValueError(
        f"cron write guard unavailable: {guard} exited rc={proc.returncode}; refusing the {op}"
        + (f": {detail[-600:]}" if detail else ""))


def _oneshot_past_grace_error(run_at: Any) -> ValueError:
    return ValueError(
        f"Requested one-shot time {run_at} is more than "
        f"{ONESHOT_GRACE_SECONDS}s in the past and cannot be scheduled.")


def _next_run_or_reject_past_oneshot(
    parsed_schedule: dict[str, Any], label: str, fallback_run_at: Any, what: str,
    timezone: Any = None,
) -> Optional[str]:
    """``compute_next_run`` that raises (after a warning log) for a one-shot outside the grace
    window, so a ghost job with ``next_run_at=None`` can never be stored."""
    next_run_at = compute_next_run(parsed_schedule, timezone=timezone)
    if parsed_schedule.get("kind") == "once" and next_run_at is None:
        run_at = parsed_schedule.get("run_at") or fallback_run_at
        logger.warning(
            "Rejecting one-shot cron job %s'%s': run_at %s is outside the %ss grace window",
            what, label, run_at, ONESHOT_GRACE_SECONDS)
        raise _oneshot_past_grace_error(run_at)
    return next_run_at


# A-lane ruling (Ace 2026-10-02, sharpened 2026-10-20): an A-family Claude lane (proxy bytes:
# claude-alr, claude-apr, claude-alrf, ...) falls back to the
# D-lane first, then a B-lane. A job pinned to an A-lane with no chain of its own is otherwise
# pin-filtered by the scheduler (``_filter_fallback_chain_for_pinned_job``) down to alr->alr,
# which lane-fallback-census pages (t_6c0138c7; hand fixes t_a23f5558, t_edf30aab, t_c10eb59a).
# The lanes are ``cron.a_lane_fallback_providers``: a client install must not get our relays.
def _a_lane_fallback_providers() -> list[str]:
    """The configured lanes, ``[]`` for none. A malformed value or an unreadable config.yaml raises:
    reading either as the default would store a relay the config meant to exclude. ``auto`` is
    refused because the runtime resolves it to whatever provider the profile has, not a named lane."""
    from hermes_cli.config import cfg_get
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError

    try:
        config = ConfigStore.active().read(ConfigLayer.MERGED, on_error=OnReadError.RAISE, readonly=True)
    except Exception as exc:
        raise ValueError(
            "config.yaml cannot be read, so cron.a_lane_fallback_providers is unknown and the job was not "
            f"created; fix the file first ({type(exc).__name__})") from exc
    lanes = cfg_get(config, "cron", "a_lane_fallback_providers")
    if lanes is None:
        return []
    if not isinstance(lanes, list) or not all(
            isinstance(lane, str) and lane.strip().lower() not in ("", "auto") for lane in lanes):
        raise ValueError(
            "cron.a_lane_fallback_providers in config.yaml must be a list of provider names, "
            "without 'auto' ([] = none)")
    return [lane.strip() for lane in lanes]


def _apply_a_lane_default_fallback(job: dict[str, Any]) -> None:
    """Give a new A-lane-pinned job the configured chain (default dtlr, then btpr; same model) plus
    ``allow_cross_provider_fallback`` so the scheduler's pin filter keeps it. A job that already
    carries a ``fallback`` or the opt-in is left alone. A rung whose lane list refuses the model
    is dropped (never a route the job cannot fire on); an unreadable list is admitted, as
    ``_require_known_job_route`` does."""
    model = job.get("model")
    from cron.lanes import job_lane

    if (job_lane(job) == "script" or not model or lane_family(job.get("provider")) != "a"
            or job.get("fallback") or "allow_cross_provider_fallback" in job):
        return
    from hermes_cli.model_registry import resolve, slot_resolve

    # A rung follows its job's model (a slot stays a slot), but the lane's list holds literal
    # ids, so each rung is checked with the slot's current id (Prism 07e86974b011).
    check = slot_resolve(model)[0] or model
    chain = []
    for rung in _a_lane_fallback_providers():
        try:
            ok = resolve(rung, check, resolve_aliases=False).ok
        except Exception:
            ok = True
        if ok:
            chain.append({"provider": rung, "model": model})
        else:
            logger.warning("cron create: A-lane default fallback skips %s (does not serve %s)", rung, model)
    if chain:
        job["fallback"] = chain
        job["allow_cross_provider_fallback"] = True


def create_job(
    prompt: Optional[str],
    schedule: str,
    name: Optional[str] = None,
    repeat: Optional[int] = None,
    deliver: Optional[str] = None,
    origin: Optional[dict[str, Any]] = None,
    skill: Optional[str] = None,
    skills: Optional[list[str]] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    allow_flagship_reason: Optional[str] = None,
    base_url: Optional[str] = None,
    script: Optional[str] = None,
    context_from: Optional[str | list[str]] = None,
    enabled_toolsets: Optional[list[str]] = None,
    workdir: Optional[str] = None,
    no_agent: bool = False,
    attach_to_session: Optional[bool] = None,
    monitor_script: Optional[str] = None,
    monitor_url: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    failure_deliver: Optional[str] = None,
    catch_up: Optional[bool] = None,
    paused: bool = False,
    paused_reason: Optional[str] = None,
    pinned: bool = False,
    interpreter: Optional[str] = None,
    timezone: Optional[str] = None,
    grace_minutes: Optional[int] = None,
    force_model_reason: Optional[str] = None,
    pin_sub_reason: Optional[str] = None,
    jitter_seconds: Optional[int] = None,
    wrap_response: Optional[bool] = None,
    _paused_draft: Optional[dict[str, str]] = None,
    owner_plugin: Optional[str] = None,
) -> dict[str, Any]:
    """Create a new cron job and return the stored record.

    deliver defaults to "origin" when ``origin`` is given, else "local"; repeat None = forever.
    script: stdout is injected as prompt context, or with ``no_agent=True`` IS the job (stdout
    delivered verbatim, requires ``script``). context_from: job id(s) whose latest output is
    injected. workdir: absolute cwd for tools/scripts. monitor_script/monitor_url: cheap monitor
    source run FIRST each tick; unchanged output suppresses the agent run (mutually exclusive,
    incompatible with ``no_agent``). reasoning_effort: per-job pin; capability NOT validated.
    interpreter: absolute/``~`` Python for ``.py`` script/monitor_script, validated at run time
    (a venv can be rebuilt or moved after creation). timezone: IANA key pinning the schedule's
    wall clock (None/'' = inherit the profile zone). grace_minutes: catch-up window override
    (0 = never catch up). jitter_seconds: each cron slot starts a fixed 0..N seconds late
    (None/0 = on time; one-shots and manual runs are exact). wrap_response: None inherits
    cron.wrap_response, a bool overrides it."""
    validate_pause_options(paused, paused_reason)
    parsed_schedule = parse_schedule(schedule, timezone=jobs_time.normalize_timezone(timezone))
    # Normalize repeat: treat 0 or negative values as None (infinite). String forms
    # ('forever'/'once'/numeric) coerce via normalize_repeat_value — the shared chokepoint with update paths
    # (#66824/#64520/#7142/#71987/#95706).
    repeat = normalize_repeat_value(repeat)
    if parsed_schedule["kind"] == "once" and repeat is None:
        repeat = 1
    if deliver is None:
        deliver = "origin" if origin else "local"
    job_id = uuid.uuid4().hex[:12]
    now = _hermes_now().isoformat()

    raw = locals()
    f = {key: norm(raw[key]) for key, norm in _CREATE_FIELD_NORMALIZERS.items()}
    normalized_skills = _normalize_skill_list(skill, skills)
    # Fork (t_2f1ca8d4 / #720 / #922 / #1032): store-level model resolution on the normalized pair —
    # the "auto" sentinel never reaches jobs.json, `model.aliases` are pinned at WRITE time, the
    # flagship policy is applied, and a provider rewritten by resolution is re-validated against
    # base_url.
    f["model"], f["provider"], _auto_pinned = _resolve_auto_model_sentinel(
        f["model"], f["provider"], f["no_agent"]
    )
    if _auto_pinned and not str(allow_flagship_reason or "").strip():
        # An auto pin inherits the creating agent's elected primary; it is
        # not a caller-chosen flagship route (same rule as the tool path).
        allow_flagship_reason = _AUTO_PIN_FLAGSHIP_REASON
    asked = (f["model"], f["provider"])
    f["model"], f["provider"] = _resolve_stored_model_pair(*asked)
    from hermes_cli.model_policy import validate_worker_model

    flagship_reason = validate_worker_model(
        f["model"], allow_flagship_reason=allow_flagship_reason
    )
    _require_known_job_route(f["model"], f["provider"], force_model_reason=force_model_reason)
    if not str(force_model_reason or "").strip():  # --force-model keeps the literal
        f["model"] = _slot_for_current_id(f["model"], f["provider"])
    _revalidate_resolved_provider(provider, f["provider"], f["base_url"])
    normalized_attach = attach_to_session if isinstance(attach_to_session, bool) else None
    normalized_reasoning_effort = _normalize_reasoning_effort(reasoning_effort)

    _validate_job_mode_invariants(f["monitor_script"], f["monitor_url"], f["no_agent"], f["script"])
    validate_schedule_knobs(parsed_schedule, f["timezone"], f["grace_minutes"])
    prompt_text = _coerce_job_text(prompt).strip()
    if not prompt_text and not f["script"] and not normalized_skills:
        raise ValueError(EMPTY_PAYLOAD_ERROR)
    # Reject gateway-lifecycle commands (respawn loops) here, not just in the CLI: covers the tool.
    from cron.lifecycle_guard import check_gateway_lifecycle
    check_gateway_lifecycle(prompt_text, f["script"])

    label_source = (
        prompt_text
        or (normalized_skills[0] if normalized_skills else None)
        or (f["script"] if f["no_agent"] else None)
        or "cron job"
    )
    name = name or label_source[:50].strip()
    if pinned and not f["model"]:
        f["provider"], f["model"] = _main_model_pin()
    next_run_at = _next_run_or_reject_past_oneshot(
        parsed_schedule, name, schedule, "", f["timezone"])

    job = {
        "id": job_id,
        "name": name,
        "prompt": prompt_text,
        "skills": normalized_skills,
        "skill": normalized_skills[0] if normalized_skills else None,
        "model": f["model"],
        "provider": f["provider"],
        "base_url": f["base_url"],
        "script": f["script"],
        "no_agent": f["no_agent"],
        "monitor_script": f["monitor_script"],
        "monitor_url": f["monitor_url"],
        "monitor_state": None,
        "context_from": f["context_from"],
        "schedule": parsed_schedule,
        "schedule_display": parsed_schedule.get("display", schedule),
        "repeat": {"times": repeat, "completed": 0},  # times None = forever
        "enabled": not paused,
        "state": "paused" if paused else "scheduled",
        "paused_at": now if paused else None,
        "paused_reason": ((paused_reason or "").strip() or "Created paused; awaiting operator approval.") if paused else None,
        "created_at": now,
        "next_run_at": None if paused else next_run_at,
        "last_run_at": None,
        "last_status": None,
        "last_error": None,
        "last_delivery_error": None,
        # Targets acked without message_id/raw_response (accepted but UNVERIFIED).
        "last_delivery_unverified": None,
        # Most recent failed run ({at, detail}); NOT cleared by a later success (#118354).
        "last_failure": None,
        "failure_streak": 0,
        "deliver": deliver,
        "origin": origin,  # Tracks where job was created for "origin" delivery
        "enabled_toolsets": f["enabled_toolsets"],
        "workdir": f["workdir"],
    }
    # Optional keys are persisted only when explicitly set: an absent key falls back to global
    # config (attach/reasoning) or to ``deliver`` (failure_deliver), byte-identical to pre-feature
    # jobs.
    for key, value in (
        ("attach_to_session", normalized_attach), ("reasoning_effort", normalized_reasoning_effort),
        ("failure_deliver", f["failure_deliver"]), ("interpreter", f["interpreter"]),
        ("timezone", f["timezone"]), ("grace_minutes", f["grace_minutes"]),
        ("jitter_seconds", f["jitter_seconds"]), ("catch_up", f["catch_up"]), ("wrap_response", f["wrap_response"]),
        ("paused_draft", _paused_draft), ("owner_plugin", owner_plugin),
    ):
        if value is not None:
            job[key] = value

    # Only persist reasoning_effort when explicitly set, so existing jobs stay
    # byte-identical (absent key => the scheduler falls back to config.yaml
    # agent.reasoning_effort, the pre-existing behaviour).
    if normalized_reasoning_effort is not None:
        job["reasoning_effort"] = normalized_reasoning_effort
    if flagship_reason:
        job["allow_flagship_reason"] = flagship_reason
    if pin_sub_reason and pin_sub_reason.strip():
        job["model_repin_reason"] = pin_sub_reason.strip()  # the reason key that travels with a job's route
    _apply_a_lane_default_fallback(job)
    _require_pin_reason(job, pin_sub_reason, asked=asked)
    if job["enabled"]:
        _run_cron_write_guard(job, "create")

    with _jobs_lock():
        save_jobs(load_jobs() + [job])
        # Journal INSIDE the same lock the store write took — see the note in
        # save_jobs. Journalled after release, a remover of this same id can
        # append its removal FIRST, inverting the append order the guard reads
        # as causality and turning an intentional removal into a false alarm.
        _journal_created(job)

    if flagship_reason:
        logger.info("flagship override: cron create id=%s model=%s reason=%s", job_id, f["model"], flagship_reason)
    return job


def get_job(job_id: str) -> Optional[dict[str, Any]]:
    """Get a job by ID."""
    job = next((j for j in load_jobs() if j["id"] == job_id), None)
    return _normalize_job_record(job) if job is not None else None


class AmbiguousJobReference(LookupError):
    """Raised when a job name matches more than one job."""

    def __init__(self, ref: str, matches: list[dict[str, Any]]):
        self.ref = ref
        self.matches = matches
        ids = ", ".join(m["id"] for m in matches)
        super().__init__(
            f"Job name '{ref}' is ambiguous — matches {len(matches)} jobs: {ids}. "
            f"Use the job ID instead.")


def resolve_job_ref(ref: str) -> Optional[dict[str, Any]]:
    """Resolve an ID or name to a job record. Exact ID wins, then case-insensitive name; an
    ambiguous name raises AmbiguousJobReference rather than silently picking one."""
    if not ref:
        return None
    jobs = load_jobs()
    by_id = next((j for j in jobs if j["id"] == ref), None)
    if by_id is not None:
        return _normalize_job_record(by_id)
    ref_lower = ref.lower()
    name_matches = [j for j in jobs if (j.get("name") or "").lower() == ref_lower]
    if not name_matches:
        return None
    if len(name_matches) > 1:
        raise AmbiguousJobReference(ref, [_normalize_job_record(j) for j in name_matches])
    return _normalize_job_record(name_matches[0])


def list_jobs(include_disabled: bool = False) -> list[dict[str, Any]]:
    """List all jobs, optionally including disabled ones."""
    jobs = [_normalize_job_record(j) for j in load_jobs()]
    if not include_disabled:
        jobs = [j for j in jobs if j.get("enabled", True)]
    try:
        from cron.executions import latest_executions, live_executions

        ids = [job.get("id", "") for job in jobs]
        latest, live = latest_executions(ids), live_executions(ids)
    except Exception:
        latest, live = {}, {}
    for job in jobs:
        job["latest_execution"] = latest.get(job.get("id", ""))
        job["live_execution"] = live.get(job.get("id", ""))
    return jobs


def _slot_for_current_id(model: Any, provider: Any) -> Any:
    """Slot aliases P6 (t_efde9d1a): a job model that is exactly a slot's CURRENT id on a lane
    that serves it is stored as the slot (``gpt-6.2-sol`` -> ``sol``), so a rollout moves the job
    with no sweep. The tool and CLI confirmation say so (``model_canonicalised``)."""
    if not isinstance(model, str) or not model:
        return model
    from hermes_cli.model_registry import slot_canonicalise

    stored, note = slot_canonicalise(model, provider if isinstance(provider, str) else None)
    if note:
        logger.info("cron: model %s", note)
    return stored


def _require_known_job_route(
    model: Any, provider: Any, fallback: Any = None, *, force_model_reason: Optional[str] = None,
) -> None:
    """Refuse a primary or fallback-chain model the lane's live list does not serve.

    Cron 6c0e2279b47e (2026-10-11) was minted with ``claude-sonnet-4-8`` as its primary
    AND in its fallback chain; the lane serves ``claude-sonnet-5-5``. Every entry of a
    chain is a route the job may fire on, so each is checked exactly like the primary.
    A lane whose list cannot be read is admitted (unverifiable), never guessed at.
    """
    from hermes_cli.model_registry import require

    if model:
        require(provider, model, force_reason=force_model_reason, flag="--force-model")
    entries = [fallback] if isinstance(fallback, dict) else (fallback if isinstance(fallback, list) else [])
    for entry in entries:
        if isinstance(entry, dict) and entry.get("model"):
            require(entry.get("provider"), entry.get("model"), force_reason=force_model_reason,
                    flag="--force-model")


def _require_pin_reason(job: dict[str, Any], reason: Any, before: Optional[dict[str, Any]] = None,
                        *, asked: tuple[Any, Any]) -> None:
    """Refuse a route this write adds that pins one Claude seat with no stated reason. ``asked`` is the
    ``(model, provider)`` the caller wrote, before the store resolved it."""
    from hermes_cli.model_policy import pinned_job_route_error

    error = pinned_job_route_error(job, reason, before, asked=asked)
    if error:
        raise ValueError(error)


def _pin_fallback_reasoning_effort(chain: Any, effort: str) -> Any:
    """Copy of a job ``fallback`` chain with every EXPLICIT per-entry
    ``reasoning_effort`` set to ``effort``; ``None`` when nothing changes.

    Accepts the list form and the single-dict form the scheduler accepts
    (``cron/scheduler.py`` job-chain resolution). Entries with no effort are
    left as-is: they already inherit the job pin at fallback time.
    """
    single = isinstance(chain, dict)
    entries = [chain] if single else chain
    if not isinstance(entries, list):
        return None
    out, changed = [], False
    for entry in entries:
        if (
            isinstance(entry, dict)
            and str(entry.get("reasoning_effort") or "").strip()
            and entry.get("reasoning_effort") != effort
        ):
            entry = {**entry, "reasoning_effort": effort}
            changed = True
        out.append(entry)
    if not changed:
        return None
    return out[0] if single else out


def _reject_terminal_activation(job: dict[str, Any], updated: dict[str, Any], job_id: str) -> None:
    """A genuinely terminal job cannot be reactivated through update_job (use cron resume)."""
    if (
        is_terminal_job(job)
        and not _is_recoverable_error_job(job)
        and (
            updated.get("state") not in {"completed", "error"}
            or updated.get("enabled") is True
            or updated.get("next_run_at") is not None
        )
    ):
        raise ValueError(
            f"Cannot activate terminal cron job '{job.get('name', job_id)}' "
            "through update_job; use cron resume --run-now or --at.")


def _normalize_job_updates(job: dict[str, Any], updates: dict[str, Any]) -> None:
    """Normalize updates in place like create_job; invalid values raise BEFORE the merge. ``repeat``
    accepts the stored dict or a bare value (coerced, completed counter preserved)."""
    for key, norm in _UPDATE_FIELD_NORMALIZERS.items():
        if key in updates:
            updates[key] = norm(updates[key])
    if updates.get("env") is not None:
        # Only a script child receives `env` (cron/job_env.py); an agent turn never does.
        from cron.job_env import job_env_error
        env_err = job_env_error(updates["env"])
        if env_err:
            raise ValueError(env_err)
        merged = {**job, **updates}
        if updates["env"] and not (merged.get("script") or merged.get("monitor_script")):
            raise ValueError("cron job env reaches only the job's script or monitor_script; "
                             "this job has neither, so env would do nothing")
    if "repeat" in updates:
        _rp = updates["repeat"]
        completed = (job.get("repeat") or {}).get("completed", 0)
        if isinstance(_rp, dict):
            _rp = dict(_rp)
            _rp["times"] = normalize_repeat_value(_rp.get("times"))
            _rp.setdefault("completed", completed)
            updates["repeat"] = _rp
        else:
            updates["repeat"] = {"times": normalize_repeat_value(_rp), "completed": completed}


def _rederive_repeat_for_schedule_change(
    job: dict[str, Any], updates: dict[str, Any]
) -> None:
    """Re-derive the ``repeat`` default when a schedule update flips the kind.

    ``create_job`` derives it from the schedule kind (once -> 1, recurring -> forever); the update
    path must honour the same contract, otherwise a one-shot turned recurring keeps its ``times=1``
    budget and retires after one fire, while a recurring job turned one-shot never completes. An
    explicit ``repeat`` in the same update wins; a same-kind schedule edit leaves ``repeat`` alone.
    """
    if "schedule" not in updates or "repeat" in updates:
        return
    new_schedule = updates["schedule"]
    if isinstance(new_schedule, str):
        new_schedule = parse_schedule(
            new_schedule, timezone=updates.get("timezone", job.get("timezone")))
        updates["schedule"] = new_schedule
    old_kind = (job.get("schedule") or {}).get("kind")
    new_kind = new_schedule.get("kind")
    if old_kind == new_kind:
        return
    repeat = dict(job.get("repeat") or {})
    times = repeat.get("times")
    if new_kind == "once" and times is None:
        repeat["times"] = 1
    elif new_kind != "once" and old_kind == "once" and times == 1:
        repeat["times"] = None
    else:
        return
    repeat.setdefault("completed", 0)
    updates["repeat"] = repeat


def _apply_schedule_update(updated: dict[str, Any], updates: dict[str, Any], job_id: str) -> None:
    """Parse a string schedule, refresh ``schedule_display`` and (unless paused) ``next_run_at``."""
    updated_schedule = updated["schedule"]
    if isinstance(updated_schedule, str):
        updated_schedule = parse_schedule(updated_schedule, timezone=updated)
        updated["schedule"] = updated_schedule
    updated["schedule_display"] = updates.get(
        "schedule_display", updated_schedule.get("display", updated.get("schedule_display")))
    if updated.get("state") != "paused":
        updated["next_run_at"] = _next_run_or_reject_past_oneshot(
            updated_schedule, updated.get("name", job_id), updated_schedule, "update ",
            updated.get("timezone"))
        _stamp_next_run_expr(updated)


def _stamp_next_run_expr(record: dict[str, Any]) -> None:
    """Record the cron expr a next_run_at was just computed from, so the due scan's expr-change
    guard (_reanchor_changed_cron_expr) does not re-anchor past that fresh slot (Prism
    b423c60e6753). Only callers that compute the slot from the current schedule stamp; a
    definition-only reload keeps the old stamp and is re-anchored by the scan."""
    schedule = record.get("schedule") or {}
    if schedule.get("kind") == "cron" and schedule.get("expr") and record.get("next_run_at"):
        record[NEXT_RUN_EXPR_KEY] = schedule["expr"]


def _fill_missing_next_run(updated: dict[str, Any]) -> None:
    """An enabled, unpaused record must never persist without ``next_run_at`` (it would never fire).
    """
    if (
        not updated.get("enabled", True)
        or updated.get("state") == "paused"
        or updated.get("next_run_at")
    ):
        return
    next_run = compute_next_run(updated["schedule"], timezone=updated.get("timezone"))
    if next_run is None and updated["schedule"].get("kind") == "once":
        run_at = updated["schedule"].get("run_at", "unknown")
        raise ValueError(
            f"Requested one-shot time {run_at} is in the past "
            f"(grace window: {ONESHOT_GRACE_SECONDS}s) and cannot be scheduled.")
    updated["next_run_at"] = next_run
    _stamp_next_run_expr(updated)


def update_job(job_id: str, updates: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Update a job by ID, refreshing derived schedule fields when needed."""
    # ``id`` is a path component under OUTPUT_DIR — changing it would leak path-escape values.
    bad_fields = _IMMUTABLE_JOB_FIELDS.intersection(updates or {})
    if bad_fields:
        raise ValueError(f"Cron job field(s) cannot be updated: {', '.join(sorted(bad_fields))}")

    def apply(jobs, i, job):
        drop_unchanged_schedule(job, updates)
        _rederive_repeat_for_schedule_change(job, updates)
        _normalize_job_updates(job, updates)
        if updates.get("reasoning_effort") is not None and "fallback" not in updates:
            # The pin must govern the job's OWN fallback chain too: an entry with an
            # explicit ``reasoning_effort`` overrides the pin on the fallback turn
            # (chat_completion_helpers #21256), so `cron edit --reasoning-effort low`
            # used to leave xhigh fallbacks running xhigh (t_ef1ba08b). Setting a pin
            # rewrites explicit entry values; entries without one already inherit.
            # Clearing (None) leaves entries alone; the CLI reports them.
            _fb = _pin_fallback_reasoning_effort(job.get("fallback"), updates["reasoning_effort"])
            if _fb is not None:
                updates["fallback"] = _fb
        _apply_pin_update(job, updates)

        # Resolve a config `model.aliases` key / `provider/model` pair the same way
        # create_job does, so `cron edit --model grok` cannot re-introduce a raw alias
        # the create path just eliminated.
        _pre_resolution_provider = (
            updates["provider"] if "provider" in updates else job.get("provider")
        )
        asked = (updates.get("model"), updates.get("provider"))
        if resolve_model_update(job, updates) and not str(updates.get("allow_flagship_reason") or "").strip():
            updates["allow_flagship_reason"] = _AUTO_PIN_FLAGSHIP_REASON
        if isinstance(updates.get("model"), str) and updates["model"].strip():
            from hermes_cli.model_policy import validate_worker_model

            updates["allow_flagship_reason"] = validate_worker_model(
                updates["model"], allow_flagship_reason=updates.get("allow_flagship_reason")
            )

        merged = {**job, **updates}
        aligned = _apply_skill_fields(merged)  # a malformed stored value raises here, before the save
        # Without a named skill the fill would be an edit of the tracked jobs.json.
        updated = aligned if {"skill", "skills"}.intersection(updates) else merged
        # A legacy row persisted before this guard may still hold "auto"; any update of
        # it heals the MERGED record so the write cannot carry the sentinel forward
        # (e.g. a no_agent=False flip).
        if _is_auto_model_sentinel(updated.get("model")):
            _am, _ap, _pinned = _resolve_auto_model_sentinel(
                updated.get("model"), updated.get("provider"), updated.get("no_agent")
            )
            _am, _ap = _resolve_stored_model_pair(_am, _ap)
            from hermes_cli.model_policy import validate_worker_model

            _reason = validate_worker_model(
                _am,
                allow_flagship_reason=(
                    updated.get("allow_flagship_reason")
                    or (_AUTO_PIN_FLAGSHIP_REASON if _pinned else None)
                ),
            )
            updated["model"] = _am
            updated["provider"] = _ap
            if _reason:
                updated["allow_flagship_reason"] = _reason
        _revalidate_resolved_provider(
            _pre_resolution_provider, updated.get("provider"), updated.get("base_url")
        )
        if "allow_flagship_reason" in updates and "model" not in updates:
            from hermes_cli.model_policy import validate_worker_model

            validate_worker_model(
                updated.get("model"),
                allow_flagship_reason=updated.get("allow_flagship_reason"),
            )

        if {"model", "provider", "fallback"}.intersection(updates):
            # The merged route (primary + every chain entry) must be one the lanes serve;
            # a chain derived or edited onto an unknown primary is just as dead (t_d564a8dd).
            _force = updates.pop("force_model_reason", None)
            _require_known_job_route(
                updated.get("model"), updated.get("provider"), updated.get("fallback"),
                force_model_reason=_force,
            )
            updated.pop("force_model_reason", None)
            if "model" in updates and not str(_force or "").strip():  # --force-model keeps the literal
                updated["model"] = _slot_for_current_id(updated.get("model"), updated.get("provider"))
        _require_pin_reason(updated, updates.get("model_repin_reason"), job, asked=asked)
        _reject_terminal_activation(job, updated, job_id)
        # Re-check on the MERGED record; scoped to changed fields so legacy records keep loading.
        if {"monitor_script", "monitor_url", "no_agent", "script"}.intersection(updates):
            _validate_job_mode_invariants(
                updated.get("monitor_script") or None,
                updated.get("monitor_url") or None,
                bool(updated.get("no_agent")),
                _normalize_job_optional_text(updated.get("script")))
        if any(k in updates for k in _PAYLOAD_FIELDS) and job_payload_is_empty(_apply_skill_fields(updated)):
            raise ValueError(EMPTY_PAYLOAD_ERROR)
        if {"timezone", "grace_minutes"}.intersection(updates):
            validate_schedule_knobs(
                updated.get("schedule") or {}, updated.get("timezone"),
                updated.get("grace_minutes"))
            jobs_time.prune_inherited_knobs(updated)
        if "jitter_seconds" in updates:
            jobs_time.prune_inherited_knobs(updated)
        if "schedule" in updates:
            _apply_schedule_update(updated, updates, job_id)
            updated["next_run_at"] = extra_fire.edited_slot(job, updated, _hermes_now())
            # next_run_at now follows the new schedule; a stale quota_hold_until would only shield
            # the record from the stale-error re-arm while no longer describing where it is
            # parked. The next fire re-parks (with a fresh notice) if the window is still closed.
            from cron.quota_hold import preserve_on_edit, unpark
            if not preserve_on_edit(job, updated):
                unpark(updated)
        elif "timezone" in updates and updated.get("state") != "paused":
            # The instant on file was computed in the OLD zone; leaving it would make the new
            # zone fire it at the wrong wall clock (or skip it). Only overwrite when the new
            # zone can compute one (a past one-shot keeps its recorded instant).
            recomputed = compute_next_run(
                updated["schedule"], timezone=updated.get("timezone"))
            if recomputed is not None:
                updated["next_run_at"] = recomputed
        if {"schedule", "next_run_at", "enabled", "state", "timezone"}.intersection(updates):
            # An explicit schedule/lifecycle rewrite supersedes any occurrence the dispatcher
            # left unclaimed — pause/resume/edit must not resurrect a slot from before the edit.
            updated.pop("pending_slot", None)
        _fill_missing_next_run(updated)
        _reject_terminal_activation(job, updated, job_id)
        if updated.get("enabled", True) and _CRON_WRITE_GUARD_FIELDS.intersection(updates):
            _run_cron_write_guard(updated, "update")
        jobs[i] = updated
        save_jobs(jobs)
        _journal_toggled(job.get("enabled", True), updated)
        _journal_repaused(job, updated)
        _journal_updated(job, updated)
        if updates.get("allow_flagship_reason"):
            logger.info("flagship override: cron update id=%s model=%s reason=%s", job_id, updated.get("model"), updates["allow_flagship_reason"])
        return _normalize_job_record(updated)

    with route_lists_read_first(job_id, updates):
        return _with_job(job_id, apply)


def pause_job(job_id: str, reason: Optional[str] = None, *,
              skip_missed: bool = False) -> Optional[dict[str, Any]]:
    """Pause a job without deleting it. Accepts a job ID or name.

    ``skip_missed`` (a transfer's copy, whose occurrences belong to the computer it came from):
    the first resume starts at the next future occurrence instead of keeping an overdue one.

    A job that has finished has nothing to pause. Saying so here keeps the caller from the
    terminal-activation guard in ``update_job``, whose message is about resuming and which a
    surface that does not expect it turned into a 500.
    """
    job = resolve_job_ref(job_id)
    if not job:
        return None
    if is_terminal_job(job) and not _is_recoverable_error_job(job):
        raise ValueError(
            f"Cannot pause '{job.get('name', job['id'])}': it has finished and has no scheduled "
            "runs left.")
    # Never write a silent disable: enabled=false with no reason reads as "forgotten" to every
    # audit, and a caller who paused "until X lands" has nothing left to remind it (t_6b72ef98).
    # A reasonless pause still names its caller: a bare pid in the journal is untraceable (t_9da8a02b).
    reason = (reason or "").strip()
    if not reason:
        from cron.lifecycle_journal import caller_attribution

        reason = (f"Paused with no reason given by {caller_attribution()}; "
                  f"resume with `hermes cron resume {job['id']}`.")
    return update_job(job["id"], {
        "enabled": False,
        "state": "paused",
        "paused_at": _hermes_now().isoformat(),
        "paused_reason": reason,
        **({SKIP_MISSED_ON_RESUME: True} if skip_missed else {}),
    })


def resume_job(job_id: str) -> Optional[dict[str, Any]]:
    """Resume a paused job. Accepts a job ID or name.

    A recurring job paused across one of its slots must not lose that slot silently: the stored
    ``next_run_at`` (already past) survives resume as the due instant, and the ordinary late /
    catch-up / ``cron.catch_up_missed`` policy in the due scan decides what happens to it — one
    fire or a logged skip, never a silent re-anchor past it (#113603). One-shots and future
    instants recompute from now as before.
    """
    job = resolve_job_ref(job_id)
    if not job:
        return None
    stored_next = job.get("next_run_at")
    stored_dt = _parse_aware(stored_next) if stored_next else None
    skip_missed = bool(job.get(SKIP_MISSED_ON_RESUME))
    kept_elapsed = (
        job["schedule"].get("kind") in {"cron", "interval"}
        and not skip_missed
        and stored_dt is not None
        and _instant_at_or_before(stored_dt, _hermes_now())
    )
    if kept_elapsed:
        next_run_at = stored_next
        logger.info(
            "Job '%s' resumed with occurrence %s that elapsed while paused kept due; the next "
            "tick fires it (late/catch-up) or logs the skip.",
            job.get("name", job["id"]), stored_next)
    else:
        next_run_at = compute_next_run(job["schedule"], timezone=job.get("timezone"))
    next_dt = _parse_aware(next_run_at) if next_run_at else None
    if job["schedule"].get("kind") == "once" and (next_run_at is None or (
            skip_missed and next_dt is not None and _instant_at_or_before(next_dt, _hermes_now()))):
        run_at = job["schedule"].get("run_at", "unknown")
        raise ValueError(
            f"Cannot resume: one-shot time {run_at} is in the past "
            f"(grace window: {0 if skip_missed else ONESHOT_GRACE_SECONDS}s) and will never fire.")
    updates = {
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "next_run_at": next_run_at,
        **({SKIP_MISSED_ON_RESUME: None, SKIP_MISSED_RESUMED_AT: _hermes_now().isoformat()}
           if skip_missed else {}),
    }
    # Stamp whenever the slot was recomputed, even if it equals the stored one (Prism
    # f2c55d45349b); only the kept elapsed slot keeps the stamp of the expr that computed it.
    if not kept_elapsed:
        fresh = {"schedule": job["schedule"], "next_run_at": next_run_at}
        _stamp_next_run_expr(fresh)
        if NEXT_RUN_EXPR_KEY in fresh:
            updates[NEXT_RUN_EXPR_KEY] = fresh[NEXT_RUN_EXPR_KEY]
    return update_job(job["id"], updates)


def trigger_job(job_id: str, extra_prompt: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Schedule a job for the next tick (ID or name). ``extra_prompt`` is stamped as
    ``manual_run_prompt`` for that single fire only; ``mark_job_run`` clears it."""
    job = resolve_job_ref(job_id)
    if not job:
        return None
    if is_terminal_job(job):
        name = job.get("name", job_id)
        raise ValueError(
            f"Cannot run: job '{name}' is {job.get('state')} (terminal). "
            f"Create a new occurrence with 'hermes cron resume {name} "
            "--run-now' or '--at <ISO-8601>'.")
    manual_run_at = _hermes_now().isoformat()
    return update_job(job["id"], {
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "next_run_at": manual_run_at,
        # Run-now intent, so cron expression/TZ repair guards don't treat it as stale state; the
        # overwritten slot comes back at claim time (an extra fire, cron/extra_fire.py).
        "manual_run_at": manual_run_at, extra_fire.RESTORE_KEY: extra_fire.restore_target(job),
        "manual_run_prompt": (extra_prompt or None),
        **({SKIP_MISSED_ON_RESUME: None} if job.get(SKIP_MISSED_ON_RESUME) else {}),
    })


# Restart re-queue (t_1f4598ad). A gateway restart whose drain outlives the
# shutdown budget SIGTERMs in-flight cron scripts (terminate_running_scripts);
# the run is recorded as ``Script exited with code -15`` and, for a daily job,
# stays last_status=error for a whole day. The dying process stamps this
# marker AFTER its own completion bookkeeping; the next scheduler to scan the
# job (the restarted gateway) converts it into a single run-now fire.
# mark_job_run never touches the marker, so the interrupted run's own
# last_status/next_run_at write cannot erase it.
RESTART_REQUEUE_KEY = "restart_requeue"
RESTART_REQUEUE_COUNT_KEY = "restart_requeue_count"
# Re-fires allowed per streak without a successful run: a re-fire that is
# itself killed by another restart is NOT re-queued again.
RESTART_REQUEUE_MAX = 1
# A marker older than this is dropped instead of fired (job paused across the
# restart, gateway down for a day): same window as the one-shot restart
# catch-up default.
RESTART_REQUEUE_MAX_AGE_SECONDS = DEFAULT_ONESHOT_CATCHUP_SECONDS
# One restart kills every in-flight script at once, so the next boot scan
# consumes all their markers together. Firing them all in the same second
# stacks the heavy ones (2026-09-30 09:28:43: fleet-config-lint +
# fleet-upstream-leak-lint re-fired 71 ms apart -> Studio load1=67). The n-th
# re-fire in one scan is deferred n * this many seconds; the first fires now.
RESTART_REQUEUE_STAGGER_S = 300
# t_fa0b5cff: a row may ask the script runner's code-skew drain to let its in-flight run finish
# instead of terminating it at the drain's bound (``lanes.skew_drain_max_s``), for at most this many
# seconds of run time (from the run's start). Past it the run is cut like any other (one re-fire).
DRAIN_FINISH_KEY = "drain_finish_s"


def drain_finish_seconds(job: Optional[dict[str, Any]]) -> Optional[int]:
    """The row's positive ``drain_finish_s`` as int seconds, else None (today's bounded drain)."""
    raw = (job or {}).get(DRAIN_FINISH_KEY)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 else None


def restart_refire_refusal(
    job: Optional[dict[str, Any]], *, run_counted: bool = True, skew_cut: bool = False) -> Optional[str]:
    """Why a restart re-fire of ``job`` would not happen, or None when it would.

    The ONE predicate behind ``request_restart_requeue`` and the script runner's bounded skew drain
    (t_c15baa4b). ``run_counted``: whether the killed run is already in ``repeat.completed``
    (True after ``mark_job_run``; False for a run still in flight, which ``mark_job_run`` will
    count). A job on its final finite repetition is retired by that count (enabled=False,
    state=completed), so a marker on it would never fire (Prism cd1ea5071578).
    ``skew_cut``: cut by a deploy, which has its own bound (``cron/skew_cuts.py``), not this count.
    """
    if job is None:
        return "unknown job"
    if job.get("enabled") is False:
        return "disabled"  # a paused/retired job's re-fire never runs (Prism 9b45f30f3479)
    schedule = job.get("schedule")
    kind = schedule.get("kind") if isinstance(schedule, dict) else None
    if kind not in {"cron", "interval"}:
        return "not recurring"
    if not skew_cut and int(job.get(RESTART_REQUEUE_COUNT_KEY) or 0) >= RESTART_REQUEUE_MAX:
        return "re-fire spent"
    repeat = job.get("repeat")
    times = repeat.get("times") if isinstance(repeat, dict) else None
    if isinstance(times, int) and times > 0:
        completed = int(repeat.get("completed") or 0) + (0 if run_counted else 1)
        if completed >= times:
            return "final repetition"
    return None


def request_restart_requeue(job_id: str, reason: str) -> bool:
    """Persist a one-shot re-fire request for a run killed by a gateway restart.

    Returns True when the marker was written. Refuses (False) for unknown or
    non-recurring jobs, a job whose repeat limit the killed run reached, and once
    ``RESTART_REQUEUE_MAX`` re-fires have been spent without an intervening
    successful run (``restart_refire_refusal``). A run cut by the code-skew drain neither checks
    nor spends that count; its recorded outcome says whether it is re-fired (``cron/skew_cuts.py``).
    """
    with _jobs_lock():
        jobs = load_jobs()
        for job in jobs:
            if job.get("id") != job_id:
                continue
            cut = skew_cuts.open_cut(job)
            if cut and not cut.get("refire"):
                return False
            refusal = restart_refire_refusal(job, run_counted=True, skew_cut=bool(cut))
            count = int(job.get(RESTART_REQUEUE_COUNT_KEY) or 0)
            if refusal == "re-fire spent":
                logger.warning(
                    "cron.restart_requeue.refused job='%s' id=%s — already "
                    "re-queued %d time(s) without a successful run",
                    job.get("name", job_id), job_id, count,
                )
                return False
            if refusal is not None:
                return False
            if not cut:
                job[RESTART_REQUEUE_COUNT_KEY] = count + 1
            job[RESTART_REQUEUE_KEY] = {
                "at": _hermes_now().isoformat(),
                "reason": str(reason or "")[:500],
            }
            save_jobs(jobs)
            return True
    return False


def _apply_restart_requeue(
    job: dict[str, Any],
    raw_jobs: list[dict[str, Any]],
    now: datetime,
    fired_this_scan: Optional[list[Any]] = None,
) -> bool:
    """Turn a pending restart re-queue marker into a run-now fire.

    Mutates ``job`` (scan copy) and its ``raw_jobs`` record in place. Uses the
    same ``next_run_at == manual_run_at`` shape as ``trigger_job`` so the
    cron-expression / TZ / stale-grace guards treat it as an explicit run-now.
    ``fired_this_scan`` is the due scan's list of re-fires so far: the n-th
    one is stamped ``now + n * RESTART_REQUEUE_STAGGER_S`` instead of now.
    Returns True when storage needs saving.
    """
    marker = job.get(RESTART_REQUEUE_KEY)
    if not marker:
        return False
    interrupted = occurrence_store.active_row(job, state="interrupted")
    raw = next((rj for rj in raw_jobs if rj.get("id") == job.get("id")), None)
    job.pop(RESTART_REQUEUE_KEY, None)
    if raw is not None:
        raw.pop(RESTART_REQUEUE_KEY, None)
    try:
        at = marker.get("at")
        if interrupted and interrupted.updated_at == _occ_instant(at):
            at = interrupted.updated_at
        stamped = _ensure_aware(datetime.fromisoformat(str(at)))
        age = (now - stamped).total_seconds()
    except (AttributeError, TypeError, ValueError):
        age = None
    name = job.get("name", job.get("id", "?"))
    if age is None or age > RESTART_REQUEUE_MAX_AGE_SECONDS:
        logger.warning(
            "cron.restart_requeue.expired job='%s' id=%s — dropping re-queue "
            "marker (age=%s)", name, job.get("id"), age,
        )
        return True
    slot = 0
    if fired_this_scan is not None:
        slot = len(fired_this_scan)
        fired_this_scan.append(job.get("id"))
    delay_s = slot * RESTART_REQUEUE_STAGGER_S
    # Never defer past the job's own next natural occurrence (t_f1302096): the stamp replaces
    # next_run_at, so slot 26 parked an every-1m job for 2h10m. The stagger only spreads jobs
    # whose period is longer than their slot delay.
    natural = _parse_aware(compute_next_run(
        job.get("schedule") or {}, now.isoformat(), timezone=job.get("timezone")) or "")
    if natural is not None and natural > now:
        delay_s = min(delay_s, int((natural - now).total_seconds()))
    stamp = (now + timedelta(seconds=delay_s)).isoformat()
    for record in (job, raw):
        if record is not None:
            record["next_run_at"] = stamp
            record["manual_run_at"] = stamp
            if interrupted:
                # As for a queued run-now, defer advance until claim. No extra
                # scheduled slot to restore: this re-fire still spends its budget.
                record[extra_fire.RESTORE_KEY] = None
    logger.warning(
        "cron.restart_requeue.fire job='%s' id=%s — previous run was killed by "
        "a gateway restart (%s); firing once at %s (stagger %ds, slot %d)",
        name, job.get("id"), str(marker.get("reason") or "")[:200],
        stamp, delay_s, slot,
    )
    return True


def _claim_is_live(claim: Any, now: datetime, ttl_seconds: float) -> bool:
    """True for a well-formed claim aged within ``[0, ttl)`` whose owner is not provably dead:
    future-dated (clock/TZ skew) or malformed claims count as stale so they can never wedge a
    job, and a same-host owner pid that has exited releases the claim immediately instead of
    after the TTL (a killed ``hermes cron run`` otherwise blocks the next manual run for the
    full window with "already being fired")."""
    if not isinstance(claim, dict) or not claim.get("at"):
        return False
    claimed_at = _parse_aware(claim["at"])
    if claimed_at is None or not (0 <= _elapsed_seconds(now, claimed_at) < ttl_seconds):
        return False
    return not _claim_owner_is_dead(claim)


def live_fire_claim_owner(job: Optional[dict[str, Any]]) -> Optional[str]:
    """Owner of the job's fire_claim when it is a live run (fresh and owner not provably dead)."""
    claim = job.get("fire_claim") if isinstance(job, dict) else None
    if not isinstance(claim, dict) or not _claim_is_live(claim, _hermes_now(), FIRE_CLAIM_TTL_SECONDS):
        return None
    return str(claim.get("by") or "") or None


_REARM_RECURRING_ERROR = (
    "Cannot re-arm recurring jobs: re-arm is one-shot-only; use plain resume or cron run."
)


def rearm_oneshot(job_id: str, run_at: Any) -> Optional[dict[str, Any]]:
    """Re-arm a completed one-shot as an explicit new occurrence."""
    job_ref = resolve_job_ref(job_id)
    if not job_ref:
        return None
    if isinstance(run_at, datetime):
        run_at = run_at.isoformat()
    parsed_schedule = parse_schedule(str(run_at), timezone=job_ref)
    if parsed_schedule.get("kind") != "once":
        raise ValueError(_REARM_RECURRING_ERROR)
    next_run_at = compute_next_run(parsed_schedule, timezone=job_ref.get("timezone"))
    if next_run_at is None:
        raise _oneshot_past_grace_error(parsed_schedule.get("run_at") or run_at)

    def apply(jobs, _i, job):
        now = _hermes_now()
        if _claim_is_live(job.get("run_claim"), now, _oneshot_run_claim_ttl_seconds()):
            raise ValueError("Cannot re-arm one-shot over a live run claim.")
        if _claim_is_live(job.get("fire_claim"), now, FIRE_CLAIM_TTL_SECONDS):
            raise ValueError("Cannot re-arm one-shot over a live fire claim.")
        if job.get("schedule", {}).get("kind") != "once":
            raise ValueError(_REARM_RECURRING_ERROR)
        repeat = job.get("repeat") or {}
        repeat["completed"] = 0
        was_enabled = job.get("enabled", True)
        job.update(
            schedule=parsed_schedule, schedule_display=parsed_schedule.get("display", str(run_at)),
            repeat=repeat, run_claim=None, fire_claim=None)
        _activate_job_record(job)
        job["next_run_at"] = next_run_at
        save_jobs(jobs)
        _journal_toggled(was_enabled, job, reason="rearmed")
        return _normalize_job_record(job)

    return _with_job(job_ref["id"], apply)


def remove_job(job_id: str) -> bool:
    """Remove a job by ID or name."""
    job = resolve_job_ref(job_id)
    if not job:
        return False
    canonical_id = job["id"]
    with _jobs_lock():
        jobs = load_jobs()
        original_len = len(jobs)
        jobs = [j for j in jobs if j["id"] != canonical_id]
        if len(jobs) == original_len:
            return False
        # Resolve BEFORE saving so a legacy unsafe ID fails closed without a half-applied removal.
        job_output_dir = _job_output_dir(canonical_id)
        save_jobs(jobs, removed_ids={canonical_id})
        marker = _self_removal_delivery.get()
        if marker is not None and marker.job_id == canonical_id:
            marker.removed = True
        else:  # someone else removed it: its live run must stop, not burn tokens to a discard
            cancel_job_run(canonical_id, reason="job removed while running")
        if job_output_dir.exists():
            shutil.rmtree(job_output_dir)
        try:
            from cron.notepad import clear_notepad
            clear_notepad(canonical_id)
        except Exception:
            logger.debug("Failed to clear notepad for removed job %s", canonical_id, exc_info=True)
        # Prune the fire-fence lock entry so the registry doesn't grow monotonically.
        _fence_key = f"{_current_cron_store().cron_dir.resolve()}::{canonical_id}"
        with _fire_fence_locks_guard:
            _fire_fence_locks.pop(_fence_key, None)
        return True


def cancel_job_run(job_id: str, reason: Optional[str] = None) -> dict[str, Any]:
    """Stop the job's live run (if any); its schedule is untouched. See ``cron.cancellation``."""
    from cron.cancellation import cancel_run

    return cancel_run(job_id, reason=reason)


def _set_alert_flag(job_id: str, field: str, value: bool) -> bool:
    """Set/clear a persisted alert-dedup marker (alert exactly once until the condition heals;
    survives restarts) and return the PRIOR value. Field: ``preflight_alerted`` (blocked config).

    The marker records that the operator was already alerted about this job's condition, so the scheduler
    alerts exactly once and stays silent on subsequent ticks until the condition heals (same alert-once
    shape as the dead-pin auto-pause in #73506).
    """
    def apply(jobs, _i, job):
        prior = bool(job.get(field))
        if value:
            job[field] = True
        else:
            job.pop(field, None)
        if prior != value:
            save_jobs(jobs)
        return prior

    return _with_job(job_id, apply, False)


def mark_preflight_alerted(job_id: str) -> bool:
    """Mark the job as preflight-alerted; return True if it already was."""
    return _set_alert_flag(job_id, "preflight_alerted", True)


def clear_preflight_alerted(job_id: str) -> None:
    """Clear the preflight alert-dedup marker (config validates again)."""
    _set_alert_flag(job_id, "preflight_alerted", False)


def note_fire_forward_failure(job_id: str, detail: str) -> bool:
    """Durably record (as ``last_fire_error``) that a scheduled fire could not be handed to the
    runner — written by the dashboard fire webhook when the loopback forward fails. Without it
    the miss is invisible (no execution row, last_status only covers started runs); mark_job_run
    clears it."""
    def apply(jobs, _i, job):
        job["last_fire_error"] = {
            "at": _hermes_now().isoformat(), "detail": (jobs_error_text.sanitize_persisted_error(str(detail or "")) or "")[:500]}
        save_jobs(jobs)
        return True

    return _with_job(job_id, apply, False)


def running_outcome(job: dict[str, Any], error: Optional[str]) -> Optional[run_outcome.RunOutcome]:
    """The outcome of *job*'s run in progress, which failed with *error*; outside a run, *error* parsed."""
    run_outcome.stamp_job(run := {"id": job.get("id")})
    return run_outcome.from_row(run.get("last_outcome"), error)


def is_deferred_exit(error: Optional[str], outcome: Optional[run_outcome.RunOutcome] = None) -> bool:
    """True when *error* is the script runner's rc 76 (house DEFERRED: the job did not run).
    One rule for the run record (last_status "deferred") and the failure pager (no page)."""
    exited = script_exit(error, outcome)
    return exited is not None and exited.exit_code == run_outcome.DEFERRED_RC


def is_declared_findings_exit(job: dict[str, Any], error: Optional[str]) -> bool:
    """True when a no_agent run exited on a code its row declares in ``findings_rc`` (int or list):
    the job found something AND paged it itself (hermes-home scripts/lib/cron_signal_exits.py, written
    into the row by cron-dashboard-refresh). Not a failure for the streak or the failure lane
    (t_ad5e6f81). 1 (any traceback), 2 (blind) and 76 never count; a traceback never counts."""
    exited = script_exit(error, running_outcome(job, error)) if job.get("no_agent") else None
    # The runner graded the whole output; a run settled after a restart has none in its text.
    return exited is not None and (run_outcome.noted(job.get("id")) or run_outcome.from_exit(
        exited.exit_code or 0, error or "", "", findings_rc=job.get("findings_rc"))).kind == "findings"


def _record_run_outcome(
    job: dict[str, Any], success: bool, error: Optional[str], delivery_error: Optional[str],
    status: Optional[str], now: str, *, silent: bool = False,
) -> None:
    """Stamp one completed run onto *job*: status fields, failure streak, alert markers, claims.

    ``silent``: the run produced nothing to show (the agent's ``[SILENT]``, a monitor
    ``no_change`` tick, or an empty/gated script run). The desktop's Bell tray reads it to tell
    results worth surfacing from bookkeeping-only ticks; a later run overwrites it either way.
    """
    _note_occurrence(job.get("id"), finished=success)
    last_outcome = run_outcome.of_job(job)  # before this run's fields replace the last one's
    job["last_run_at"] = now
    job["last_run_silent"] = bool(silent)
    run_outcome.stamp_job(job)
    outcome = run_outcome.from_row(job.get("last_outcome"), error)
    job.pop("manual_run_at", None)
    job.pop("manual_run_restore_at", None)
    # The transient manual-run context is single-fire: the run that just completed consumed it.
    job.pop("manual_run_prompt", None)
    delivery_failed = isinstance(delivery_error, str) and bool(delivery_error.strip())
    # rc 76 is the house DEFERRED exit (hermes-home scripts/lib/cron_exit_contract.py DEFERRED_RC:
    # host in its other OS / outside its window). The job did not run, so it is neither a failure nor a
    # success: last_status "deferred", failure_streak left where it was (t_5c58441f).
    deferred = not success and status is None and is_deferred_exit(error, outcome)
    cancelled = status == "cancelled"  # an operator stop is not a failure
    # Consecutive failures carrying the same error (failure_key: the FINDINGS when printed, t_c7381202) — read (before this write) by
    # the scheduler's repeated-error page gate, which pages a stuck no_agent job once instead
    # of per tick (t_04822736). Any success or changed error resets.
    # Cut by a deploy: no verdict on the job. No streak, no last_failure; it is owed a re-run (t_87765894).
    skew_cut = not success and outcome is not None and outcome.cut_by == "code_skew"
    if success or not error or deferred or cancelled or skew_cut:
        job["error_repeat_streak"] = 0
    elif job.get("last_status") == "error" and (
            failure_key(job.get("last_error"), last_outcome) == failure_key(error, outcome)):
        job["error_repeat_streak"] = int(job.get("error_repeat_streak") or 0) + 1
    else:
        job["error_repeat_streak"] = 1
    job["last_status"] = status or ("deferred" if deferred else (
        "error" if not success else ("delivery_failed" if delivery_failed else "ok")))
    job["last_error"] = None if success or cancelled else persisted_error(error, outcome)
    if success:
        # Healthy run: drop the alert-once dedup markers so a FUTURE break re-alerts, and clear
        # the forward-failure stamp so it only describes CURRENT auto-fire health.
        job.pop("preflight_alerted", None)
        job.pop("last_fire_error", None)
        # A clean run closes the restart re-queue streak (fork, #1301/#1548).
        job.pop(RESTART_REQUEUE_COUNT_KEY, None)
        job["failure_streak"] = 0
    elif not deferred and status is None and is_declared_findings_exit(job, error):
        job["failure_streak"] = 0  # a delivered finding is the monitor working, not failing (t_ad5e6f81)
    elif not deferred and not cancelled and not skew_cut:
        # Consecutive agent-failure streak; delivery failures do NOT count
        # (scheduler._failure_streak_nudge).
        job["failure_streak"] = int(job.get("failure_streak") or 0) + 1
        # Sticky last-failure stamp (#118354): the next success resets last_status and
        # failure_streak, erasing the only job-level trace that a run ever failed, so a monitor
        # sampling jobs.json sees a permanently green job. last_failure survives success (latest
        # failure wins); the recency window is the consumer's call.
        older = job.get("last_failure")
        stamp: dict[str, Any] = {"at": now, "detail": persisted_error(error, outcome) or (status or "run failed")}
        if script_outcome_records.is_recovery_stamp(job) and isinstance(older, dict):
            # Provisional: correct_counted_run_outcome gives the older stamp back if the run did not fail.
            stamp["older"] = {k: v for k, v in older.items() if k != "older"}
        job["last_failure"] = stamp
    if delivery_failed or not (silent or status == "delivery_queued"):  # no send finished yet
        job["last_delivery_error"] = jobs_error_text.sanitize_persisted_error(delivery_error)
    # Clear both claims: the run is over, so the job is claimable again.
    job["fire_claim"] = None
    job.pop("pending_slot", None)
    if job.get("run_claim") is not None:  # keep key absence for legacy records
        job["run_claim"] = None


def _advance_after_run(job: dict[str, Any], now: str, *, ladder_rung: bool = False) -> None:
    """Bump ``repeat.completed`` and recompute ``next_run_at``; retire the record as a terminal
    completion when the repeat limit is reached or a one-shot has no further run.

    ``ladder_rung``: this run re-ran an occurrence that already counted (an unreachable-model
    re-run, ``cron.unreachable_retry.is_retry_run``), so ``repeat.completed`` is left as is."""
    # If no next run, decide whether this is terminal completion (one-shot) or a transient failure
    # (recurring schedule couldn't compute — e.g. 'croniter' missing from the runtime env). Recurring jobs
    # must NEVER be silently disabled: that turns a missing runtime dep into "job completed" and the user's
    # schedule quietly goes off. See issue #16265.
    kind = job.get("schedule", {}).get("kind")
    # One-shot dispatch-limit guard (issue #38758): a finite one-shot claimed via claim_dispatch() but whose
    # tick died before mark_job_run could remove it will have completed >= times while still looking due
    # (last_run_at was never written, so the recovery helper re-armed it). Remove it instead of re-firing.
    repeat = job.get("repeat")
    if repeat:
        times = repeat.get("times")
        finite = times is not None and times > 0
        completed = repeat.get("completed", 0)
        # Count each occurrence once. A ladder re-run's occurrence already counted, and finite
        # one-shots were pre-claimed by claim_dispatch() (completed already incremented); every
        # other run, recurring or direct, gets the increment.
        if not ladder_rung and not (kind == "once" and finite and completed > 0):
            completed += 1
            repeat["completed"] = completed
        if finite and completed >= times:
            # Limit reached: retain a terminal record instead of popping it, so the status just
            # written stays inspectable in `cronjob list`; the retention sweep prunes it later.
            _complete_job_record(job)
            return

    # An interval fire re-arms off the instant it started, not off this finish time (t_b2f58c48).
    fire_at = job.pop(INTERVAL_FIRE_AT_KEY, None)
    tick = bool(job.pop(INTERVAL_FIRE_TICK_KEY, False))
    next_slot = None
    if kind == "interval":
        next_slot = _next_interval_slot(job["schedule"], fire_at, datetime.fromisoformat(now), tick)
    job["next_run_at"] = next_slot or compute_next_run(
        job["schedule"], now, timezone=job.get("timezone"))
    # Successor computed from the current expr: stamp it BEFORE plan_hold/plan_retry park it
    # (Prism 07d1cea44d0f), or the next scan re-anchors past a held slot.
    _stamp_next_run_expr(job)
    if job["next_run_at"] is not None:
        if job.get("state") != "paused":
            job["state"] = "scheduled"
    elif kind in {"cron", "interval"}:
        # Recurring: transient failure (e.g. croniter missing) — disabling it would turn a missing
        # dep into "job completed" and silently drop the schedule.
        job["state"] = "error"
        if not job.get("last_error"):
            job["last_error"] = (
                "Failed to compute next run for recurring schedule (is the 'croniter' package "
                "installed in the gateway's Python env?)")
        logger.error(
            "Job '%s' (%s) could not compute next_run_at; "
            "leaving enabled and marking state=error so the job is not silently disabled.",
            job.get("name", job.get("id", "?")), kind)
    else:
        _complete_job_record(job)  # one-shot: terminal completion


def mark_job_run(
    job_id: str,
    success: bool,
    error: Optional[str] = None,
    delivery_error: Optional[str] = None,
    status: Optional[str] = None,
    *,
    expected_fire_owner: Optional[str] = None,
    execution_id: Optional[str] = None,
    lock_timeout: Optional[float] = None,
    model_unreachable: bool = False,
    storage_busy: bool = False,
    ladder_rung: bool = False,
    quota_hold_seconds: Optional[float] = None,
    recover_consumed_fire: bool = False,
    failed_slot: Optional[str] = None,
    defer_to_live_fire_claim: bool = False,
    silent: bool = False,
) -> bool:
    """Mark a job as run: update last_run_at/last_status, bump completed, recompute next_run_at,
    and retire the record as a terminal completion when the repeat limit is reached. A manual run
    (an extra fire, ``cron/extra_fire.py``) bumps nothing and keeps the pending occurrence.

    ``delivery_error`` is separate from the agent error: agent succeeded but delivery failed records
    ``last_status = "delivery_failed"`` (never "ok") while ``failure_streak`` is left alone. An
    explicit ``status`` (e.g. "blocked_config") overrides the derived value. False when the fence
    can't be taken, the job is missing, or ``expected_fire_owner`` no longer holds the fire claim.

    ``model_unreachable`` / ``storage_busy``: this failed run is proven pre-tool (the model was
    never reached, or session storage stayed locked before any tool ran). Recurring jobs then
    get a bounded automatic re-run — ``next_run_at`` is pulled earlier per the cause's ladder in
    cron/unreachable_retry.py — instead of waiting a full period. ``ladder_rung``: this run IS
    one of those re-runs (``is_retry_run``); its occurrence already counted, so
    ``repeat.completed`` is not bumped again.

    ``quota_hold_seconds``: the provider said it stays closed for this long (a quota 429 with
    ``retry after <N>s``). Recurring jobs are parked through the window instead of re-firing into
    it on every tick. ``recover_consumed_fire`` lets a scheduled sparse cron recover its
    consumed fire when the provider reopens; manual runs retain the natural schedule
    (cron/quota_hold.py, #89376). ``failed_slot``: the slot this run was for.

    ``defer_to_live_fire_claim``: an unclaimed caller (``cron run --wait``) records nothing while
    another owner holds a live fire_claim; the terminal write would clear that run's claim and
    the scheduler would kill it as "lost its durable fire claim ownership" (x-feed-brief 10-27).
    """
    def apply(jobs, _i, job):
        if execution_id is not None and execution_id in job.get("canonical_completions", []):
            return True
        if defer_to_live_fire_claim and live_fire_claim_owner(job):
            logger.warning(
                "mark_job_run: job_id %s has a live fire claim (%s); not recording this "
                "unclaimed run over it", job_id, job["fire_claim"].get("by"))
            return False
        if expected_fire_owner is not None:
            claim = job.get("fire_claim")
            if not isinstance(claim, dict) or claim.get("by") != expected_fire_owner:
                logger.warning(
                    "mark_job_run: job_id %s fire claim owner changed; discarding stale completion",
                    job_id)
                return False
        if defer_to_live_fire_claim:
            _note_occurrence(job_id, unclaimed=extra_fire.slot_used(job, _hermes_now(), True))
        now = _hermes_now().isoformat()
        moved = extra_fire.moved_during_run(job)  # read before the outcome clears the claim
        extra = moved or extra_fire.is_extra(job)
        held = extra_fire.held_markers(job) if extra else {}
        _record_run_outcome(job, success, error, delivery_error, status, now, silent=silent)
        job.update(held)  # a run-now queued mid-run is its own fire, not this one
        if execution_id is not None:  # retire ids recovery can no longer replay; latest stays last
            from cron.scheduler_authority import replayable_completions as live
            job["canonical_completions"] = [*live(job_id, job.get("canonical_completions")), execution_id]
        if extra:  # a manual run: repeat budget and pending occurrence untouched
            extra_fire.settle(job, now)
            if moved:  # this run spent the one dispatch of a one-shot that is due again at its new time
                extra_fire.free_dispatch(job)
        else:
            _advance_after_run(job, now, ladder_rung=ladder_rung)
        from cron.unreachable_retry import clear_state, plan_retry

        if not success and (model_unreachable or storage_busy) and not is_terminal_job(job):
            plan_retry(job, cause="storage_busy" if storage_busy else "model_unreachable")
        else:
            # Any run past the transient gate (either outcome) resets the re-run ladder.
            clear_state(job)
        if not success and quota_hold_seconds and not is_terminal_job(job):
            quota_hold.plan_hold(
                job, quota_hold_seconds, recover_consumed_fire=recover_consumed_fire, failed_slot=failed_slot)
        else:
            quota_hold.clear_state(job)
        # A run rewrites all jobs, including legacy failure stamps on idle siblings.
        for stored_job in jobs:
            jobs_error_text.scrub_retained_stamps(stored_job)
        save_jobs(jobs)
        return True

    def locked():
        found = _with_job(job_id, apply, missing=_MISSING)
        if found is _MISSING:
            logger.warning("mark_job_run: job_id %s not found, skipping save", job_id)
            return False
        return found

    return _under_fire_fence(job_id, locked, timeout=lock_timeout)


def correct_counted_run_outcome(
    job_id: str, success: bool, error: Optional[str], *, last_run_at: str,
) -> bool:
    """Replace the outcome of a run ``mark_job_run`` ALREADY counted (restart recovery wrote it as
    ``unknown``/interrupted) with the run's real outcome (t_854cd586). Only status, error and
    streak fields change: ``repeat.completed``, ``next_run_at`` and the claims were advanced by
    that first call and must not advance twice. The failure the first call counted is undone; a declared
    findings exit and a deferred run (rc 76) are none (``_record_run_outcome``), so they count none in its place."""
    def apply(jobs, _i, job):
        deferred = not success and is_deferred_exit(error, running_outcome(job, error))
        failed = not success and not deferred and not is_declared_findings_exit(job, error)
        prior_failure = job.get("last_status") not in ("ok", "delivery_failed")
        streak = int(job.get("failure_streak") or 0)
        if prior_failure and streak > 0:
            streak -= 1
        # The sticky last_failure stamp (#118354) of that first call goes with it; an older run's stays.
        stamp = job.get("last_failure")
        if prior_failure and isinstance(stamp, dict) and stamp.get("at") == job.get("last_run_at"):
            real = {"at": last_run_at, "detail": persisted_error(error) or "run failed"}
            job["last_failure"] = real if failed else stamp.get("older")
        job["last_run_at"] = last_run_at
        job["last_status"] = "ok" if success else ("deferred" if deferred else "error")
        job["last_error"] = None if success else persisted_error(error)
        job["error_repeat_streak"] = 0 if success or deferred else 1
        job["failure_streak"] = streak + 1 if failed else (streak if deferred else 0)
        run_outcome.stamp_job(job)
        if success:
            job.pop("preflight_alerted", None)
            job.pop("last_fire_error", None)
            job.pop(RESTART_REQUEUE_COUNT_KEY, None)
        save_jobs(jobs)
        return True

    def locked():
        found = _with_job(job_id, apply, missing=_MISSING)
        return False if found is _MISSING else found

    return _under_fire_fence(job_id, locked)


def claim_dispatch(job_id: str) -> bool:
    """Atomically claim a finite one-shot dispatch BEFORE execution: ``repeat.completed`` is bumped
    and persisted under the jobs lock so a tick dying mid-execution cannot lose the dispatch
    (*at-most-times* instead of *at-least-once*). True if the caller may run the job; False when
    the limit is already reached. Only ``kind == "once"`` with ``repeat.times > 0`` is claimed.

    Increments ``repeat.completed`` under the cross-process jobs lock and persists the claim immediately, so
    that if the tick dies mid-execution (gateway kill, OOM, segfault, hard-timeout) the dispatch is not
    lost. This converts finite one-shot jobs from *at-least-once* to *at-most-times* semantics — a job that
    self-destructs fires at most ``repeat.times`` times instead of infinitely (issue #38758).
    """
    def apply(jobs, i, job):
        repeat = job.get("repeat") or {}
        times = repeat.get("times")
        # Recurring jobs use advance_next_run(); no/infinite repeat limit always dispatches.
        if job.get("schedule", {}).get("kind") != "once" or times is None or times <= 0:
            return True
        if extra_fire.is_extra(job):  # a manual run leaves the scheduled fire's budget alone
            return True
        completed = repeat.get("completed", 0)
        label = job.get("name", job.get("id", "?"))
        if completed >= times:
            if job.get("last_run_at") is not None:
                # A prior run completed normally (mark_job_run raced this tick). Retain the terminal
                # record, as mark_job_run's repeat-limit branch does, instead of deleting the
                # status.
                _complete_job_record(job)
                save_jobs(jobs)
                logger.info(
                    "Job '%s': dispatch limit reached (%d/%d) — marking completed",
                    label, completed, times)
                return False
            # A prior tick claimed the dispatch then died — a genuinely wedged claim. Remove it so
            # it stops appearing due, leaving an operator-visible diagnostic.
            jobs.pop(i)
            # See #73973.
            save_jobs(jobs, removed_ids={job_id}, finished=True)
            from cron.jobs_oneshot_diagnostics import write_wedged
            write_wedged(job)
            logger.info(
                "Job '%s': dispatch limit reached (%d/%d) — removing", label, completed, times)
            return False
        # Claim this dispatch before the side effect runs.
        repeat["completed"] = completed + 1
        save_jobs(jobs)
        logger.debug("Job '%s': claimed dispatch %d/%d", label, repeat["completed"], times)
        return True

    # Every script run comes through here and only a one-shot has anything to claim: read the kind
    # without the global lock (``_cached_definition`` needs none, as in ``_refresh_claim_unlocked``).
    if _rs.enabled():
        usable, definition, _ = _cached_definition(job_id)
        if usable and definition is not None and is_recurring(definition):
            return True

    claimed = _with_job(job_id, apply, missing=_MISSING)
    if claimed is _MISSING:
        logger.debug(
            "claim_dispatch: job_id %s not in store — proceeding without claim "
            "(handed-in job dict; nothing to persist a claim against)",
            job_id)
        return True
    return claimed


def _refresh_claim(jobs: list[dict[str, Any]], claim: Any, expected_owner: str) -> bool:
    """Compare-and-refresh a claim's ``at`` stamp; False unless *expected_owner* still holds it."""
    if not isinstance(claim, dict) or claim.get("by") != expected_owner:
        return False
    claim["at"] = _hermes_now().isoformat()
    save_jobs(jobs)
    return True


def _refresh_claim_row(job_id: str, claim_key: str, expected_owner: str,
                       once_only: bool) -> Optional[bool]:
    """sqlite-mode compare-and-refresh (caller holds ``_jobs_lock``): one owner-guarded UPDATE on
    the job's row, no jobs.json read or write. ``None`` = fast path unusable (file needs a
    repair/migration first); the caller then takes the ``_with_job`` path."""
    usable, definition, _file_runtime = _cached_definition(job_id)
    if not usable:
        return None
    if definition is None:
        return False
    if once_only and (definition.get("schedule") or {}).get("kind") != "once":
        return False
    # Same test-context live-store guard, and the same 0600/ownership pass on a new db or sidecar
    # (a root CLI heartbeat must not leave a root-owned -wal/-shm the gateway cannot open), as
    # every other runtime write: through _runtime_txn, never a bare connection.
    with _runtime_txn() as conn:
        return _rs.refresh_claim_conn(conn, str(job_id), claim_key, expected_owner,
                                      _hermes_now().isoformat())


def _refresh_claim_unlocked(job_id: str, claim_key: str, expected_owner: str,
                            once_only: bool) -> Optional[bool]:
    """sqlite-mode claim heartbeat WITHOUT ``_jobs_lock``. The owner-guarded UPDATE runs inside
    the row's own ``BEGIN IMMEDIATE`` transaction, which is already the compare-and-set: the
    global lock added nothing but a convoy (live 2026-10-26, after #2287: 14-21 threads waiting
    on ``_jobs_lock``, 5 of them heartbeats/``lost()`` re-checks). ``None`` = take the locked
    path (json mode, or the definition needs the full load first).

    Ownership and at-most-once are unchanged: the UPDATE only lands while the row's owner column
    is *expected_owner*, and every side effect still checks ownership under the per-job fire
    fence that ``claim_job_for_fire`` also holds."""
    if not _rs.enabled():
        return None
    result = _refresh_claim_row(job_id, claim_key, expected_owner, once_only)
    if result and not getattr(_jobs_lock_state, "depth", 0) \
            and _jobs_file_lock.acquire(blocking=False):
        # The locked path flushed the coalesced jobs.json mirror on its section exit (a no-op
        # inside the coalescing window); keep that, but never wait for it: if another thread
        # holds the lock, its own section exit flushes.
        try:
            _mirror_after_section()
        finally:
            _jobs_file_lock.release()
    return result


def heartbeat_run_claim(job_id: str, *, expected_owner: str) -> bool:
    """Refresh a one-shot's ``run_claim`` timestamp while its run is alive, so an expired claim
    really means the claiming process died. Compare-and-refresh on ``expected_owner`` stops a stale
    runner from extending a claim another process has since taken over.

    Called periodically from the scheduler's run monitor (#62002) so a legitimately long run keeps its claim
    fresh: an expired claim then really does mean "the claiming process died", and neither another process's
    tick nor this process's own next tick will re-dispatch or stale-remove the job while the run is in
    flight. mark_job_run() clears the claim on completion.
    """
    def apply(jobs, _i, job):
        if job.get("schedule", {}).get("kind") != "once":
            return False
        return _refresh_claim(jobs, job.get("run_claim"), expected_owner)

    fast = _refresh_claim_unlocked(job_id, "run_claim", expected_owner, once_only=True)
    if fast is not None:
        return fast
    if _split_store():
        with _jobs_lock():
            fast = (_refresh_claim_row(job_id, "run_claim", expected_owner, once_only=True)
                    if _fast_split() else None)
            if fast is not None:
                return fast
    return _with_job(job_id, apply, False)


def clear_run_claim(job_id: str) -> bool:
    """Clear a one-shot's ``run_claim`` when dispatch itself fails: such a job never reaches
    mark_job_run, so the stale claim would block re-dispatch until the TTL expires.

    Calling this on every early-exit path restores the "the job stays due and will fire on the next healthy
    tick" invariant that the scheduler comment promises (#86522).
    """
    def apply(jobs, _i, job):
        claim = job.get("run_claim")
        if job.get("schedule", {}).get("kind") != "once" or claim in (None, {"outage": True}):
            return False  # recurring, already cleared, or already reduced to the outage marker
        # Keep the outage marker (no "at": a stale claim, so it re-dispatches) or the skipped
        # one-shot, past its grace, is retired as missed on the next scan.
        job["run_claim"] = {"outage": True} if isinstance(claim, dict) and claim.get("outage") else None
        save_jobs(jobs)
        return True

    return _with_job(job_id, apply, False)


def advance_next_runs(job_ids) -> int:
    """Batch form of :func:`advance_next_run`: one load + at most one save for the whole due set;
    one-shot/unknown ids are skipped. Returns the count advanced. Persisted once at the end, so a
    crash mid-batch re-fires the whole set on restart rather than a prefix (sub-10ms window)."""
    ids = set(job_ids)
    if not ids:
        return 0
    with _jobs_lock():
        jobs = load_jobs()
        now_dt = _hermes_now()
        now = now_dt.isoformat()
        advanced, stamped = 0, False
        for job in jobs:
            if (
                job["id"] not in ids
                or (is_terminal_job(job) and not _is_recoverable_error_job(job))
                or job.get("schedule", {}).get("kind") not in {"cron", "interval"}
            ):
                continue
            if extra_fire.queued(job):  # the claim restores its slot; advancing erases the intent
                if extra_fire.refire(job) and job["schedule"]["kind"] == "interval":
                    _record_interval_fire(job, now_dt, tick=True)  # it re-arms like any fire of a tick
                    stamped = True
                continue
            new_next = compute_next_run(
                job["schedule"], now, timezone=job.get("timezone"))
            if new_next and new_next != job.get("next_run_at"):
                _record_interval_fire(job, now_dt, tick=True)
                _note_occurrence(job["id"], ended="missed")  # a dispatched slot stays: pending_slot holds it
                job["next_run_at"] = new_next
                _stamp_next_run_expr(job)
                advanced += 1
        if advanced or stamped:
            save_jobs(jobs)
        return advanced


def advance_next_run(job_id: str) -> bool:
    """Advance a recurring job's next_run_at BEFORE run_job() so a mid-run crash cannot re-fire it
    on restart (at-most-once for recurring jobs — one missed run beats a crash-loop burst).
    One-shots are left unchanged so they can retry. Returns True if next_run_at was advanced."""
    # >= 1 (not == 1): duplicate ids in a corrupted file all advance; still report the advance.
    return advance_next_runs([job_id]) >= 1


def _machine_id() -> str:
    """Claim attribution/debugging id (NOT correctness — that comes from the file lock and the
    fresh-claim check): ``HERMES_MACHINE_ID`` if set, else hostname:pid."""
    explicit = os.getenv("HERMES_MACHINE_ID", "").strip()
    if explicit:
        return explicit
    try:
        import socket
        host = socket.gethostname()
    except Exception:
        host = "unknown"
    return f"{host}:{os.getpid()}"


def claim_job_for_fire(
    job_id: str, *, claim_ttl_seconds: int = FIRE_CLAIM_TTL_SECONDS, force: bool = False,
    manual: bool = False, return_job: bool = False, occurrence: Optional[str] = None,
    execution_id: Optional[str] = None,
) -> bool | dict[str, Any]:
    """Atomically claim a job for one external 'fire' (multi-machine at-most-once); True iff THIS
    caller won (``CronScheduler.fire_due``: exactly one of N replicas runs a job). Under the
    fence + file lock: reject missing/terminal/paused jobs unless ``force`` (explicit manual
    fire, which also resumes the job atomically; external callbacks must leave it false so a
    stale callback cannot resurrect a paused job). ``manual`` = off-tick run-now without the
    resume: no occurrence stamp, so the still-pending ``next_run_at`` slot is not skipped. Lose if a claim younger than
    ``claim_ttl_seconds`` exists (the TTL lets another fire reclaim after a crash; mark_job_run
    clears the claim). Otherwise stamp ``fire_claim`` and, for recurring jobs, advance
    ``next_run_at``; a re-delivery naming a slot a run already took (``occurrence``) loses too."""
    def apply(jobs, _i, job):
        if is_terminal_job(job) and not _is_recoverable_error_job(job):
            return False
        # Both enabled and pause markers must clear — a half-paused record must not claim. ``force``
        # (Trigger-now on a paused job) bypasses the gate and atomically resumes the job below.
        if not force and not is_job_runnable(job):
            return False
        now = _hermes_now()
        if _claim_is_live(job.get("fire_claim"), now, claim_ttl_seconds):
            return False  # someone holds a fresh claim
        from cron.occurrences import (
            LedgerUnavailable, completed_occurrence, redelivered_occurrence_taken, rewound_watermark,
            scheduled_instant)

        # ``manual`` (an off-tick run-now) must NOT stamp an occurrence identity: outside a
        # scheduler tick ``next_run_at`` is the NEXT occurrence, not the one being run, so
        # stamping it would make completed_occurrence() skip that slot when it arrives.
        from cron.runs_on import rows_for_this_host
        if _folded_once(job):
            return False
        if _occurrence_mode() == "on":
            if not rows_for_this_host([job]):
                return False
            decision = _read_slots([job], True, named=scheduled_instant(occurrence)).get(str(job_id))
            if decision and decision.blocked and not (force or manual):
                return False
            latest = decision.latest if decision else None
            if latest and (named := scheduled_instant(occurrence)) and named <= latest:
                if named < latest or not occurrence_store.retryable_attempt(str(job_id), named):
                    return False
                latest = None  # the execution ledger below still vetoes completed and in-flight runs
            if _jobs_lock_state.occ_unavailable and job.get("schedule", {}).get("kind") == "once":
                return False
            slot, cause = extra_fire.slot_used(job, now, force or manual)
            if latest and cause == "schedule" and (at := scheduled_instant(slot)) and at <= latest:
                return False
        manual_fire = force or manual or job.get("manual_run_at") == job.get("next_run_at")
        instant = None if manual_fire else scheduled_instant(job.get("next_run_at"))
        # A tick only fires when now >= next_run_at (_evaluate_due_job), so a claim BEFORE the stored
        # occurrence is a manual / dashboard / webhook fire and stays occurrence-free. Binding it would
        # make run_one_job stamp that FUTURE instant completed: later manual fires are refused ("Job is
        # already being fired by the scheduler") and the tick dedupe-skips its real delivery (2026-09-08
        # live: a manual run at 19:53 consumed the next day's 19:00 occurrence). A claim within
        # FIRE_CLAIM_SKEW_SECONDS of the slot is the fire for that slot (provider clock skew); dropping
        # its identity leaves the slot unrecorded and the misfire backstop runs it twice.
        if (instant is not None
                and datetime.fromisoformat(instant) - now >= timedelta(seconds=FIRE_CLAIM_SKEW_SECONDS)):
            instant = None
        if not manual_fire and redelivered_occurrence_taken(job, occurrence, instant):
            return False
        recurring = job.get("schedule", {}).get("kind") in {"cron", "interval"}
        try:
            completed = bool(instant) and completed_occurrence(job, instant)
            watermark = rewound_watermark(job, instant) if instant and not completed else None
        except LedgerUnavailable:
            if not recurring:
                return False  # a one-shot never fires on a ledger that cannot rule out a prior run
            completed, watermark = False, None  # recurring: a duplicate beats a silent skip
        if completed:
            if recurring:
                _note_occurrence(job_id, ended="done")
                nxt = compute_next_run(
                    job["schedule"], now.isoformat(), timezone=job.get("timezone"))
                if nxt:
                    job["next_run_at"] = nxt
                    _stamp_next_run_expr(job)
                    save_jobs(jobs)
            return False
        if watermark:
            # Rewound store: refuse this claim. A recurring job re-arms after the completed
            # occurrence (a slot genuinely missed after it stays past-due for the due scan's
            # catch-up); a one-shot that already completed at a later reschedule has no successor.
            nxt = compute_next_run(
                job["schedule"], watermark, timezone=job.get("timezone")) if recurring else None
            if nxt:
                job["next_run_at"] = nxt
                _stamp_next_run_expr(job)
                save_jobs(jobs)
            return False
        was_enabled = job.get("enabled", True)
        # Filled in the run's copy only, so an empty payload is seen; a malformed value raises unclaimed.
        skills = _normalize_skill_list(job.get("skill"), job.get("skills"))
        if force:
            _activate_job_record(job)
        # Per-acquisition token: a process may legitimately reclaim its own stale lease, and the
        # previous runner must not heartbeat the new claim merely because hostname + PID match.
        job["fire_claim"] = {"at": now.isoformat(), "by": f"{_machine_id()}:{uuid.uuid4().hex}"}
        undo = extra_fire.claim_slot(job, now, manual_fire, save_manual_undo=manual and return_job)
        if execution_id and _occurrence_mode() == "on":
            _note_occurrence(job_id, execution_id=execution_id)
        save_jobs(jobs)
        if force:
            _journal_toggled(was_enabled, job, reason="forced run")
        if not return_job:
            return True
        claimed = dict(copy.deepcopy(job), _scheduled_instant=instant, skills=skills,
                       skill=skills[0] if skills else None)
        if _occurrence_mode() == "on" and _split_store() and not _jobs_lock_state.occ_unavailable:
            # Admission rollback compares this snapshot to the persisted schedule.
            claimed.pop(NEXT_RUN_EXPR_KEY, None)
            claimed.pop("quota_hold_cron_expr", None)
        if undo is not None:
            claimed["_unstarted_undo"] = undo
        return claimed

    try:
        return _under_fire_fence(job_id, lambda: _with_job(job_id, apply, False))
    except occurrence_store.ClaimLost:
        return False


def heartbeat_fire_claim(job_id: str, *, expected_owner: str) -> bool:
    """Refresh an active ``fire_claim`` without extending another owner's lease: an execution may
    outlive the TTL, and the owner check stops a stale runner from refreshing a recovered claim.
    Deliberately NOT under ``_under_fire_fence``: the run thread holds the per-job fence across
    delivery, and the fence's reentrancy is per thread, so the heartbeat thread would time out and
    report a false ownership loss. In sqlite mode the row's own transaction serializes the
    compare-and-refresh (no ``_jobs_lock``); elsewhere ``_jobs_lock`` does."""
    def apply(jobs, _i, job):
        return _refresh_claim(jobs, job.get("fire_claim"), expected_owner)

    fast = _refresh_claim_unlocked(job_id, "fire_claim", expected_owner, once_only=False)
    if fast is not None:
        return fast
    if _split_store():
        with _jobs_lock():
            fast = (_refresh_claim_row(job_id, "fire_claim", expected_owner, once_only=False)
                    if _fast_split() else None)
            if fast is not None:
                return fast
    return _with_job(job_id, apply, False)


# Completed one-shots are retained in jobs.json (final status stays inspectable) and pruned by
# _sweep_completed_oneshots once they age out.
COMPLETED_ONESHOT_RETENTION_DAYS = 7
_STALE_FIRE_LOCK_AGE_SECONDS = 60.0
_FIRE_LOCK_NAME_RE = re.compile(r"^\.fire-[0-9a-f]{32}\.lock$")


def _reap_stale_fire_locks(
    live_job_ids: Collection[str], *, now_epoch: Optional[float] = None
) -> int:
    """Remove old fire-fence pathnames that no current job can open again.

    Fire-fence files are durable synchronization pathnames and normally outlive
    each lock holder.  Only a file whose hashed job id is absent from the
    current store is residue.  The age floor avoids racing a just-deleted job,
    and a non-blocking exclusive ``flock`` preserves an orphan whose final run
    still has the inode open.  Current-job files are never unlinked: deleting a
    pathname while a waiter has opened the old inode could split future callers
    across two lock files.  Platforms without ``fcntl`` fail closed.
    """
    if fcntl is None:
        return 0

    cron_dir = _current_cron_store().cron_dir
    live_lock_names = {
        f".fire-{uuid.uuid5(uuid.NAMESPACE_URL, f'{cron_dir.resolve()}::{job_id}').hex}.lock"
        for job_id in live_job_ids
        if job_id
    }
    now = time.time() if now_epoch is None else now_epoch
    removed = 0
    try:
        candidates = list(cron_dir.glob(".fire-*.lock"))
    except OSError:
        return 0

    for lock_path in candidates:
        if (
            not _FIRE_LOCK_NAME_RE.fullmatch(lock_path.name)
            or lock_path.name in live_lock_names
        ):
            continue
        lock_fd = None
        acquired = False
        try:
            before = lock_path.stat()
            if before.st_size != 0 or now - before.st_mtime <= _STALE_FIRE_LOCK_AGE_SECONDS:
                continue
            lock_fd = open(lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                continue

            # The pathname may have been replaced between stat() and flock().
            # Delete only the exact inode we inspected and locked.
            held = os.fstat(lock_fd.fileno())
            current = lock_path.stat()
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                continue
            if current.st_size != 0 or now - current.st_mtime <= _STALE_FIRE_LOCK_AGE_SECONDS:
                continue
            lock_path.unlink()
            removed += 1
        except OSError:
            continue
        finally:
            if lock_fd is not None:
                try:
                    if acquired:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_fd.close()

    if removed:
        logger.info("Pruned %d stale cron fire-fence lock file(s)", removed)
    return removed


def _cron_config_number(key: str, default: Any, cast: Callable[[Any], Any]) -> Any:
    """Read ``cron.<key>`` from config as *cast*, falling back to *default* on any failure."""
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        cron_cfg = cfg.get("cron", {}) if isinstance(cfg, dict) else {}
        return cast(cron_cfg.get(key, default))
    except Exception:
        return cast(default)


def _completed_oneshot_retention_days() -> float:
    """``cron.completed_retention_days``; non-positive disables the sweep (records kept forever)."""
    return _cron_config_number("completed_retention_days", COMPLETED_ONESHOT_RETENTION_DAYS, float)


def _sweep_completed_oneshots(
    raw_jobs: list[dict[str, Any]], now: datetime, *, removed_ids: Optional[set[str]] = None,
) -> bool:
    """Prune completed one-shot records past retention (in place; True when anything was removed).
    Removed ids go into *removed_ids* so save_jobs's shrink-merge guard allows the delete. Age is
    measured from ``last_run_at``; a record without a parseable one is kept (never guess into
    deletion)."""
    retention_days = _completed_oneshot_retention_days()
    if retention_days <= 0:
        return False
    cutoff = now - timedelta(days=retention_days)
    removed = False
    for rj in list(raw_jobs):
        try:
            if rj.get("state") != "completed":
                continue
            schedule = rj.get("schedule")
            if (schedule.get("kind") if isinstance(schedule, dict) else None) != "once":
                continue
            last_run = rj.get("last_run_at")
            last_run_dt = _parse_aware(last_run) if isinstance(last_run, str) else None
            if last_run_dt is None or last_run_dt >= cutoff:
                continue
            raw_jobs.remove(rj)
            removed = True
            rid = rj.get("id")
            if removed_ids is not None and rid:
                removed_ids.add(str(rid))
            logger.info(
                "Job '%s': pruning completed one-shot record (finished %s, retention %.1f days)",
                rj.get("name", rj.get("id", "?")), last_run, retention_days)
        except Exception:
            logger.debug(
                "Retention sweep skipped malformed job record %r", rj.get("id", "?"), exc_info=True)
    return removed


# --- Due scan ---

def get_due_jobs(lane: str = "all", *, hold_recurring_agents: Optional[str] = None,
                 hold_exempt: Collection[str] = (), named_rows_only: bool = False,
                 skip_slots: Collection[str] = ()) -> list[dict[str, Any]]:
    """Return all jobs due now. A recurring job more than one period stale (gateway down, or a run
    overran the interval) has its backlog collapsed — next_run_at fast-forwards so nothing
    burst-fires — but still fires ONCE now (via mark_job_run, consuming one ``repeat.times`` run),
    avoiding the perpetual-defer loop for runs longer than interval + grace.

    This prevents the perpetual-defer loop (#33315) where a job whose runtime exceeds ``interval + grace``
    would be skipped forever.

    ``lane`` (``"all"`` | ``"agent"`` | ``"script"``, cron/lanes.py) limits the scan to one lane's
    jobs; records of the other lane are left untouched (no claim, no re-anchor, no requeue).

    ``hold_recurring_agents`` (the reason of a hold, cron/agent_hold.py) leaves recurring agent jobs untouched the same way:
    each stays due, and the missed-run rule decides after the resume. A one-shot agent job still runs: held past its grace it would be
    dropped, and it is usually a reminder somebody asked for. So does a job whose id or exact name is in ``hold_exempt``.

    A row whose ``runs_on`` names another computer is left untouched the same way, and with ``named_rows_only`` so is
    every row without one (cron/runs_on.py).

    ``skip_slots`` (recording mode, t_f906ef9e): a recurring job with one of these ids moves to its next slot without
    running, so the slots it misses are never caught up.
    """
    if lane not in ("all", "agent", "script"):
        raise ValueError(f"unknown cron lane {lane!r}")
    with _jobs_lock():
        return _get_due_jobs_locked(lane, hold_recurring_agents, hold_exempt, named_rows_only, skip_slots)


@dataclass
class _DueScan:
    """Mutable state threaded through one due scan: the raw store records plus what to persist."""

    raw_jobs: list[dict[str, Any]]
    now: datetime
    skip_slots: Collection[str] = ()  # recurring jobs that pass this slot by (get_due_jobs)
    needs_save: bool = False
    removed: set[str] = field(default_factory=set)
    rewound: list[str] = field(default_factory=list)  # ids behind a completed occurrence this tick
    paused: list[dict[str, Any]] = field(default_factory=list)  # records this scan self-disabled (journalled)
    # Miss/catch-up metrics, emitted once the save that persists the scan's repairs lands: an
    # unwritable store re-finds the same miss every tick, so counting before the save over-counts.
    on_saved: list[Callable[[], None]] = field(default_factory=list)
    lost_cuts: list[tuple[str, str]] = field(default_factory=list)  # skew_cuts.note_lost: (id, line)

    def find(self, job_id: Any) -> Optional[dict[str, Any]]:
        return next((rj for rj in self.raw_jobs if rj["id"] == job_id), None)

    def persist(self, job_id: Any, **fields: Any) -> None:
        """Write *fields* onto the raw record for *job_id* and flag a save (no-op if missing)."""
        rj = self.find(job_id)
        if rj is not None:
            rj.update(fields)
            self.needs_save = True

    def retire(self, job_id: Any) -> None:
        """Drop the raw record for *job_id* as an intentional removal."""
        rj = self.find(job_id)
        if rj is not None:
            self.raw_jobs.remove(rj)
            self.removed.add(str(job_id))
            self.needs_save = True


def _normalize_due_scan_records(raw_jobs: list[dict[str, Any]]) -> bool:
    """Repair malformed store records in place BEFORE the due scan keys off them: a missing ``id``
    (older writers used ``job_id``), non-dict ``schedule``, or non-ISO timestamp used to abort the
    whole scan before save_jobs(), freezing the scheduler in a fast-forward loop."""
    changed = False
    for rj in raw_jobs:
        if not rj.get("id"):
            rj["id"] = rj.pop("job_id", None) or uuid.uuid4().hex[:12]
            changed = True
        if not isinstance(rj.get("schedule"), dict):
            rj["schedule"] = {}
            changed = True
        for key in ("next_run_at", "last_run_at"):
            value = rj.get(key)
            if value is not None and _parse_aware(value) is None:
                rj.pop(key, None)  # the "no next_run_at" path recomputes
                changed = True
    return changed


def _self_disable_half_paused(job: dict[str, Any], scan: _DueScan) -> None:
    """Self-heal enabled=true with pause markers: the operator believes the job is frozen while the
    scheduler would still fire it. Force enabled=false so listings are honest; logged loudly since
    pause_job sets both fields atomically, so this should be rare."""
    jid = job.get("id")
    logger.error(
        "Job '%s' (%s) has pause markers while enabled=true; "
        "self-disabling so it cannot fire (pause must be authoritative).",
        job.get("name", jid), jid)
    rj = scan.find(jid)
    if rj is None:
        return
    rj.update(enabled=False, state="paused")
    if not rj.get("paused_at"):
        rj["paused_at"] = scan.now.isoformat()
    if not rj.get("paused_reason"):
        rj["paused_reason"] = "auto-disabled: enabled+paused contradiction"
    scan.paused.append(rj)
    scan.needs_save = True


def _recover_missing_next_run(job: dict[str, Any], scan: _DueScan) -> Optional[str]:
    """Recompute and persist a missing ``next_run_at``; None when unrecoverable. One-shots use the
    grace window; recurring jobs get here after a direct jobs.json edit bypassed add_job() or a
    transient croniter ImportError left them in state 'error' (#127182) — re-armed ones go back
    to 'scheduled', otherwise they would be silently skipped forever."""
    schedule = job.get("schedule", {})
    kind = schedule.get("kind")
    zone = jobs_time.zone_for_job(job)
    recovered_next = _recoverable_oneshot_run_at(
        schedule, scan.now, last_run_at=job.get("last_run_at"), zone=zone)
    recovery_kind = "one-shot" if recovered_next else None
    if not recovered_next and kind in {"cron", "interval"}:
        recovered_next = compute_next_run(
            schedule, scan.now.isoformat(), timezone=job.get("timezone"))
        if recovered_next:
            recovery_kind = kind
    if not recovered_next:
        return None
    logger.info(
        "Job '%s' had no next_run_at; recovering %s run at %s",
        job.get("name", job.get("id", "?")), recovery_kind, recovered_next)
    fields: dict[str, Any] = {"next_run_at": recovered_next}
    if _is_recoverable_error_job(job):
        fields["state"] = "scheduled"
    job.update(fields)
    scan.persist(job["id"], **fields)
    return recovered_next


@dataclass
class _DueJob:
    """One candidate under evaluation: its record, schedule and the stored next_run in raw/aware
    form."""

    job: dict[str, Any]
    scan: _DueScan
    next_run: str  # stored ISO string, compared string-exact against manual_run_at
    raw_next_run_dt: datetime  # as stored (may carry a pre-migration offset)
    next_run_dt: datetime  # normalized to the job's pinned tz, else the configured one
    outage: bool = False  # a one-shot past its grace only because the store was unwritable

    @property
    def schedule(self) -> dict[str, Any]:
        return self.job.get("schedule", {})

    @property
    def kind(self) -> Optional[str]:
        return self.schedule.get("kind")

    @property
    def label(self) -> Any:
        return self.job.get("name", self.job.get("id", "?"))

    def recompute_next(self) -> Optional[str]:
        return compute_next_run(
            self.schedule, self.scan.now.isoformat(), timezone=self.job.get("timezone"))


def _repair_timezone_shifted_cron(d: _DueJob) -> bool:
    """Repair a cron job whose stored offset no longer matches now's (TZ migration).

    next_run_at is an absolute instant but the expr means local wall clock, so a TZ change can make
    it look due hours early. If the stored wall clock is still in the future, recompute so we fire
    at the intended local time. True when re-anchored (caller skips this tick). TRADE-OFF: a DST
    offset change meeting the same conditions SKIPS the pending occurrence; accepted as rare."""
    now = d.scan.now
    if not (
        _instant_at_or_before(d.next_run_dt, now)
        and _timezone_offset_mismatch(d.raw_next_run_dt, now)
        and _stored_wall_clock_is_future(d.raw_next_run_dt, now)
    ):
        return False
    new_next = d.recompute_next()
    if not new_next:
        return False
    logger.info(
        "Job '%s' next_run_at offset changed (%s -> %s). "
        "Recomputing cron run to preserve local wall-clock intent: %s",
        d.label, d.raw_next_run_dt.utcoffset(), now.utcoffset(), new_next)
    d.scan.persist(d.job["id"], next_run_at=new_next)
    return True


def _rearm_stale_error_recurring(d: _DueJob) -> datetime:
    """Re-arm a recurring job wedged in persisted last_status=error; returns the effective
    next_run_dt.

    Such a job errored, mark_job_run parked next_run_at in the future, and nothing re-dispatched it
    (the in-memory stale-claim sweep cannot see it). Interval jobs re-arm to now (always a legal
    fire); cron jobs re-arm to the next LEGAL occurrence, since re-arming to now would fire at times
    the expression excludes. A correctly-parked cron value is left as-is.
    """
    now = d.scan.now
    if not (
        d.kind in ("cron", "interval")
        and _instant_after(d.next_run_dt, now)
        and _job_is_stale_error_recurring(d.job, d.schedule, now)
    ):
        return d.next_run_dt
    if d.kind == "interval":
        recovered_next = now.isoformat()
        recovered_next_dt: Optional[datetime] = now
    else:
        recovered_next = d.recompute_next()
        recovered_next_dt = _parse_aware(recovered_next) if recovered_next else None
    if not (
        recovered_next and recovered_next_dt is not None
        and _instant_before(recovered_next_dt, d.next_run_dt)
    ):
        return d.next_run_dt
    jid = d.job.get("id")
    logger.warning(
        "cron.persisted_error.recovered job='%s' id=%s — recurring "
        "job wedged in stale last_status=error without re-firing for "
        "a full cadence; re-arming next_run_at to %s so it re-dispatches without force-run/resume",
        d.job.get("name", jid), jid, recovered_next)
    _record_persisted_error_recovery(d.job, d.next_run)
    d.job["next_run_at"] = recovered_next
    d.scan.persist(jid, next_run_at=recovered_next)
    return recovered_next_dt


def _reanchor_stale_cron(d: _DueJob) -> bool:
    """Stale-schedule guard for a due cron instant; True when re-anchored without firing.

    A direct edit of schedule.expr leaves next_run_at on the old lattice, so re-anchor first (from
    the current expr, so this converges). Some instants are off the lattice on purpose and
    authorize one fire instead: an offset-representation migration that would otherwise swallow
    a never-fired occurrence, and the failure-path planners' parked instants (a quota recovery
    before a sparse cron's next natural occurrence, an unreachable-model retry rung). All fall
    through to fire ONCE (at-most-once holds: completion rewrites the instant)."""
    stale_class = _classify_stale_cron_next_run(d.schedule, d.raw_next_run_dt, d.next_run_dt)
    if stale_class == STALE_CRON_EXPR_EDIT:
        from cron.quota_hold import edited_hold, is_recovery_fire
        from cron.unreachable_retry import is_retry_fire
        if is_recovery_fire(d.job, d.next_run) or is_retry_fire(d.job, d.next_run):
            logger.info(
                "cron.off_lattice_fire job='%s' id=%s expr=%r at=%s",
                d.label, d.job.get("id"), d.schedule.get("expr"), d.next_run)
            return False
        held = edited_hold(d.job, d.next_run)  # edited away and back: on with the first slot after the deadline
        new_next = held[1] if held else d.recompute_next()
        logger.info(
            "Job '%s' next_run_at %s does not match its current "
            "cron expression %r (direct jobs.json edit?); re-anchoring to %s without firing.",
            d.label, d.next_run, d.schedule.get("expr"), new_next)
        if new_next:
            d.scan.persist(d.job["id"], next_run_at=new_next,
                           **({"quota_hold_until": None, "quota_hold_cron_expr": None} if held else {}))
        return True
    if stale_class == STALE_CRON_TIMEZONE_MIGRATION:
        logger.warning(
            "cron.timezone_migration.catch_up job='%s' id=%s expr=%r "
            "stored=%s normalized=%s — stored next_run_at carries a "
            "pre-migration UTC offset (%s, now %s) and is a legal "
            "occurrence at its own wall clock; firing the due run instead of re-anchoring past it.",
            d.label, d.job.get("id"), d.schedule.get("expr"), d.next_run,
            d.next_run_dt.isoformat(), d.raw_next_run_dt.utcoffset(), d.scan.now.utcoffset())
        _record_timezone_migration_catchup(d.job, d.raw_next_run_dt, d.next_run_dt)
    return False


# The cron expr the stored next_run_at was last checked against (runtime field, t_fa36ee76).
NEXT_RUN_EXPR_KEY = "next_run_expr"


def _reanchor_changed_cron_expr(d: _DueJob) -> bool:
    """Re-anchor a cron job whose expr changed since its next_run_at was stamped; True when
    re-anchored (caller skips this tick, never fires).

    Runs on every scan, due or not, so a registry/deploy change takes effect on the first tick
    that loads it. Without it a future slot of the OLD expr was kept until it came due
    (_reanchor_stale_cron only checks due instants): 13 h and six missed 2-hourly runs on
    2026-12-03/04. Stamped or not, a DUE slot that is also a slot of the current expr is owed and
    is left to the normal due handling (it fires); so is a parked instant. Only a slot off the
    current lattice, or a future slot that is not the current expr's next one (monthly -> daily),
    is re-anchored from now. A record with no stamp keeps a future on-lattice slot (first deploy)."""
    return _check_cron_schedule(d, d.job.get(NEXT_RUN_EXPR_KEY))


def _check_cron_schedule(d: _DueJob, stamped: Optional[str]) -> bool:
    expr = d.schedule.get("expr")
    if not expr or stamped == expr:
        return False
    from cron.quota_hold import (
        at_deadline, deadline_before_slot, deadline_to_settle, edited_hold, is_recovery_fire, preserve_on_edit)
    from cron.unreachable_retry import is_retry_fire

    def adopt() -> bool:
        d.job[NEXT_RUN_EXPR_KEY] = expr
        if not getattr(_jobs_lock_state, "occ_unavailable", False):
            d.scan.persist(d.job["id"], **{NEXT_RUN_EXPR_KEY: expr})
        return False

    # A quota-hold / unreachable-retry instant parked under the CURRENT expr is not a schedule
    # slot, stamped or not (both checks fingerprint the current expr, so one parked under an
    # edited-away expr still re-anchors).
    # Without the row fingerprint, defer an ambiguous quota edit until the next readable scan.
    if getattr(_jobs_lock_state, "occ_unavailable", False) and d.job.get("quota_hold_until") == d.next_run:
        return True
    if is_recovery_fire(d.job, d.next_run) or is_retry_fire(d.job, d.next_run):
        return adopt()
    deadline = deadline_before_slot(d.job) if stamped else None
    if stamped and deadline_to_settle(d.job, d.scan.now):
        parked = at_deadline(d.job, stamped)
        logger.info("Job '%s' cron expression changed (%r -> %r) during a quota hold; parked at the provider's "
                    "deadline %s.", d.label, stamped, expr, parked["next_run_at"])
        d.job.update(parked)
        d.scan.persist(d.job["id"], **parked)
        return True
    if held := edited_hold(d.job, d.next_run):
        until, new_next = held
        if _instant_after(until, d.scan.now):
            return True
    else:
        on_lattice = _classify_stale_cron_next_run(
            d.schedule, d.raw_next_run_dt, d.next_run_dt) != STALE_CRON_EXPR_EDIT
        if on_lattice and (stamped is None or not _instant_after(d.next_run_dt, d.scan.now)):
            return adopt()
        new_next = d.recompute_next()
    if not new_next:
        return False
    if new_next == d.next_run:
        return adopt()
    logger.info(
        "Job '%s' cron expression changed (%r -> %r); next_run_at %s belongs to the old "
        "schedule; re-anchoring to %s without firing.",
        d.label, stamped, expr, d.next_run, new_next)
    replacement = dict(d.job, next_run_at=new_next)
    if held or deadline:
        d.scan.persist(d.job["id"], quota_hold_until=None, quota_hold_cron_expr=None)
    elif preserve_on_edit(d.job, replacement):
        new_next = replacement["next_run_at"]
        d.scan.persist(d.job["id"], quota_hold_until=new_next, quota_hold_cron_expr=None)
    d.job.update({"next_run_at": new_next, NEXT_RUN_EXPR_KEY: expr})
    d.scan.persist(d.job["id"], **{"next_run_at": new_next, NEXT_RUN_EXPR_KEY: expr})
    return True


def _moved_hold_edited(job: dict[str, Any], scan: _DueScan) -> bool:
    """A job the rows hold until a slot of an expression it no longer has, past the provider's deadline. The scan looks
    at it before that slot comes: the deadline decides, not the old slot (``_check_cron_schedule``). The first scan
    after the deadline that finds the expression unedited says so on the job (``quota_hold.note_passed``)."""
    if not quota_hold.deadline_before_slot(job) or getattr(_jobs_lock_state, "occ_unavailable", False):
        return False
    slot = _occ_instant(job["next_run_at"])  # the row tells the expression in on mode, else the field
    held = next((r.schedule_key for r in _jobs_lock_state.occ_rows.get(str(job["id"])) or []
                 if r.state == "held" and r.due_at == slot), job.get(NEXT_RUN_EXPR_KEY))
    if passed := quota_hold.note_passed(job, scan.now, held):
        job.update(passed)
        scan.persist(job["id"], **passed)
    return held is not None and held != job["schedule"].get("expr")


def _retire_expired_oneshot(d: _DueJob, manual_run: bool = False) -> bool:
    """One-shot grace gate; True when the job must not fire this tick.

    The fork's form of ``cron.missed_runs.retire_expired_oneshot`` (same rules for a drain hold,
    the job's own ``catch_up``, an outage of the store and a claimed run), with two differences:

    Restart catch-up (t_9bfdd7e3 / #1087): past the grace window but within
    ``cron.oneshot_catchup_s`` (default 6h), a never-dispatched one-shot FIRES LATE instead of being
    retired; its time fell inside a gateway restart, which is routine. An explicit
    ``catch_up: false`` on the job opts out. The in-memory snapshot carries ``LATE_FIRE_KEY`` so the
    prompt gets a late-fire note.

    The retirement's diagnostic waits for the save, like the metric: while the retirement cannot be
    persisted the next scan finds the same miss again, and the diagnostic queues a loud notice."""
    from cron.dispatch_hold import grace_starts_at
    from cron.missed_runs import _book_missed, job_catches_up

    overdue_s = late_s = _elapsed_seconds(d.scan.now, d.next_run_dt)
    takes_slot = not extra_fire.queued(d.job) or extra_fire.takes_slot(d.job, d.scan.now)
    if takes_slot and (due := extra_fire.own_time(d.job)):  # a boot or a run-now can have moved the slot; its run is late all the same
        late_s = max(overdue_s, _elapsed_seconds(d.scan.now, due))
    if overdue_s <= ONESHOT_GRACE_SECONDS:
        if takes_slot and late_s > ONESHOT_GRACE_SECONDS:
            d.job[LATE_FIRE_KEY] = int(late_s)
        return False
    cron_dir, due_at = _current_cron_store().cron_dir, d.next_run_dt.timestamp()
    claim = d.job.get("run_claim")
    unclaimed = not (claim or d.job.get("fire_claim"))
    # Due during an outage of its store: it was skipped, not missed; fire it once on recovery. An
    # outage-covered claim that never reached its fire claim never started: it stays covered.
    d.outage = store_health.outage_covers(cron_dir, due_at, ONESHOT_GRACE_SECONDS) or bool(
        isinstance(claim, dict) and claim.get("outage") and not d.job.get("fire_claim"))
    if d.outage:
        d.job[LATE_FIRE_KEY] = int(late_s)
        return False
    if manual_run and unclaimed and extra_fire.queued(d.job):
        d.job[LATE_FIRE_KEY] = int(late_s)
        return False  # a run-now past its grace is gone by now (``_drop_expired_run_now``), unless something excuses it
    catchup_s = _oneshot_catchup_seconds()
    # A run before this slot (a run-now, ``extra_fire.settle``) is not a run of it.
    last_run = _parse_aware(d.job.get("last_run_at"))
    ran = last_run is not None and _instant_after(last_run, d.next_run_dt)
    if (unclaimed and not manual_run and overdue_s <= catchup_s and not ran
            and d.job.get("catch_up") is not False):
        d.job[LATE_FIRE_KEY] = int(late_s)
        logger.warning(
            "Job '%s': one-shot due %s is %.0f min past due (inside the %ds restart catch-up "
            "window) — firing late now",
            d.label, d.next_run, overdue_s / 60, int(catchup_s))
        return False
    # Due while a gateway drain held dispatch: its grace counts from the end of the hold. A claimed
    # one-shot already fired once, so it never gets the extension (that would re-dispatch it).
    if unclaimed and d.scan.now.timestamp() - grace_starts_at(
            cron_dir, due_at, ONESHOT_GRACE_SECONDS) <= ONESHOT_GRACE_SECONDS:
        return False
    if job_catches_up(d.job):
        if unclaimed and not manual_run:
            d.job[LATE_FIRE_KEY] = int(late_s)
        logger.info("Job '%s' missed its one-shot time %s; firing it once now (catch_up on).",
                    d.label, d.next_run)
        return False
    if unclaimed:
        from cron.jobs_oneshot_diagnostics import write_missed

        d.scan.on_saved.append(lambda job=d.job, due=d.next_run: write_missed(
            job, due, window_seconds=(
                ONESHOT_GRACE_SECONDS if job.get("catch_up") is False else catchup_s)))
        _note_occurrence(d.job["id"], ended="missed")
        d.scan.retire(d.job["id"])
        d.scan.on_saved.append(lambda job=d.job: record_cron_missed(job))
        d.scan.on_saved.append(lambda job=d.job, first=d.next_run: _book_missed(
            job, 1, first, "one-shot past its grace window; catch-up off", capped=False))
    return True


def _drop_expired_run_now(job: dict[str, Any], scan: _DueScan) -> bool:
    """``extra_fire.drop_expired`` on the stored record and on *job*, so this scan goes on with the slot under it. True:
    there is none, as the job's own run is over. The record ends here, for it is not a reminder that never ran."""
    asked, raw = job.get("next_run_at"), scan.find(job["id"]) if extra_fire.queued(job) else None
    before = dict(raw or {})
    if raw is None or not extra_fire.drop_expired(raw, scan.now):
        return False
    if extra_fire.lost_dispatches(before):  # the boot kept it for another start and paged nobody
        from cron import shutdown_replay

        scan.on_saved.append(lambda: shutdown_replay.page_dropped_run_now(before, scan.now))
    job["next_run_at"] = raw["next_run_at"]
    extra_fire.drop_markers(job)
    logger.warning("Job '%s': the run-now asked for at %s was not started within its grace; dropped. %s",
                   job.get("name", job["id"]), asked,
                   f"The job is still due at {raw['next_run_at']}" if raw["next_run_at"] else "Its own run is over")
    _note_occurrence(job["id"], ended="missed")
    scan.needs_save = True
    if raw["next_run_at"]:
        return False
    from cron.shutdown_replay import _claimed_attempt

    run = _claimed_attempt(str(job["id"]), {"at": asked})
    _settle_completed_oneshot(job, scan, run.get("finished_at") or run["claimed_at"])
    return True


def _oneshot_dispatch_limit_reached(job: dict[str, Any], scan: _DueScan) -> bool:
    """One-shot dispatch-limit guard; True when the job must not fire this tick.

    A finite one-shot claimed via claim_dispatch() whose tick died before mark_job_run has
    completed >= times while still looking due. Remove it instead of re-firing — unless THIS
    process is still running it (a run outliving the run_claim TTL is slow, not stale)."""
    repeat = job.get("repeat") or {}
    times = repeat.get("times")
    completed = repeat.get("completed", 0)
    if times is None or times <= 0 or completed < times:
        return False
    name = job.get("name", job.get("id", "?"))
    # A live run must never have its job record deleted underneath it (#62002): a run that outlives the
    # run_claim TTL (stream stall, laptop asleep mid-run) satisfies the same completed >= times +
    # expired-claim condition as a dead tick, but mark_job_run() still needs the record to land last_run_at
    # / last_status / last_delivery_error. If this process is still running the job, it is slow, not stale —
    # keep the entry and skip.
    if _job_running_in_this_process(job.get("id", "")):
        logger.info(
            "Job '%s': dispatch limit reached (%d/%d) but its run is still in flight in this "
            "process — keeping entry",
            name, completed, times)
        return True
    if job.get("last_run_at") is not None:
        # A record with last_run_at completed a real run and was re-armed without a budget reset
        # (old build or hand edit) — not the dead-tick case; warn so the removal leaves a trace.
        logger.warning(
            "Job '%s': one-shot dispatch limit reached (%d/%d) on a record that already completed "
            "a run (last_run_at=%s) — removing it WITHOUT firing. This record was re-armed "
            "without a budget reset (pre-#93615 store or hand edit); re-run it with "
            "'hermes cron resume <job> --run-now' (#93524).",
            name, completed, times, job.get("last_run_at"))
    else:
        logger.info(
            "Job '%s': one-shot dispatch limit reached (%d/%d) — removing stale due entry",
            name, completed, times)
    scan.retire(job["id"])
    # The claimed run never completed here by definition — leave an operator-visible diagnostic.
    from cron.jobs_oneshot_diagnostics import write_wedged
    write_wedged(job)
    return True


def _restore_taken_off(job: dict[str, Any], scan: _DueScan, rows: Optional[list]) -> Optional[str]:
    """``_restore_unclaimed_slot``, or its form by *rows*, the job's open occurrence rows, where they decide."""
    if rows is None:
        return _restore_unclaimed_slot(job, scan)
    return _restore_dispatch(job, scan, occurrence_store.unclaimed_dispatch(job, rows, scan.now))


def _restore_unclaimed_slot(job: dict[str, Any], scan: _DueScan) -> Optional[str]:
    """Put an occurrence the dispatcher advanced past but never claimed back on the schedule
    (#107485); returns the restored ``next_run_at`` or None. Restored ONCE: the stamp is dropped
    here, so the slot then meets the ordinary late / fast-forward / ``cron.catch_up_missed``
    policy like any other overdue instant — never a replay of every missed slot."""
    from cron.occurrences import unclaimed_pending_slot

    return _restore_dispatch(job, scan, unclaimed_pending_slot(job, scan.now))


def _restore_dispatch(job, scan, slot):
    if slot is None:
        return None
    logger.warning(
        "Job '%s' (%s): occurrence %s was taken off the schedule but never claimed "
        "(scheduler stopped before dispatch); restoring it as the due instant (was %s).",
        job.get("name", job.get("id")), job.get("id"), slot, job.get("next_run_at"))
    job["next_run_at"] = slot
    job.pop("pending_slot", None)
    rj = scan.find(job["id"])
    if rj is not None:
        rj.pop("pending_slot", None)
    scan.persist(job["id"], next_run_at=slot)
    return slot


# Last-warned monotonic time per one-shot id for _warn_oneshot_ledger_unavailable.
_ledger_unavailable_warned: dict[str, float] = {}


def _warn_oneshot_ledger_unavailable(job: dict[str, Any]) -> None:
    """One WARNING per one-shot per 10 min while the ledger cannot be read (t_9b3b6e4b)."""
    jid = str(job.get("id") or "")
    mono = time.monotonic()
    last = _ledger_unavailable_warned.get(jid)
    if last is not None and mono - last < _OVERDUE_ONESHOT_WARN_INTERVAL_SECONDS:
        return
    _ledger_unavailable_warned[jid] = mono
    logger.warning(
        "cron.oneshot.ledger_unavailable job=%s id=%s next_run_at=%s: executions ledger "
        "unreadable, cannot tell whether this one-shot already ran; not firing and not "
        "retiring it this tick", job.get("name"), jid, job.get("next_run_at"))


def _folded_once(job):
    return ((job.get('schedule') or {}).get('kind') == 'once' and not job.get('next_run_at')
            and job.get('last_run_at') and not job.get('fire_claim'))


def _settle_completed_oneshot(job: dict[str, Any], scan: _DueScan, completed_at: str) -> None:
    """Persist terminal completion for a one-shot the ledger proves ran, so the record stops
    re-evaluating every tick and the retention sweep can prune it. Idempotent: a finite budget
    is set to ``times``, never incremented past it."""
    repeat = dict(job.get("repeat") or {})
    times = repeat.get("times")
    if isinstance(times, int) and times > 0 and repeat.get("completed", 0) < times:
        repeat["completed"] = times
    fields: dict[str, Any] = {"repeat": repeat, "last_run_at": job.get("last_run_at") or completed_at}
    _complete_job_record(fields)
    job.update(fields)
    scan.persist(job["id"], **fields)


def _evaluate_due_job(job: dict[str, Any], scan: _DueScan, run_claim_ttl: float, latest=None) -> bool:
    """Decide whether one enabled, non-terminal job fires this tick, persisting any repairs.
    Ordering matters: recover missing next_run_at, repair timezone shifts, re-arm stale-error
    recurring jobs; then once due: re-anchor stale cron instants, fast-forward missed recurring
    runs, retire/guard one-shots, and finally stamp the run claim / dispatch record."""
    now = scan.now
    # Cross-process guard: another process's live one-shot run_claim (younger than TTL) — do NOT
    # re-dispatch. Malformed/future-dated claims (clock/TZ skew) count as stale, never eternally
    # fresh.
    if (
        job.get("schedule", {}).get("kind") == "once"
        and _claim_is_live(job.get("run_claim"), now, run_claim_ttl)
    ):
        return False

    if _drop_expired_run_now(job, scan):
        return False
    rows = _jobs_lock_state.occ_rows.get(str(job["id"]))
    next_run = _restore_taken_off(job, scan, rows) or job.get("next_run_at") or _recover_missing_next_run(job, scan)
    if not next_run:
        return False
    # A pinned job's stored instant must be normalized into ITS zone: the cron repair and
    # stale-lattice predicates below compare wall clocks, so the profile zone would make a due
    # occurrence look future-dated and re-anchor past it (the job then never fires).
    zone = jobs_time.zone_for_job(job)
    raw_next_run_dt = datetime.fromisoformat(next_run)
    d = _DueJob(job, scan, next_run, raw_next_run_dt, _ensure_aware(raw_next_run_dt, zone))
    kind = d.kind
    recurring = kind in {"cron", "interval"}
    # Intentionally string-exact on raw stored values: trigger_job stamps the SAME isoformat string
    # into both fields, and any rewrite of next_run_at (edit, re-anchor, fire-claim advance) must
    # invalidate the marker. Do not "fix" this with _ensure_aware normalization.
    manual_run = job.get("manual_run_at") == next_run
    from cron.occurrences import (
        LedgerUnavailable, completed_occurrence_at, rewound_watermark, scheduled_instant, spread_holds)

    try:
        completed_at = None if manual_run else completed_occurrence_at(job, next_run)
        watermark = None if manual_run or completed_at else rewound_watermark(job, next_run)
    except LedgerUnavailable:
        if not recurring:
            # An unreadable ledger proves nothing: never fire, retire or page a one-shot on it.
            _warn_oneshot_ledger_unavailable(job)
            return False
        completed_at = watermark = None  # recurring: a duplicate beats a silent skip
    if latest and not manual_run and (instant := scheduled_instant(next_run)):
        if latest > instant:
            completed_at, watermark = None, max(latest, watermark or "")
        elif latest == instant and not job.get("unreachable_retry"):
            completed_at = completed_at or latest
    if completed_at:
        _note_occurrence(job["id"], ended="done")
        if not recurring:
            _settle_completed_oneshot(job, scan, completed_at)
            return False
        new_next = d.recompute_next()
        if new_next:
            scan.persist(job["id"], next_run_at=new_next)
        return False
    if watermark:
        scan.rewound.append(str(job["id"]))
    if watermark and not recurring:
        return False  # a one-shot already completed at a later (rescheduled) instant: never replay
    if watermark:
        # Resume AFTER the newest completed occurrence, not at now: a slot between it and now
        # was genuinely missed and still flows through the ordinary catch-up policy below.
        resumed = compute_next_run(d.schedule, watermark, timezone=job.get("timezone"))
        if not resumed:
            return False
        scan.persist(job["id"], next_run_at=resumed)
        job["next_run_at"] = next_run = d.next_run = resumed
        d.raw_next_run_dt = datetime.fromisoformat(resumed)
        d.next_run_dt = _ensure_aware(d.raw_next_run_dt, zone)
    # After the watermark resume: a re-anchor from now would skip the make-up slots it restores.
    if kind == "cron" and not manual_run:
        if rows is None:
            if _reanchor_changed_cron_expr(d):
                return False
        else:
            slot = scheduled_instant(next_run)
            key = next((r.schedule_key for r in rows if r.due_at == slot and r.state in _OCC_WAITING), None)
            if _check_cron_schedule(d, key):
                return False
    # The offset-repair path exists to rescue jobs that FOLLOW the profile zone across a zone
    # change. A pinned job's instant legitimately carries its own offset, so repair can only
    # misfire on it — skip it entirely.
    if kind == "cron" and not manual_run and zone is None and _repair_timezone_shifted_cron(d):
        return False
    if not manual_run:  # a staggered restart re-fire is pending: leave its stamp alone
        d.next_run_dt = _rearm_stale_error_recurring(d)
    if _instant_after(d.next_run_dt, now) or spread_holds(job, d.next_run_dt, now):
        return False
    if recurring and not manual_run and job["id"] in scan.skip_slots:
        # Before the pending-slot stamp below: a stamped slot that nobody claims is restored and run late.
        if new_next := d.recompute_next():
            _note_occurrence(job["id"], ended="missed")
            scan.persist(job["id"], next_run_at=new_next)
        return False

    # Only the dispatch snapshot carries this field; never infer it from a later stamp.
    job["_scheduled_instant"] = None if manual_run else scheduled_instant(job.get("next_run_at"))

    if not manual_run and kind == "cron" and _reanchor_stale_cron(d):
        return False
    from cron.missed_runs import fast_forward_missed_recurring, late_window_seconds

    grace = late_window_seconds(job)
    if not manual_run and recurring and fast_forward_missed_recurring(d, grace):
        return False
    if kind == "once":
        if _retire_expired_oneshot(d, manual_run) or _oneshot_dispatch_limit_reached(job, scan):
            return False
        # Durably claim the one-shot for the DURATION of its run: a second scheduler process on the
        # same HERMES_HOME must not re-dispatch it while in flight, and advancing next_run_at by a
        # fixed window is not enough for a run that outlives a tick. The other process sees the
        # fresh claim and skips; mark_job_run() clears it. The TTL only covers a tick that DIES.
        claim = {"at": now.isoformat(), "by": _machine_id()}
        if d.outage:  # not for a restart catch-up, which is also past its grace
            claim["outage"] = True
        job["run_claim"] = claim
        scan.persist(job["id"], run_claim=claim)

    # Missed-run visibility: persist scheduled-vs-actual timing so separate CLI processes can show a
    # late catch-up. Recurring only — expired one-shots were retired above; manual triggers aren't
    # late.
    if not manual_run and recurring:
        lateness = max(0.0, _elapsed_seconds(now, d.next_run_dt))
        # See #99879.
        dispatch_stamp = {
            "scheduled_at": next_run,
            "dispatched_at": now.isoformat(),
            "lateness_seconds": round(lateness, 1),
            "kind": _classify_dispatch_lateness(lateness - job.get("_spread_seconds", 0), grace),
        }
        job["last_dispatch"] = dispatch_stamp
        # The tick advances next_run_at past this occurrence before any fire claim exists; the
        # stamp survives a process death in that window so the slot is restored, not lost.
        from cron.occurrences import pending_slot_stamp

        scan.persist(
            job["id"], last_dispatch=dispatch_stamp,
            pending_slot=pending_slot_stamp(next_run, now))
        # A new scheduled occurrence gets its own one restart re-fire (t_2b319a64): the count bounds
        # re-fires of ONE killed run, it is not a lifetime budget. Kept across nights it let one
        # drain-killed re-fire spend every later night's re-fire until a run happened to succeed.
        raw = scan.find(job["id"])
        if job.pop(RESTART_REQUEUE_COUNT_KEY, None) is not None and raw is not None:
            raw.pop(RESTART_REQUEUE_COUNT_KEY, None)
            scan.needs_save = True
    return True


def _outage_oneshot_waits_in_other_lane(raw_jobs: list[dict[str, Any]], lane: str) -> bool:
    """Whether a one-shot this *lane*'s scan did not look at is still due from a store outage: the
    recovery window must stay open until its own lane has scanned it."""
    from cron.lanes import job_lane

    cron_dir = _current_cron_store().cron_dir
    for job in raw_jobs:
        if ((job.get("schedule") or {}).get("kind") != "once" or job_lane(job) == lane
                or job.get("run_claim") or not is_job_runnable(job)):
            continue
        due_at = _parse_aware(job.get("next_run_at"))
        if due_at is not None and store_health.outage_covers(
                cron_dir, due_at.timestamp(), ONESHOT_GRACE_SECONDS):
            return True
    return False


def _get_due_jobs_locked(lane: str = "all", hold_recurring_agents: Optional[str] = None,
                         hold_exempt: Collection[str] = (), named_rows_only: bool = False,
                         skip_slots: Collection[str] = ()) -> list[dict[str, Any]]:
    """Inner implementation of get_due_jobs(); must be called with _jobs_lock held."""
    from cron.agent_hold import drop_held
    from cron.lanes import job_lane
    from cron.runs_on import rows_for_this_host

    raw_jobs = load_jobs()
    enabled = _occurrence_mode() == "on"
    local = rows_for_this_host(raw_jobs, named_rows_only=named_rows_only)
    normalized = _normalize_due_scan_records(local) if enabled else False
    done = _read_slots([j for j in local if j.get("id")], enabled, scan=True)
    if not enabled:
        _bring_up_occurrences(raw_jobs, named_rows_only)
    scan = _DueScan(raw_jobs, _hermes_now(), skip_slots=skip_slots)
    scan.needs_save = normalized if enabled else _normalize_due_scan_records(raw_jobs)
    jobs = [_apply_skill_fields(j) for j in copy.deepcopy(local if enabled else raw_jobs)]
    # One-shot run-claim TTL, resolved once per scan (see _oneshot_run_claim_ttl_seconds).
    run_claim_ttl = _oneshot_run_claim_ttl_seconds()

    # Retention sweep: completed one-shots are kept for inspection but must not accumulate forever.
    # The same GC pass reaps abandoned per-job fire-fence pathnames; a live holder makes the
    # non-blocking lock probe fail closed (#830).
    _reap_stale_fire_locks({job_id for job in raw_jobs if (job_id := job.get("id"))})
    if not getattr(_jobs_lock_state, "occ_unavailable", False) and _sweep_completed_oneshots(
            local if enabled else raw_jobs, scan.now, removed_ids=scan.removed):
        if enabled:
            raw_jobs[:] = [j for j in raw_jobs if str(j.get('id')) not in scan.removed]
        scan.needs_save = True
        jobs = [j for j in jobs if scan.find(j.get("id")) is not None]
    # Lane scope (cron/lanes.py): drop the other lane's jobs BEFORE anything below can persist a
    # claim, a requeue or a re-anchored next_run_at on them. Store-wide hygiene above runs in both.
    if lane != "all":
        jobs = [j for j in jobs if job_lane(j) == lane]
    if not enabled:
        jobs = rows_for_this_host(jobs, named_rows_only=named_rows_only)
    if hold_recurring_agents:
        jobs = drop_held(jobs, hold_recurring_agents, hold_exempt, scan.now)

    due = []
    requeue_fired: list[Any] = []
    for job in jobs:
        # Per-job containment: one malformed record must never abort the whole scan. Normalization
        # above repairs known shapes; this catches FUTURE variants so healthy siblings still
        # run/persist.
        try:
            if is_terminal_job(job) and not _is_recoverable_error_job(job):
                continue
            if not job.get("enabled", True):
                continue
            if _has_pause_marker(job):
                _self_disable_half_paused(job, scan)
                continue
            # A run killed by the gateway restart drain re-fires once, staggered (#1301/#1548).
            if getattr(_jobs_lock_state, "occ_unavailable", False) and job.get("schedule", {}).get("kind") == "once":
                _warn_oneshot_ledger_unavailable(job)
                continue
            if _folded_once(job) and not job.get('replay_pending'):
                _settle_completed_oneshot(job, scan, job['last_run_at'])
                continue
            if _apply_restart_requeue(job, raw_jobs, scan.now, requeue_fired):
                scan.needs_save = True
            skew_cuts.note_lost(job, scan)
            decision, edited = done.get(str(job["id"])), _moved_hold_edited(job, scan)
            if decision and decision.blocked and not edited:
                continue
            if _evaluate_due_job(job, scan, run_claim_ttl, decision.latest if decision else None):
                due.append(job)
        except Exception:
            logger.exception(
                "Skipping malformed cron job %r during due scan",
                job.get("name") or job.get("id") or "?")

    _warn_overdue_oneshots_not_due(jobs, due, scan.removed, scan.now)
    from cron.occurrences import REWOUND_BURST_MARKER, rewound_burst_payload

    rewound = scan.rewound
    if lane != "all":
        # The burst threshold counts one rewound store, not one lane's half of it: union this
        # lane's ids with the other lane's from the last RUNNER_CYCLE_S (AC-16).
        from cron.lanes import merge_rewound_lanes

        rewound = merge_rewound_lanes(
            _current_cron_store().cron_dir, lane, scan.rewound, scan.now)
    burst = rewound_burst_payload(rewound, scan.now.isoformat())
    if burst:
        _write_marker(REWOUND_BURST_MARKER, json.dumps(burst) + "\n", ".rewound_burst_")

    if scan.needs_save:
        try:
            save_jobs(raw_jobs, removed_ids=scan.removed or None, finished=True)
        except OSError as exc:  # repairs live in memory; the next tick retries the persist
            store_health.note_unwritable(exc, "due-scan repairs not persisted", "scan")
            return due
        for rj in scan.paused:
            _journal_toggled(True, rj)
    # Only now is a skipped one-shot claimed or durably due on disk: normal grace applies again.
    # A scan that could not read the rows has skipped every one-shot.
    if not getattr(_jobs_lock_state, "occ_unavailable", False) and (
            lane == "all" or not _outage_oneshot_waits_in_other_lane(raw_jobs, lane)):
        store_health.end_recovery_window(_current_cron_store().cron_dir)
    for emit in scan.on_saved:
        emit()
    return due


# Last-warned monotonic time per one-shot id for _warn_overdue_oneshots_not_due.
_overdue_oneshot_warned: dict[str, float] = {}
_OVERDUE_ONESHOT_WARN_INTERVAL_SECONDS = 600.0


def _warn_overdue_oneshots_not_due(
    jobs: list[dict[str, Any]],
    due: list[dict[str, Any]],
    removed_ids: set[str],
    now: datetime,
) -> None:
    """Name the reason a past-due, never-run one-shot was left out of this scan.

    Every skip in the due-scan that can hold back a one-shot (disabled, terminal
    state, a live run/fire claim, a ``next_run_at`` parked after ``run_at``) is
    silent. On 2026-09-30 a 09:45 one-shot (28a5a721bb20) was skipped by every
    tick until it was removed by hand at 09:51, and nothing in the logs said why.
    This logs one WARNING per job per 10 min with the fields that decide it.
    """
    due_ids = {str(j.get("id")) for j in due}
    for job in jobs:
        try:
            schedule = job.get("schedule") or {}
            if schedule.get("kind") != "once" or job.get("last_run_at"):
                continue
            if job.get("state") == "paused" or job.get("paused_at"):
                continue  # operator pause: intentional, not a miss
            jid = str(job.get("id") or "")
            if not jid or jid in due_ids or jid in removed_ids:
                continue
            run_at = schedule.get("run_at") or job.get("next_run_at")
            if not run_at:
                continue
            overdue = (now - _ensure_aware(datetime.fromisoformat(run_at))).total_seconds()
            if overdue <= ONESHOT_GRACE_SECONDS:
                continue
            last = _overdue_oneshot_warned.get(jid)
            mono = time.monotonic()
            if last is not None and mono - last < _OVERDUE_ONESHOT_WARN_INTERVAL_SECONDS:
                continue
            _overdue_oneshot_warned[jid] = mono
            logger.warning(
                "cron.oneshot.overdue_not_due job='%s' id=%s run_at=%s overdue=%ds "
                "next_run_at=%s enabled=%s state=%s run_claim=%s fire_claim=%s "
                "manual_run_at=%s repeat=%s",
                job.get("name", jid),
                jid,
                run_at,
                int(overdue),
                job.get("next_run_at"),
                job.get("enabled", True),
                job.get("state"),
                job.get("run_claim"),
                job.get("fire_claim"),
                job.get("manual_run_at"),
                job.get("repeat"),
            )
        except Exception:
            logger.debug("overdue one-shot diagnostic failed", exc_info=True)


# --- Run output ---

# Per-run output files (`cron/output/<job>/<timestamp>.md`) are capped so a frequent job can't fill
# the disk.
# Unlike the quick-snapshot store (`hermes_cli.backup`, capped at 20) it had no retention, so a
# frequently-scheduled job on a long-running deploy accumulated one file per run forever and could fill the
# disk (#52383). Keep the most recent N files per job; a non-positive value disables pruning (opt-out).
_CRON_OUTPUT_DEFAULT_KEEP = 50


def _cron_output_keep() -> int:
    """Per-job output-file retention cap (``cron.output_retention``)."""
    return _cron_config_number("output_retention", _CRON_OUTPUT_DEFAULT_KEEP, int)


def _prune_job_output(job_output_dir: Path, keep: int) -> int:
    """Remove the oldest ``*.md`` run-output files beyond *keep*; returns count deleted. Filenames
    are timestamps, so a reverse lexical sort is newest-first. Non-positive *keep* disables pruning;
    failures are swallowed so they can never break output saving."""
    if keep <= 0:
        return 0
    try:
        files = sorted(
            (f for f in job_output_dir.glob("*.md") if f.is_file()),
            key=lambda f: f.name, reverse=True)
    except OSError:
        return 0
    deleted = 0
    for stale in files[keep:]:
        try:
            stale.unlink()
            deleted += 1
        except OSError as exc:
            logger.debug("Failed to prune cron output %s: %s", stale.name, exc)
    return deleted


def save_job_output(job_id: str, output: str, *, stem: Optional[str] = None):
    """Save job output to file. A caller that may save the same report twice passes its own ``stem``, so
    the second write replaces the first; it starts with the timestamp, which is what pruning sorts on."""
    ensure_dirs()
    job_output_dir = _job_output_dir(job_id)
    _ensure_cron_dir(job_output_dir)
    _secure_dir(job_output_dir)
    output_file = job_output_dir / f"{stem or _hermes_now().strftime('%Y-%m-%d_%H-%M-%S')}.md"
    atomic_write_text(output_file, output, tmp_prefix=".output_", mode=0o600)
    _secure_file(output_file)
    # Bound per-job output growth so long-running deploys don't fill the disk (#52383).
    _prune_job_output(job_output_dir, _cron_output_keep())
    return output_file


# --- Skill reference rewriting (curator integration) ---

def _canonical_skill_ref(raw: Any) -> str:
    """Reduce a job skill reference (possibly an absolute path) to the bare name the curator matches
    on, resolving as the scheduler does — otherwise a path-referencing job's skill looks
    unreferenced and gets archived. Falls back to plain cleanup so a broken import can never lose
    a name."""
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        from agent.skill_utils import normalize_skill_lookup_name
        value = normalize_skill_lookup_name(value) or value
    except Exception:
        logger.debug("referenced_skill_names: could not normalize skill ref %r", raw, exc_info=True)
    return value.strip().lstrip("/")


def referenced_skill_names() -> set[str]:
    """Skill names referenced by ANY cron job, deliberately including paused/disabled ones (resuming
    must still find them); the curator protects these from inactivity archival. Canonicalized as the
    scheduler does, so absolute paths are protected too. A corrupt store yields an empty set."""
    try:
        jobs = load_jobs()
    except Exception:
        logger.debug("referenced_skill_names: failed to load cron jobs", exc_info=True)
        return set()
    return {
        cleaned
        for job in jobs
        if isinstance(job, dict)
        for name in _normalize_skill_list(job.get("skill"), job.get("skills"))
        if (cleaned := _canonical_skill_ref(name))
    }


def rewrite_skill_refs(
    consolidated: Optional[dict[str, str]] = None, pruned: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Rewrite cron job skill references after a curator consolidation pass (a job listing a
    consolidated/pruned skill would otherwise run without it). Consolidated names map to their
    umbrella target without duplication, pruned names are dropped, ordering is preserved, and the
    legacy ``skill`` field is realigned. Returns ``{"rewrites": [{job_id, job_name, before,
    after, mapped, dropped}, ...], "jobs_updated": N, "jobs_scanned": M}``. Load/save exceptions
    propagate."""
    consolidated = dict(consolidated or {})
    # A skill listed in both wins as "consolidated" — it has a target, the more useful outcome.
    pruned_set = set(pruned or []) - set(consolidated.keys())
    if not consolidated and not pruned_set:
        return {"rewrites": [], "jobs_updated": 0, "jobs_scanned": 0}

    with _jobs_lock():
        jobs = load_jobs()
        rewrites: list[dict[str, Any]] = []
        for job in jobs:
            skills_before = _normalize_skill_list(job.get("skill"), job.get("skills"))
            if not skills_before:
                continue
            mapped: dict[str, str] = {}
            dropped: list[str] = []
            new_skills: list[str] = []
            for name in skills_before:
                if name in consolidated:
                    target = consolidated[name]
                    mapped[name] = target
                    if target and target not in new_skills:
                        new_skills.append(target)
                elif name in pruned_set:
                    dropped.append(name)
                elif name not in new_skills:
                    new_skills.append(name)
            if not mapped and not dropped:
                continue
            job["skills"] = new_skills
            job["skill"] = new_skills[0] if new_skills else None
            rewrites.append({
                "job_id": job.get("id"),
                "job_name": job.get("name") or job.get("id"),
                "before": list(skills_before),
                "after": list(new_skills),
                "mapped": mapped,
                "dropped": dropped,
            })
        if rewrites:
            save_jobs(jobs)
            logger.info("Curator rewrote skill references in %d cron job(s)", len(rewrites))
        return {"rewrites": rewrites, "jobs_updated": len(rewrites), "jobs_scanned": len(jobs)}
