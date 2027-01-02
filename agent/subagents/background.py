#!/usr/bin/env python3
"""Async (background) delegation registry behind ``delegate_task(background=true)``.

The parent dispatches a subagent on a module-level daemon executor and returns a handle
immediately. On completion a ``type="async_delegation"`` event (self-contained task-source
block) is pushed onto the SHARED ``process_registry.completion_queue`` the CLI/gateway drain
while idle, so results surface as a NEW turn (never mid-turn) and inherit its de-dup and
crash-recovery wiring. Only the async lifecycle lives here; the child run is an injected ``runner``.

Fork durability layer: the JSON registry in ``tools.async_delegation_store`` is the canonical
restart-durable record (dispatch attempts, terminal outbox, boot-scoped cancel attribution); the store's
``async_delegations`` ledger is the delivery mirror (``store.delegation_mirror``). Consumers of the shared queue run
under the producer's profile via ``_producer_scoped``."""

from __future__ import annotations

import collections
import contextvars
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from approval import notify_lease
from hermes_cli import backend_retirement
from hermes_constants import get_hermes_home, hermes_home_key
from persistence import AuthorityRefusal
from persistence.authority.coordination import (
    DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_ORPHAN_STALE_SECONDS,
    DELEGATION_REPLAY_MAX_AGE_SECONDS, DELEGATION_TASK_FIELDS, OwnerStamp,
)
from persistence.authority.delegation_mirror import (
    DELIVERY_PARKED, CanonicalCompletion, UndeliverableTerminal, same_completion_event as _same_completion_event,
)
from agent.daemon_pool import DaemonThreadPoolExecutor
from storage_user_copy import error_type_name
from tools import async_delegation_store as _store
from tools.delegation_store import spill
from tools.delegation_store.held import registry_refusal
from tools.delegation_unit_store import import_pending
from tools.context import propagate_context_to_thread
from agent.subagents.auto_resume import waiting_on_resume
from agent.subagents.live_log import show_transcript_paths
from agent.subagents.worker_ledger import worker_ledger, require_ledger_owner
from agent.subagents.progress import SUBAGENT_FAILURE_STATUSES
from agent.subagents.receipts import mark_shared_workspace
from agent.subagents import runner_output as _output
from agent.subagents.redaction import redact_child_result, redact_completion_event, unwrap_parent_copies, with_stored_errors

logger = logging.getLogger(__name__)

# The daemon executor lives in agent.daemon_pool; fork tests patch it here.
_DaemonThreadPoolExecutor = DaemonThreadPoolExecutor

# ── Module-level state ──────────────────────────────────────────────────────
# Persistent daemon executor (never a `with ThreadPoolExecutor()` block, which
# would join on exit and defeat async); daemon workers can't hang a hard exit.
_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()
_executor_max_workers: int = 0

_records_lock = threading.Lock()
# delegation_id -> record dict; kept for the run plus a short completed tail.
_records: dict[str, dict[str, Any]] = {}
# A closed session's token -> the (field, value) selectors a new dispatch is refused for (``refuse_for_session``),
# and each selector -> the tokens refusing it, so a dispatch checks its own selectors, not every fence.
_refused: dict[Any, frozenset] = {}
_refused_by: dict[tuple, set] = {}
_FENCED_FIELDS = ("session_key", "parent_session_id")

ADMISSION_FAILED = "admission_failed"
ADMISSION_ERROR = ("Failed to schedule async delegation: could not confirm durable registration. "
                   "Background work was not started.")
ADMISSION_CONFLICT_ERROR = ("Failed to schedule async delegation: its delegation ID is already recorded. "
                            "Background work was not started.")
SESSION_CLOSED = {"status": "rejected", "reason": "session_closed", "error": "This session was closed (exit or /new): no new background work."}
# The backend is retiring: no background work is admitted, so the caller may still run it inline.
RETIRING = "retiring"
# The ledger refused the dispatch (``delegation_capacity``): too many child reports are still owed.
REPORTS_FULL = "reports_full"
_REPORTS_FULL_ERROR = ("Async delegation refused: this profile has reached its limit for outstanding background "
                       "reports, including work still running in other chats. Delivering those reports frees slots; "
                       "or run this task synchronously (background=false).")
_MAX_REGISTRY_RECORDS = _store.MAX_REGISTRY_RECORDS
_sync_fallback_registry_cap = 0
# Completed records retained (in memory and in the ledger) for status queries.
_MAX_RETAINED_COMPLETED = 50
# Cap retried deliveries so an unroutable row converges to terminal 'dropped'.
_MAX_DELIVERY_ATTEMPTS = DELEGATION_MAX_DELIVERY_ATTEMPTS
# Pending completions older than this are dropped on restart replay instead of
# re-run as a full-context turn; 48h keeps weekend results deliverable.
_MAX_COMPLETION_REPLAY_AGE_S = DELEGATION_REPLAY_MAX_AGE_SECONDS
# A delivery claim older than this is abandoned and may be re-claimed.
_CLAIM_LEASE_S = DELEGATION_CLAIM_STALE_SECONDS
_DB_LOCK = threading.Lock()

# ── Orphaned-completion sweep ────────────────────────────────────────────────
# Startup replay runs once per process, so a completion whose owner died while THIS process was
# already running (a desktop reload) would wait for the next restart (#97202). Delivery loops (gateway
# watcher, TUI poller) sweep each home they serve at most once per interval.
ORPHAN_SWEEP_INTERVAL_S = 30.0
# Idle time before a dead owner's pending row is re-offered; keeps the sweep off a row just touched.
_ORPHAN_STALE_S = DELEGATION_ORPHAN_STALE_SECONDS
_orphan_lock = threading.Lock()
# (home key, delegation_id) put on this process's queue by replay or sweep and not re-offered while
# that copy is alive. A consumer that discards its copy with the row still pending hands it back
# (``return_completion_offer``); the delivery claim stays the only thing that settles the row.
_offered: set = set()
# Delegation ids this process first offered from its startup replay. Their copies carry
# ``startup_replay`` on the sweep's later re-offers too, so a refused one stays gated.
_startup_replayed: set = set()
# (home key, delegation_id) whose unowned drop this process already counted as a delivery attempt.
_drop_counted: set = set()
_last_orphan_sweep: dict[str, float] = {}
# (home key, delegation_id) -> when the sweep last re-offered a lost copy. A consumer that keeps
# handing the copy back would otherwise be re-offered every tick: re-offering touches no ledger
# column, so each re-offer gets its own ``_CLAIM_LEASE_S`` here, and only the first one warns.
_reoffered_at: dict[tuple[str, str], float] = {}
# delegation_id -> number of copies a consumer holds off-queue (``mark_copy_held``). The sweep counts
# them as live alongside the queued ones, so it never adds a duplicate beside a held copy.
_held_copies: collections.Counter = collections.Counter()
_held_lock = threading.Lock()  # taken after a queue's mutex, never before

# ── Stale-delegation detection (progress-based, on by default) ──────────────
# A runner wedged before returning never reaches its finalizer, so it would show
# "dispatched" forever. No wall-clock timeout (heavy work must never be killed for
# taking long): one monitor thread samples per-dispatch PROGRESS via an injected
# ``progress_fn``; a frozen child is interrupted, given a grace window to unwind via
# the normal finalize path, and only force-finalized (terminal ``stalled`` event) if
# it never returns. Thresholds mirror child_run's sync heartbeat monitor.
_STALE_CHECK_INTERVAL = 30.0
_STALE_IDLE_SECONDS = 450.0
_STALE_IN_TOOL_SECONDS = 1200.0
_STALL_GRACE_SECONDS = 120.0

_monitor_lock = threading.Lock()
_monitor_thread: Optional[threading.Thread] = None
_monitor_stop = threading.Event()

_LIVE_STATES = {"running", "stalling", "finalizing"}
_ACTIVE_STATES = ("running", "stalling")
# Routing origin persisted at dispatch so a restart-recovered completion can
# reconstruct a full SessionSource (scope_id drives relay tenant egress).
_ROUTING_KEYS = ("scope_id", "user_id", "user_name")
# Structured stall metadata — additive, present only on stall finalizations.
_STALL_META_KEYS = ("stalled_after_quiet_seconds", "stall_threshold_seconds", "stall_phase", "stall_grace_seconds")
# Private stall bookkeeping on the record -> public field in list_async_delegations().
_STALL_FIELD_MAP = (("_stall_quiet_seconds", "stalled_after_quiet_seconds"),
                    ("_stall_threshold_seconds", "stall_threshold_seconds"), ("_stall_in_tool", "stall_in_tool"))


# ── Fork durable registry (JSON canonical, tools.async_delegation_store) ────
def _max_async(value: Optional[int]) -> int:
    """None -> delegation.max_concurrent_children, the one bound every production caller already passes."""
    if value is not None:
        return value
    from agent.subagents.spawn import _get_max_async_children  # the dispatcher's own bound
    return _get_max_async_children()


def _registry_path():
    return _store.registry_path()


def _write_registry_for_tests(registry: dict[str, Any]) -> None:
    _store.write_for_tests(registry)


def _locked_registry(*, timeout: float = 5.0):
    return _store.locked_registry(timeout=timeout)


def is_boot_id_alive(boot_id: str) -> bool:
    return _store.is_boot_id_alive(boot_id)


def current_boot_id() -> str:
    """This process's boot id, or "" when it cannot be computed.

    Shutdown paths use this to scope their durable cancel to their OWN
    records. Failing to "" preserves the pre-existing unscoped behavior rather
    than silently skipping a cancel the caller is entitled to make.
    """
    try:
        from gateway.status import get_current_boot_id

        return get_current_boot_id() or ""
    except Exception:  # pragma: no cover - shutdown must never raise
        return ""


def observability_counters() -> dict[str, int]:
    return {"sync_fallback_registry_cap": _sync_fallback_registry_cap}


def _record_profile_home(record: dict[str, Any]) -> Optional[Path]:
    value = record.get("registry_profile_home")
    return Path(value) if value else None


# ── Durable ledger (the profile store's async_delegations) ──────────────────
def _scope(home: Optional[Path] = None):
    from persistence_assembly import profile_scope
    return profile_scope(home=home) if home is not None else profile_scope()


def _ledger_exists(home: Optional[Path] = None):
    """Whether the ledger's store exists yet; a read or a sweep never creates it."""
    from persistence_assembly import store_exists
    return store_exists(_scope() if home is None else _scope(home))


def _ledger(home: Optional[Path] = None):
    """A handle on the ledger's store through the profile's registered writer; the caller closes it."""
    from agent.runtime_session_store import WorkerPersistenceError, is_worker_process
    if is_worker_process():
        raise WorkerPersistenceError('worker_delegation_ledger_unavailable')
    from persistence_assembly import open_persistence
    return open_persistence(_scope() if home is None else _scope(home))


def _ledger_reader():
    """A read-only handle on the ledger's store, which opens no store writer; the caller closes it."""
    from persistence_assembly import open_persistence_reader
    return open_persistence_reader(_scope().profile_dir)


def _capture_routing_origin() -> dict[str, Any]:
    """Snapshot scope_id/user_id/user_name on the PARENT thread (the daemon worker
    has no contextvars) so a restart-replayed completion can rebuild a SessionSource.
    Best-effort: empty values are omitted."""
    try:
        from gateway.session_context import get_session_env
        return {k: v for k in _ROUTING_KEYS if (v := get_session_env(f"HERMES_SESSION_{k.upper()}", ""))}
    except Exception:
        return {}


def _dispatch_task(record: dict[str, Any]) -> dict[str, Any]:
    fields = (*DELEGATION_TASK_FIELDS, "task_transcripts", "hide_transcript_paths", *_ROUTING_KEYS)
    task = {key: record[key] for key in fields if key in record}
    task["registration_id"] = record["_registration_id"] = uuid.uuid4().hex
    try:
        task["owner_cwd"] = os.getcwd()
    except OSError:
        pass
    return task


def _persist_dispatch(record: dict[str, Any], *siblings: dict[str, Any]) -> None:
    if remote := worker_ledger():
        return remote.dispatch(record, siblings)
    try:
        from gateway.status import get_process_start_time
        owner_started_at = get_process_start_time(os.getpid())
    except Exception:
        owner_started_at = None
    task_payload = _dispatch_task(record)
    others = [(item["delegation_id"], _dispatch_task(item)) for item in siblings]
    with _DB_LOCK, _ledger() as store:
        store.coordination.record_delegation_dispatch(
            delegation_id=record["delegation_id"], origin_session=record.get("session_key", ""),
            origin_ui_session_id=record.get("origin_ui_session_id", ""),
            parent_session_id=record.get("parent_session_id"), dispatched_at=record["dispatched_at"],
            owner=OwnerStamp(pid=os.getpid(), started_at=owner_started_at), task=task_payload, siblings=others,
            origin_session_id=record.get("origin_session_id", ""))
    try:
        _prune_durable_records()
    except Exception:  # health: allow BLE001 -- cleanup cannot invalidate a committed dispatch
        logger.warning("Failed to prune delegation history after admitting %s", record["delegation_id"], exc_info=True)


def _prune_durable_records() -> None:
    """Bound settled history, preferring delivered records for deletion; pending promises are never pruned."""
    require_ledger_owner()
    with _DB_LOCK, _ledger() as store:
        store.coordination.prune_delegation_ledger()


class _Unarchivable(dict):
    """Stands for a result JSON cannot preserve exactly. A dict SUBCLASS on purpose:
    ``_store.exact_json_archive`` accepts plain dicts only, so it is never stored as the exact result."""


def _redacted_for_archive(result: Any) -> Any:
    """The forced secret projection a persisted copy carries (``delegation_redaction`` policy). The result is
    untrusted runner output: redaction reads the exact JSON archive of it, never the runner's own objects,
    and a result with no exact archive has none after redaction either."""
    if result is None:
        return None
    archived = _store.exact_json_archive(unwrap_parent_copies(result))
    if archived is None:
        return _Unarchivable()
    return redact_child_result(archived) if isinstance(archived, dict) else archived


def _canonical_completion(event: dict[str, Any], result: Any, disposition: Optional[str] = None) -> CanonicalCompletion:
    """The mirror's view of a registry event. The mirror stores the exact result or none at all: json.dumps would
    otherwise persist a silently transformed object that later reads back as the original result."""
    archived = _store.exact_json_archive(result)
    if archived is None and result is not None:
        logger.warning("Async delegation %s: durable result mirror unavailable", event["delegation_id"])
    return CanonicalCompletion(event=event, result=archived, result_supplied=result is not None,
                               compacted=_store.is_compacted_payload(event), disposition=disposition)


def _persist_completion(event: dict[str, Any], result: dict[str, Any], *, delivery: str = "pending") -> Optional[str]:
    """*delivery* ``delivered``: a unit whose every child waits on a promised automatic resume is recorded but never
    offered (restart recovery must not resurrect it). An event of the fork registry (``event_id``) is synced by its
    identity: a consumer may have accepted THIS event before the mirror write, and a late old token must not
    acknowledge a new result. An event without one keeps the row's receipt the same way; only a row a session
    stop dropped takes the ledger's own write, which strips the retry promises."""
    event = redact_completion_event(event)
    if remote := worker_ledger():
        return remote.complete(event, redact_child_result(result), delivery)
    completion = _canonical_completion(event, _redacted_for_archive(result), delivery if delivery != "pending" else None)
    with _DB_LOCK, _ledger() as store:
        if event.get("event_id"):
            return store.delegation_mirror.sync_completion(completion)
        receipt = store.delegation_mirror.get_delegation_receipt(delegation_id=event["delegation_id"])
        if receipt is not None and receipt.delivery_state != "dropped":
            store.delegation_mirror.sync_completion(completion)
            receipt = store.delegation_mirror.get_delegation_receipt(delegation_id=event["delegation_id"])
            return receipt.delivery_state if receipt is not None else None
        return store.coordination.record_delegation_completion(
            delegation_id=event["delegation_id"], state=event.get("status", "completed"),
            completed_at=event.get("completed_at", time.time()), event=event, result=completion.result, delivery=delivery)


def _canonical_terminal(registry, delegation_id):
    """Resolve current-attempt terminal evidence while holding the JSON lock."""
    terminal = _store.canonical_terminal(registry, delegation_id, path=_registry_path())
    if terminal is None:
        return None
    return {**terminal, "payload": {**terminal["payload"],
            "_registry_profile_home": str(_registry_path().parent.parent)}}


def _note_delivery_attempt(delegation_id: str) -> None:
    """Count a drop of an unowned copy. Only a pending row spends budget: a startup-replayed duplicate can
    reach the drop after the live copy was already delivered."""
    with _DB_LOCK, _ledger() as store:
        store.delegation_mirror.note_delivery_attempt(delegation_id=delegation_id)


def record_unit_child(delegation_id: str, entry: dict[str, Any]) -> Optional[str]:
    """Durably record ONE finished child of a still-running multi-child unit on the unit's own row, so a crash before
    the unit joins loses only the children that had not finished. Stored in ``result_json`` (overwritten by the real
    result at finalize); ``recover_abandoned_delegations`` replays it. Best-effort: a failed write costs recovery
    fidelity, never the live result."""
    entry = redact_child_result(entry)
    if isinstance(entry.get("task_index"), int):  # a stall or runner crash keeps it (``_keep_finished_children``)
        with _records_lock:
            if (record := _records.get(delegation_id)) is not None and record.get("status") in _ACTIVE_STATES:
                record.setdefault("_finished_children", {})[entry["task_index"]] = entry
    if remote := worker_ledger():
        return remote.child(delegation_id, entry)
    try:
        with _DB_LOCK, _ledger() as store:
            return store.coordination.record_unit_child(delegation_id=delegation_id, entry=entry)
    except Exception:
        logger.warning("Async delegation %s: could not record finished child %s", delegation_id, entry.get("task_index"), exc_info=True)


def _recovered_results(task: dict[str, Any], stored: Any, error: str) -> Optional[list[dict[str, Any]]]:
    """Per-task results for an abandoned unit: recorded children as they finished, the rest ``unknown``."""
    partial = stored if isinstance(stored, dict) else {}
    if not (task.get("is_batch") and partial.get("partial") and partial.get("results")):
        return None
    recorded = {r["task_index"]: r for r in partial["results"] if isinstance(r.get("task_index"), int)}
    indexes = task.get("task_indexes") or list(range(len(task.get("goals") or [])))
    results = [recorded.get(i) or {"task_index": i, "status": "unknown", "summary": None, "error": error} for i in indexes]
    mark_shared_workspace(results)
    return results


def _owner_liveness() -> Optional[Callable[[Any, Any], bool]]:
    """``alive(owner_pid, owner_started_at)`` over the shared drift-tolerant start-time comparator,
    or None when the liveness probes cannot be imported."""
    try:
        from gateway.status import _pid_exists, get_process_start_time, start_time_fingerprints_match
    except Exception:
        return None

    def alive(pid, started) -> bool:
        return bool(pid) and _pid_exists(int(pid)) and (
            started is None or start_time_fingerprints_match(started, get_process_start_time(int(pid)) or 0))
    return alive


#: Set while a booting gateway has yet to claim the units it will relaunch (t_dd69a5c6).
relaunch_claim_pending = threading.Event()


def _relaunched_here(canonical: dict[str, Any]) -> bool:
    """A gateway is about to relaunch this unit, or its relaunch runs in a live process: its outcome is still to come."""
    owner = str((canonical.get("attempt") or {}).get("owner_boot_id") or "")
    return relaunch_claim_pending.is_set() or bool(owner and _store.is_boot_id_alive(owner))


# Evidence-less terminal records already reported this boot (warned once, then DEBUG).
_NO_EVIDENCE_WARNED: set[str] = set()


def _canonical_evidence(registry: dict[str, Any], mirrored, invalid_ids: Optional[set[str]]):
    """``(completions, undeliverable, settled ids)`` the registry holds for the ``mirrored`` rows. A settled id is one
    whose outcome the registry owns, so a dead owner stamp on its row says nothing about it."""
    completions: list[CanonicalCompletion] = []
    undeliverable: list[UndeliverableTerminal] = []
    settled: set[str] = set()
    for delegation_id in sorted(mirrored):
        try:
            terminal = _canonical_terminal(registry, delegation_id)
        except Exception:
            if invalid_ids is not None:
                invalid_ids.add(delegation_id)
            settled.add(delegation_id)
            logger.warning("Could not recover delegation %s; invalid canonical evidence", delegation_id, exc_info=True)
            continue
        if terminal is not None:
            settled.add(delegation_id)
            completions.append(_canonical_completion(terminal["payload"], terminal["execution_result"], terminal["state"]))
            continue
        canonical = registry["records"].get(delegation_id) or {}
        if (canonical.get("state") in {"running", "recoverable"}
                and ((canonical.get("execution") or {}).get("detached") or _store.is_kanban_record(canonical)
                     or _relaunched_here(canonical))):
            settled.add(delegation_id)
            continue  # its child (or kanban unit, or relaunch) outlives the owner; that unit owns the outcome
        if canonical.get("state") not in {"done", "failed", "cancelled"}:
            continue
        settled.add(delegation_id)
        metadata = canonical.get("terminal")
        if metadata is None or metadata.get("completed_at") is None:
            metadata = _store.cancel_terminal_evidence(canonical) or metadata
        if metadata is not None and metadata.get("completed_at") is not None:
            # No envelope means no delivery or acceptance to synthesize: only a row without an event takes these.
            result = metadata.get("result")
            if result is None and metadata.get("error"):
                result = {"status": metadata["status"], "error": metadata["error"]}
            undeliverable.append(UndeliverableTerminal(delegation_id=delegation_id, status=metadata["status"],
                                                       completed_at=metadata["completed_at"], result=with_stored_errors(result)))
            continue
        # Recovery sweeps every ~30 s; nothing changes this record until it is pruned.
        (logger.debug if delegation_id in _NO_EVIDENCE_WARNED else logger.warning)(
            "Terminal delegation %s lacks execution evidence; retaining mirror", delegation_id)
        _NO_EVIDENCE_WARNED.add(delegation_id)
    return completions, undeliverable, frozenset(settled)


def _sync_canonical_terminals(invalid_ids: Optional[set[str]]) -> frozenset:
    """Bring the mirror up to the registry's terminal evidence; returns the settled ids (``_canonical_evidence``).

    Failed reads remain retryable. The registry lock covers only taking a snapshot: the store pass waits on
    other writers and held the registry lock across that wait, 6-8 s every few sweeps, long enough to time out a
    dispatch-path writer (t_ad0710c9). Every mirror write is guarded by its row, so a snapshot a few ms old is safe."""
    try:
        with _store.locked_registry(write=False, shared=True, snapshot=True) as snapshot:
            pass  # read below, never changed
        if not snapshot["records"]:
            return frozenset()
        with _ledger_reader() as reader:
            mirrored = reader.delegation_mirror.list_delegation_ids()
        completions, undeliverable, settled = _canonical_evidence(snapshot, mirrored, invalid_ids)
        if completions or undeliverable:
            with _DB_LOCK, _ledger() as store:
                store.delegation_mirror.sync_terminals(completions=completions, undeliverable=undeliverable)
        return settled
    except Exception:
        logger.warning("Could not recover delegation terminal mirrors", exc_info=True)
        raise


def recover_abandoned_delegations(*, invalid_ids: Optional[set[str]] = None) -> int:
    """Classify records whose owning process disappeared as outcome unknown; children a multi-child unit had already
    recorded (``record_unit_child``) are replayed with their real results. The fork registry's terminal evidence is
    synchronized into the mirror first, and a unit it still owns is never classified here."""
    require_ledger_owner()
    alive = _owner_liveness()
    if alive is None:
        return 0
    if not _ledger_exists():
        return 0  # nothing to recover; a recovery must not create the ledger
    settled = _sync_canonical_terminals(invalid_ids)
    from agent.subagents.resumable import _limits, recovered_records, recovery_plan, subagent_recoveries
    # Everything is read and built before the one recovery write (the plan's git probes first, holding no lock); a
    # ledger with nothing abandoned is never opened for writing. The write lands each record and row only while it
    # is still the one read here.
    with _ledger_reader() as reader:
        recovered = recovered_records(recovery_plan(reader.coordination.list_inflight_subagents(), alive))
        recoveries, promised = _recoveries(reader.coordination, alive, recovered, settled,
                                           receipt_of=reader.delegation_mirror.get_delegation_receipt)
    if not (recoveries or recovered):
        return 0
    with _DB_LOCK, _ledger() as store:
        return store.coordination.recover_abandoned_delegations(
            recoveries=recoveries, subagent_recoveries=subagent_recoveries(recovered, promised), limits=_limits())


def _recoveries(ledger, alive: Callable[[Any, Any], bool], recovered: dict[str, Any],
                settled: frozenset = frozenset(), *, receipt_of: Callable[..., Any]) -> tuple[list[Any], set[str]]:
    """``(recoveries, promised ids)``: the ``unknown`` outcome of every ``running`` unit whose owner
    is gone, and the subagents among *recovered* the scheduler will report on (``boot_notice``). *settled*: units
    whose outcome the fork registry owns. A row *receipt_of* shows as already accepted (or parked) is never reopened."""
    from persistence import DelegationId
    from persistence.authority.coordination import DelegationRecovery
    from agent.subagents.resumable import continuable_of
    now = time.time()
    recoveries, promised_ids = [], set()
    # Expiry ends manual continuation, not the scheduler's obligation to report once.
    owed: dict[str, dict[str, Any]] = {}
    for child in ledger.list_auto_resume_candidates(owed_only=True):
        unit = child.document.get("unit_id")
        if isinstance(unit, str):
            owed.setdefault(unit, {})[child.subagent_id] = child.document
    for row in ledger.list_inflight_delegations():
        if row.delegation_id in settled or alive(row.owner_pid, row.owner_started_at):
            continue
        delegation_id, last_state = row.delegation_id, row.state
        receipt = receipt_of(delegation_id=delegation_id)
        if receipt is not None and receipt.delivery_state in ("delivered", DELIVERY_PARKED):
            continue
        task = row.task if isinstance(row.task, dict) else {}
        error = "Delegation owner exited before recording a terminal result; outcome unknown."
        recovered_results = _recovered_results(task, row.result, error)
        if recovered_results:
            done = sum(1 for r in recovered_results if r.get("status") != "unknown")
            error = (f"Delegation owner exited before the unit finished; {done}/{len(recovered_results)} child "
                     "results were recorded and are included below, the rest are unknown.")
        cancelled_error = error + " Parent session stopped."
        diagnostics = {"last_known_status": last_state, "task_transcripts": task.get("task_transcripts") or {}}
        if task.get("hide_transcript_paths"):
            diagnostics["hide_transcript_paths"] = True
        # Verbatim transcript tails + a git snapshot of the owner's cwd, so the parent can
        # continue or re-dispatch from the event alone instead of opening files (#116000).
        from agent.subagents.recovery_hints import git_state_hint, transcript_tails
        if tails := transcript_tails(diagnostics["task_transcripts"]):
            diagnostics["transcript_tails"] = tails
        if hint := git_state_hint(task.get("owner_cwd")):
            diagnostics["git_state_hint"] = hint
        silent = False
        promised = {}
        if records := continuable_of(ledger, delegation_id, recovered):
            continuable = list(records)
            diagnostics["resumable_subagent_ids"] = continuable
            from agent.subagents.auto_resume import boot_notice
            notice, promised = boot_notice(records, recovered)
            promised_ids.update(promised)
            error += notice or (
                " Its subagents can be continued on their own conversation and worktree: "
                "delegate_task(action='continue', subagent_id=..., message=...); check git state and the "
                "last tool before re-running side effects.")
        reports = {**owed.get(delegation_id, {}), **{sid: records[sid] for sid in promised}}
        if reports:
            # A child still running at owner exit has no partial to identify its slot.
            slots = {r["task_index"]: r for r in recovered_results or () if r.get("status") == "unknown"}
            for sid, record in reports.items():
                if entry := slots.get(record.get("task_index")):
                    entry.update(subagent_id=sid, waiting_to_resume=True)
                    if auto := promised.get(sid):
                        entry["auto_resume"] = auto
            n_tasks = len(task.get("task_indexes") or task.get("goals") or [0])
            finished = any(r.get("status") != "unknown" and not waiting_on_resume(r) for r in recovered_results or ())
            silent = len(reports) >= n_tasks and not finished  # the scheduler reports each child: no wake
            diagnostics.update({"waiting_to_resume": list(reports)} if silent else {})
        event = {
            "type": "async_delegation", "delegation_id": delegation_id, "session_key": row.origin_session,
            "origin_ui_session_id": row.origin_ui_session_id, "origin_session_id": row.origin_session_id or "",
            "parent_session_id": row.parent_session_id, "goal": task.get("goal", ""), "goals": task.get("goals"),
            "context": task.get("context"), "toolsets": task.get("toolsets"), "role": task.get("role"),
            "model": task.get("model"), "is_batch": bool(task.get("is_batch")),
            "status": "unknown", "summary": None, "error": error, **diagnostics,
            **({"results": recovered_results} if recovered_results else {}),
            "dispatched_at": row.dispatched_at, "completed_at": now,
            **{k: task[k] for k in _ROUTING_KEYS if task.get(k)}}
        result = {"status": "unknown", "summary": None, "error": event["error"], **diagnostics,
                  **({"results": recovered_results} if recovered_results else {})}
        # A concurrent session stop needs the original outcomes, not the notice's waiting labels.
        if recovered_results:
            visible = [r for r in recovered_results
                       if not waiting_on_resume(r) or not r.get("subagent_id") or r["subagent_id"] in promised]
            # Removing a dismissed or already reported child must not wake the parent just to announce waits.
            silent = silent or all(waiting_on_resume(r) for r in visible)
            event["results"] = [{**r, "status": "waiting_to_resume"} if waiting_on_resume(r) else r for r in visible]
        event, result = redact_completion_event(event), redact_child_result(result)
        recoveries.append(DelegationRecovery(
            delegation_id=DelegationId(delegation_id), expected_state=last_state, expected_updated_at=row.updated_at,
            completed_at=now, event=event, result=result, delivery="delivered" if silent else "pending",
            cancelled_error=cancelled_error))
    return recoveries, promised_ids


def restore_undelivered_completions(target_queue) -> int:
    """Enqueue durable pending completions as fresh turns after process start.

    Past the replay window, leave a live claim to its consumer and drop other pending events.

    Every restored event is stamped ``restored=True`` (in-memory only — the stamp is added after the durable
    payload is deserialized and is never persisted). Restored events originate from a *previous* process, so
    no consumer in THIS process implicitly owns them: drain paths that run without an ownership filter (the
    legacy single-session behavior) must leave them queued for a consumer that can positively prove
    ownership, otherwise a brand-new session adopts a dead session's delegation results seconds after boot
    (#64484).
    """
    from agent.runtime_session_store import is_worker_process
    if is_worker_process():
        # The ordinary owner restores delivery-only results; a compute import
        # must neither reap that owner's ledger nor steal its delivery queue.
        return 0
    if not _ledger_exists():
        return 0  # nothing to replay; a replay must not create (or migrate) the ledger (#123265)
    invalid_ids: set[str] = set()
    recover_abandoned_delegations(invalid_ids=invalid_ids)
    with _ledger_reader() as reader:
        if not reader.coordination.has_replayable_completions():
            return 0
    with _DB_LOCK, _ledger() as store:
        # A completion whose origin session is permanently gone fails the ownership gate every boot, is dropped
        # un-acked and cycles forever. Once its delivery budget is spent, park it instead of offering it again.
        store.delegation_mirror.park_exhausted_completions(exclude_ids=invalid_ids)
        replayable = [item for item in store.coordination.take_replayable_completions()
                      if item.delegation_id not in invalid_ids]
        return _offer_pending(replayable, target_queue, startup=True)


def _offer_pending(completions, target_queue, *, startup: bool = False) -> int:
    """Put each pending completion's event on ``target_queue`` stamped ``restored``.

    Records the offer so the orphan sweep skips the row until the copy is handed back (``return_completion_offer``).
    """
    home, restored = hermes_home_key(get_hermes_home()), 0
    producer_home = str(_registry_path().parent.parent)
    for completion in completions:
        delegation_id = completion.delegation_id
        with _orphan_lock:
            if (home, delegation_id) in _offered or import_pending(producer_home, completion.event):
                # Offered by the other replay (startup, first consume), or its unit's store is not imported yet.
                continue
        evt = completion.event
        if isinstance(evt, dict):
            evt = redact_completion_event(evt)
        with _orphan_lock:
            if startup:
                _startup_replayed.add(delegation_id)
            if isinstance(evt, dict):
                evt["restored"] = True
                # Shared-queue consumers re-enter the producer's profile (``_producer_scoped``).
                evt["_registry_profile_home"] = producer_home
                if delegation_id in _startup_replayed:
                    evt["startup_replay"] = True
        target_queue.put(evt)
        with _orphan_lock:
            _offered.add((home, delegation_id))
        restored += 1
    return restored


def completion_copy_id(evt: Any) -> str:
    """The delegation id ``evt`` is the final-result copy of, or "" (other events, interim notices)."""
    if not isinstance(evt, dict) or evt.get("type") != "async_delegation" or is_interim_delegation_event(evt):
        return ""
    return str(evt.get("delegation_id") or "")


def mark_copy_held(delegation_id: str) -> None:
    """Record that a consumer holds a copy of ``delegation_id`` off every queue (a poller between dequeue and
    requeue, a parked copy). The orphan sweep treats a held copy like a queued one. A holder that moves a copy
    onto a queue marks before it dequeues, or under the queue's mutex, and unmarks only after any requeue, so
    the sweep never sees the copy as neither queued nor held. Pair every call with ``unmark_copy_held``."""
    if delegation_id:
        with _held_lock:
            _held_copies[delegation_id] += 1


def unmark_copy_held(delegation_id: str) -> None:
    """End one ``mark_copy_held`` hold on ``delegation_id``."""
    if delegation_id:
        with _held_lock:
            _held_copies[delegation_id] -= 1
            if _held_copies[delegation_id] <= 0:
                del _held_copies[delegation_id]


def _queued_completion_ids(*queues) -> Optional[set]:
    """Delegation ids with a final-result copy sitting in any of ``queues`` or held off-queue by a consumer
    (``mark_copy_held``), or None when a queue cannot be inspected. Each queue is read under its own mutex
    (the lock ``put``/``get`` and ``take_ready`` take) with the held ids read inside it, so a copy moving
    between a queue and a hold is always seen in one of them. Interim per-task notices share their batch's
    id but are not the result, so they never count as its copy."""
    ids: set = set()
    for q in {id(q): q for q in queues if q is not None}.values():
        mutex, items = getattr(q, "mutex", None), getattr(q, "queue", None)
        if mutex is None or items is None:
            return None
        with mutex:
            snapshot = list(items)
            with _held_lock:
                ids.update(_held_copies)
        ids.update(completion_copy_id(evt) for evt in snapshot)
    ids.discard("")
    return ids


def _copy_may_be_live(delegation_id: str, pid, updated_at: float, live_ids: set, home: str,
                      offered: set, now: float) -> bool:
    """For a row whose copy this process made (it owns the row or offered it): whether that copy may still be
    delivered, so the sweep must not add another. Live = queued or held (``live_ids``), or the row or this
    process's last re-offer was touched within a claim lease, the span after which a silent claim counts as
    abandoned. A row owned by ANOTHER live process is left to it: its queue is out of sight."""
    if not (delegation_id in offered or int(pid) == os.getpid()):
        return True
    if delegation_id in live_ids or updated_at >= now - _CLAIM_LEASE_S:
        return True
    with _orphan_lock:
        return _reoffered_at.get((home, delegation_id), float("-inf")) >= now - _CLAIM_LEASE_S


def _note_reoffers(home: str, lost: list, now: float) -> None:
    """Start each lost copy's re-offer lease and log it: WARNING the first time a row is re-offered, DEBUG
    after that (a consumer that keeps handing the copy back would otherwise warn once per lease)."""
    with _orphan_lock:
        first = [d for d in lost if (home, d) not in _reoffered_at]
        for key in [k for k, at in _reoffered_at.items() if now - at > _MAX_COMPLETION_REPLAY_AGE_S]:
            del _reoffered_at[key]  # its row is past the replay cap, so it was dropped
        _reoffered_at.update({(home, d): now for d in lost})
        _offered.difference_update({(home, d) for d in lost})
    log = logger.warning if first else logger.debug
    log("Re-offering %d pending async completion(s) whose in-memory copy was lost while this process ran: %s",
        len(lost), ", ".join(lost))


def sweep_orphaned_completions(target_queue, *, now: Optional[float] = None) -> int:
    """Re-offer this home's pending completions that no live in-memory copy will deliver (#97202, #140718).

    Startup replay (``restore_undelivered_completions``) covers owners that died before the process
    started; this covers the rest while it runs. Abandoned in-flight rows are first classified by
    ``recover_abandoned_delegations``. A terminal row qualifies when it is pending with an event, idle
    past ``_ORPHAN_STALE_S`` and not under a live delivery claim, and then:

    - its owner is dead and this process has not offered it yet; or
    - its owner is THIS process, or this process already offered it, the row has been idle for a whole
      ``_CLAIM_LEASE_S`` and no copy of it sits in ``target_queue`` or the producers'
      ``completion_queue``: the one in-memory copy was lost (a consumer discarded it, or it went onto
      a queue no delivery loop drains), and without this the row would stay pending with zero
      attempts until a restart (#144563).

    The sweep never adds a copy beside a live one: queued, held off-queue by a consumer
    (``mark_copy_held``), under a claim lease (filtered above), or touched within a lease (a claim, defer
    or release refreshes ``updated_at``). Each re-offer starts its own lease, so a consumer that keeps
    handing the copy back sees it at most once per lease, and only the first re-offer warns. A row owned
    by ANOTHER live process is left to that process, whose queue this one cannot see. The consumer's
    ``claim_completion_delivery`` stays the atomic cross-process gate, so a duplicate copy can never
    deliver twice. Rows past the delivery budget or the replay age converge to ``dropped``. Reads the
    current profile's ledger: callers bind the owning profile first."""
    alive = _owner_liveness()
    if alive is None or not _ledger_exists():
        return 0  # never create a ledger just to sweep it
    recover_abandoned_delegations()
    now = time.time() if now is None else now
    home = hermes_home_key(get_hermes_home())
    from terminal_backends.process_registry import process_registry
    live = _queued_completion_ids(target_queue, process_registry.completion_queue)
    with _orphan_lock:
        offered = frozenset(delegation_id for key, delegation_id in _offered if key == home)
    with _DB_LOCK, _ledger() as store:
        # Owners are probed and lost copies judged between the candidate read and the sweep's write; the store
        # drops rows past the delivery budget or the replay age. The offers go out before that write commits,
        # so a crash between them leaves every candidate pending.
        candidates = store.coordination.list_orphan_completions(now=now)
        dead = frozenset(item.owner for item in candidates if not alive(item.owner.pid, item.owner.started_at))
        lost = frozenset(item.delegation_id for item in candidates
                         if (item.owner not in dead or item.delegation_id in offered) and live is not None
                         and not _copy_may_be_live(item.delegation_id, item.owner.pid, item.updated_at, live, home,
                                                   offered, now))
        sweep = dict(now=now, exclude_ids=offered, dead_owners=dead, lost_ids=lost)
        orphans = store.coordination.list_orphan_completion_offers(**sweep)
        reoffered = [item.delegation_id for item in orphans if item.delegation_id in lost]
        if reoffered:
            _note_reoffers(home, reoffered, now)
        restored = _offer_pending(orphans, target_queue)
        store.coordination.sweep_orphaned_completions(**sweep)
        return restored


def maybe_sweep_orphaned_completions(target_queue, *, now: Optional[float] = None) -> int:
    """``sweep_orphaned_completions`` at most once per ``ORPHAN_SWEEP_INTERVAL_S`` per home (``now`` is
    monotonic), for delivery loops that tick far more often. Never raises into the loop."""
    home = hermes_home_key(get_hermes_home())
    now = time.monotonic() if now is None else now
    with _orphan_lock:
        last = _last_orphan_sweep.get(home)
        if last is not None and now - last < ORPHAN_SWEEP_INTERVAL_S:
            return 0
        _last_orphan_sweep[home] = now
    try:
        return sweep_orphaned_completions(target_queue)
    except Exception:
        logger.debug("Orphaned async delegation sweep failed", exc_info=True)
        return 0


def claim_completion_delivery(
    delegation_id: str, claim_id: str, *, event: Optional[dict[str, Any]] = None,
) -> bool:
    """Claim one pending completion across competing consumers/processes. With ``event``, the claim is
    refused unless the event is the canonical (JSON registry) terminal of this delegation in THIS profile."""
    if remote := worker_ledger():  # before the registry file: a worker never opens the owner's stores
        return remote.claim(delegation_id, claim_id)
    try:
        profile_home = (event or {}).get("_registry_profile_home")
        if profile_home and Path(profile_home).resolve() != _registry_path().parent.parent.resolve():
            return False
        with _store.locked_registry(write=False) as registry:
            terminal = _canonical_terminal(registry, delegation_id)
            if terminal is not None and event is not None:
                if (not _same_completion_event(terminal["payload"], event)
                        or any(event.get(key) != terminal["payload"].get(key)
                               for key in ("profile", "attempt_id"))):
                    return False
            return _claim_completion_delivery(delegation_id, claim_id, event=event, terminal=terminal)
    except Exception:
        logger.warning("Could not claim canonical completion %s", delegation_id, exc_info=True)
        raise


def _claim_completion_delivery(delegation_id, claim_id, *, event=None, terminal=None):
    """The store half of a claim; ``terminal`` is the registry evidence read under its lock."""
    canonical = None if terminal is None else _canonical_completion(
        terminal["payload"], terminal["execution_result"], terminal["state"])
    with _DB_LOCK, _ledger() as store:
        return store.delegation_mirror.claim_completion(
            delegation_id=delegation_id, claim_id=claim_id, event=event, canonical=canonical)


def is_interim_delegation_event(evt: dict[str, Any]) -> bool:
    """An early per-task notice for a batch that is still running. It shares the batch's
    ``delegation_id`` but is NOT the durable completion: it must never claim, acknowledge or
    dedup against the final result's row (independent review reproduced exactly that loss)."""
    return evt.get("type") == "async_delegation" and bool(evt.get("task_failure_notice"))


def _producer_scoped(operation):
    """Shared queue consumers run outside the producer's profile context."""
    @wraps(operation)
    def scoped(evt, *args, **kwargs):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        home = evt.get("_registry_profile_home")
        token = set_hermes_home_override(Path(home)) if home else None
        try:
            return operation(evt, *args, **kwargs)
        finally:
            if token is not None:
                reset_hermes_home_override(token)
    return scoped


@_producer_scoped
def note_event_delivery_attempt(evt: dict[str, Any]) -> None:
    """Count a pre-claim refusal in the producer ledger, not the consumer's: once per process. The
    delivery budget bounds re-drops across boots; the orphan sweep re-offers a refused row every claim
    lease, and counting those too would drop a result for good while its owner is only away an hour."""
    delegation_id = str(evt.get("delegation_id") or "")
    if evt.get("type") == "async_delegation" and delegation_id:
        key = (hermes_home_key(get_hermes_home()), delegation_id)
        with _orphan_lock:
            if key in _drop_counted:
                return
            _drop_counted.add(key)
        _note_delivery_attempt(delegation_id)


@_producer_scoped
def claim_event_delivery(evt: dict[str, Any], consumer: str) -> Optional[str]:
    """Claim a durable delegation event; non-durable events (and interim notices) need no token."""
    if is_interim_delegation_event(evt):
        return ""
    delegation_id = str(evt.get("delegation_id") or "") if evt.get("type") == "async_delegation" else ""
    if not delegation_id:
        return ""
    claim_id = f"{consumer}:{os.getpid()}:{uuid.uuid4().hex}"
    if claim_completion_delivery(delegation_id, claim_id, event=evt):
        return claim_id
    _reconcile_terminal_event_receipt(evt)
    return None


@_producer_scoped
def _reconcile_terminal_event_receipt(evt: dict[str, Any]) -> None:
    """Repair JSON only from an unambiguous same-event terminal receipt of the ledger.

    A live claim, parked row or legacy payload without generation evidence is
    not proof of acceptance. Leave the outbox pending in all ambiguous cases.
    """
    event_id = evt.get("event_id")
    generation = evt.get("attempt_generation")
    if not event_id or type(generation) is not int or generation < 0:
        return
    try:
        with _DB_LOCK, _ledger() as store:
            receipt = store.delegation_mirror.get_delegation_receipt(delegation_id=str(evt.get("delegation_id") or ""))
        if receipt is None or receipt.delivery_state not in {"delivered", "dropped"}:
            return
        persisted = receipt.event
        if not isinstance(persisted, dict):
            return
        if any(persisted.get(key) != evt.get(key) for key in (
            "event_id", "attempt_generation", "delegation_id", "type",
        )) or type(persisted.get("attempt_generation")) is not int:
            return
        acknowledge_event_outbox(
            evt, outcome=receipt.delivery_state,
            reason="matching_sqlite_terminal_receipt" if receipt.delivery_state == "dropped" else None,
        )
    except Exception:
        logger.warning("Could not reconcile completion receipt for %s", event_id, exc_info=True)


def release_completion_delivery(delegation_id: str, claim_id: str) -> bool:
    """Release a failed delivery claim so another consumer may retry. Attempts are
    counted at claim time; once the budget is exhausted the row converges to
    terminal ``dropped`` (only pending rows replay on restart)."""
    if remote := worker_ledger():
        return remote.release(delegation_id, claim_id)
    with _DB_LOCK, _ledger() as store:
        return store.coordination.release_delivery(delegation_id=delegation_id, claim_id=claim_id)


def defer_completion_delivery(delegation_id: str, claim_id: str) -> bool:
    """Return an unadmitted completion to pending without spending a delivery attempt."""
    if remote := worker_ledger():
        return remote.defer(delegation_id, claim_id)
    with _DB_LOCK, _ledger() as store:
        return store.coordination.defer_delivery(delegation_id=delegation_id, claim_id=claim_id)


def drop_completion_delivery(delegation_id: str, claim_id: str) -> bool:
    """Terminally drop a claimed completion whose target is permanently gone (the
    spawning session ended at an explicit user boundary such as /new or reset).
    ``dropped`` — not ``delivered`` — keeps the ack honest; not ``pending`` keeps
    restart recovery from replaying it into a fail-closed drop forever."""
    if remote := worker_ledger():
        return remote.drop(delegation_id, claim_id)
    with _DB_LOCK, _ledger() as store:
        return store.coordination.drop_delivery(delegation_id=delegation_id, claim_id=claim_id)


def complete_completion_delivery(delegation_id: str, claim_id: str) -> bool:
    """Acknowledge acceptance for the consumer holding this claim."""
    if remote := worker_ledger():
        return remote.ack(delegation_id, claim_id)
    with _DB_LOCK, _ledger() as store:
        return store.coordination.complete_delivery(delegation_id=delegation_id, claim_id=claim_id)


@_producer_scoped
def acknowledge_event_outbox(
    evt: dict[str, Any], *, outcome: str, reason: Optional[str] = None,
) -> None:
    """Acknowledge the restart outbox, using the producer's profile and event ID.

    The legacy SQLite delivery row may not exist for JSON-backed dispatches.
    A successful update there is therefore not a substitute for this receipt.
    Restart notices have no SQLite claim but still own a durable outbox event.
    """
    if evt.get("type") not in {"async_delegation", "async_delegation_restarted"}:
        return
    event_id = str(evt.get("event_id") or "")
    if not event_id:
        return  # Legacy events have only their SQLite delivery ledger.
    profile_home = evt.get("_registry_profile_home")
    acknowledged = acknowledge_outbox_event(
        event_id, outcome=outcome, reason=reason,
        profile_home=Path(profile_home) if profile_home else None,
    )
    if not acknowledged:
        logger.warning("Async delegation outbox receipt not found: %s", event_id)


def requeue_admitted_completion(delegation_id: str, target_queue) -> bool:
    """Offer an acknowledged completion again when its receiving turn could not confirm the owner.

    The row returns to pending and its event goes back on ``target_queue``, so the next delivery
    re-runs the pre-flight. A row past the delivery budget converges to ``dropped`` instead, which
    bounds the loop; a row without a stored event is left as it is.

    Fork: the JSON outbox went ``admitted`` with that turn. It is reopened after the mirror (mirror first, as
    in ``reopen_admitted_event``) and outside ``_DB_LOCK`` (claims take registry lock then DB lock), and the copy is
    offered last, or its claim would re-sync the mirror to the old receipt and be refused. A crash in between leaves
    the JSON event ``admitted``, which the consumption sweep retries."""
    home = _registry_path().parent.parent
    with _DB_LOCK, _ledger() as store:
        receipt = store.delegation_mirror.get_delegation_receipt(delegation_id=delegation_id)
        event = receipt.event if receipt is not None and isinstance(receipt.event, dict) else {}
        event_id = str(event.get("event_id") or "")
        if not event_id:
            # The copy is offered before the reopen commits, so a crash between them leaves the row delivered; a
            # consumer's claim waits on ``_DB_LOCK`` until the row is pending.
            admitted = store.coordination.get_admitted_completion(delegation_id=delegation_id)
            offered = _offer_again(admitted, target_queue)
            reopened = store.coordination.reopen_admitted_completion(delegation_id=delegation_id)
            return reopened is not None and offered
        reopened = store.coordination.reopen_admitted_completion(delegation_id=delegation_id)
        after = store.delegation_mirror.get_delegation_receipt(delegation_id=delegation_id)
    if reopened is None:
        if receipt.delivery_state == "delivered" and after is not None and after.delivery_state == "dropped":
            drop_admitted_event(event_id, "delivery_attempts_exhausted", home)
        return False
    _store.reopen_admitted(event_id, reason="receiving_turn_unconfirmed_owner", profile_home=home)
    return _offer_again(reopened, target_queue)


def _offer_again(completion, target_queue) -> bool:
    if completion is None:
        return False
    with _orphan_lock:  # an admitted copy already had its consumer: requeue keeps live routing
        _startup_replayed.discard(completion.delegation_id)
    return _offer_pending((completion,), target_queue) == 1


@_producer_scoped
def admit_event_outbox(evt: dict[str, Any], *, session_key: str, session_id: str = "",
                       admitted_at: Optional[float] = None) -> bool:
    """Gateway wake admitted (queued/steered), not yet consumed: the JSON outbox goes ``admitted``
    so the consumption sweeper can confirm or re-inject it (t_97a879af). False = no JSON receipt."""
    if evt.get("type") not in {"async_delegation", "async_delegation_restarted"} or is_interim_delegation_event(evt):
        return False
    event_id = str(evt.get("event_id") or "")
    if not event_id:
        return False
    profile_home = evt.get("_registry_profile_home")
    return acknowledge_outbox_event(
        event_id, outcome="admitted", profile_home=Path(profile_home) if profile_home else None,
        admission={"boot_id": current_boot_id(), "session_key": session_key, "session_id": session_id,
                   "admitted_at": admitted_at})


def admitted_outbox_events(profile_home: Path) -> list[dict[str, Any]]:
    return _store.admitted_events(profile_home)


def confirm_admitted_event(event_id: str, profile_home: Path) -> bool:
    """The parent transcript carries the wake: ``admitted`` -> ``delivered``."""
    return _store.acknowledge(event_id, outcome="delivered", profile_home=profile_home)


def drop_admitted_event(event_id: str, reason: str, profile_home: Path) -> bool:
    return _store.acknowledge(event_id, outcome="dropped", reason=reason, profile_home=profile_home)


def reopen_admitted_event(event_id: str, profile_home: Path, *, reason: str) -> Optional[dict[str, Any]]:
    """Re-open a lost admitted wake for ONE re-injection: the ledger row back to claimable, THEN
    JSON back to ``pending``, both under the canonical registry lock, so the normal delivery path claims
    and admits it again. Mirror first: a crash between the writes leaves JSON ``admitted`` (the sweep
    retries) beside a claimable mirror, never JSON ``pending`` beside a ``delivered`` mirror, which the
    replay's failed claim would reconcile back to ``delivered`` and lose for good (Prism 9057f657dd27).
    Returns the payload stamped with its producer home, or None when it settled meanwhile."""

    def _reset_mirror(payload: dict[str, Any]) -> None:
        delegation_id = str(payload.get("delegation_id") or "")
        if delegation_id and payload.get("type") == "async_delegation":
            _reset_event_mirror(delegation_id, event_id, profile_home)

    payload = _store.reopen_admitted(event_id, reason=reason, profile_home=profile_home,
                                     before_publish=_reset_mirror)
    if payload is None:
        return None
    payload["_registry_profile_home"] = str(profile_home)
    return payload


def _reset_event_mirror(delegation_id: str, event_id: str, profile_home: Path) -> None:
    """Only this attempt's ledger row: a newer generation's receipt must not be reopened. A row still ``pending``
    under the admitting consumer's claim (crash between the JSON admission and the ledger receipt) loses that claim
    too, or the re-injected wake fails its own claim inside the lease and is discarded as owned elsewhere."""
    with _DB_LOCK, _ledger(profile_home) as store:
        store.delegation_mirror.reset_event_delivery(delegation_id=delegation_id, event_id=event_id)


def admission_receipt_needle(evt: dict[str, Any]) -> str:
    """The text a consuming turn's persisted user row must contain: the rendered ``Event: <event_id>``
    line, which names the attempt generation (``<deleg>:terminal:g<N>``)."""
    event_id = str(evt.get("event_id") or "")
    return f"Event: {event_id}" if event_id else ""


@_producer_scoped
def complete_event_delivery(evt: dict[str, Any], claim_id: Optional[str]) -> None:
    """Record consumer acceptance, not completion of the resulting model turn. A gateway push wake
    (``_gateway_admission``, set at adapter admission) is only queued: its JSON outbox goes
    ``admitted`` until the consumption sweep confirms the transcript (t_97a879af)."""
    try:
        admission = evt.get("_gateway_admission")
        if not (isinstance(admission, dict) and admit_event_outbox(
                evt, session_key=str(admission.get("session_key") or ""),
                session_id=str(admission.get("session_id") or ""),
                admitted_at=admission.get("admitted_at"))):
            acknowledge_event_outbox(evt, outcome="delivered")
    finally:
        # A JSON storage failure must not skip the independent legacy receipt.
        if claim_id and evt.get("type") == "async_delegation":
            complete_completion_delivery(str(evt.get("delegation_id") or ""), claim_id)


def complete_event_delivery_with_retry(evt: dict[str, Any], claim_id: Optional[str]) -> bool:
    """Retry only receipts, never an already accepted submission.

    Persistent storage failure retains the at-least-once crash limitation.
    """
    for attempt in range(3):
        try:
            complete_event_delivery(evt, claim_id)
            return True
        except Exception:
            logger.warning(
                "Completion receipt failed (attempt %d/3, event=%s)",
                attempt + 1, evt.get("event_id") or evt.get("delegation_id"),
                exc_info=True,
            )
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
    return False


@_producer_scoped
def release_event_delivery(evt: dict[str, Any], claim_id: str) -> None:
    """Release a failed claim for a consumer that discards its copy (the TUI poller): the row is pending
    again, so it must stay eligible for the orphan sweep."""
    _event_delivery(release_completion_delivery, evt, claim_id)
    return_completion_offer(evt)


def return_completion_offer(evt: dict[str, Any]) -> None:
    """Hand an offered completion back to the orphan sweep after its in-memory copy was discarded while
    the durable row stays pending, e.g. a TUI session that cannot prove it owns the event drops it (every
    session poller drains one process-wide queue). The next sweep may offer the row again. Delegation ids
    are unique across profiles, so this clears the offer in every home."""
    delegation_id = str(evt.get("delegation_id") or "") if evt.get("type") == "async_delegation" else ""
    if not delegation_id or is_interim_delegation_event(evt):
        return
    with _orphan_lock:
        _offered.difference_update({key for key in _offered if key[1] == delegation_id})


def _event_delivery(fn, evt: dict[str, Any], claim_id: str) -> None:
    if claim_id and evt.get("type") == "async_delegation":
        fn(str(evt.get("delegation_id") or ""), claim_id)


def get_durable_delegation(delegation_id: str, *, home: Optional[Path] = None) -> Optional[dict[str, Any]]:
    if remote := worker_ledger():
        saved = remote.read(delegation_id)
        if saved is not None and saved.get("result") is not None:
            return {**saved, "result": redact_child_result(saved["result"])}
        return saved
    with _DB_LOCK, (_ledger() if home is None else _ledger(home)) as store:
        record = store.coordination.get_delegation(delegation_id=delegation_id)
    return None if record is None else {
        "delegation_id": delegation_id, "origin_session": record.origin_session, "state": record.state,
        "dispatched_at": record.dispatched_at, "completed_at": record.completed_at,
        "result": redact_child_result(record.result) if record.result is not None else None,
        "delivery_state": record.delivery_state.value, "delivery_attempts": record.delivery_attempts,
        "origin_session_id": record.origin_session_id}


_FAILED_TASK_STATES = SUBAGENT_FAILURE_STATUSES | {"stalled", "unknown", "interrupted"}


def failed_delegations_for_session(
    origin_ui_session_id: str = "", parent_session_id: str = "", *, limit: int = 20, now: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Recently failed async delegation tasks owned by a session, newest first.

    The live roster forgets a child once it ends and does not survive a renderer reload, so a failed
    delegation had nowhere to show (#97202). This reads the durable row instead: one entry per failed
    task (a batch unit that "completed" can still carry failed tasks) with ``delegation_id``,
    ``task_index``, ``goal``, ``status``, ``error``, ``dispatched_at`` and ``completed_at``. Either selector claims a row:
    the UI session id at dispatch, or the spawner's durable session id (survives a reload re-mint)."""
    if not (origin_ui_session_id or parent_session_id):
        return []
    with _DB_LOCK, _ledger() as store:
        rows = store.coordination.list_finished_delegations(
            origin_ui_session_id=origin_ui_session_id, parent_session_id=parent_session_id, limit=limit, now=now)
    failed: list[dict[str, Any]] = []
    for row in rows:
        delegation_id, state, dispatched_at, completed_at = row.delegation_id, row.state, row.dispatched_at, row.completed_at
        task, result = row.task, redact_child_result(row.result)
        goals = task.get("goals") if isinstance(task.get("goals"), list) and task["goals"] else [task.get("goal") or ""]
        tasks = result["results"] if isinstance(result.get("results"), list) else [] if task.get("is_batch") else [result]
        if waiting_on_resume(result):  # every child waits on its automatic resume (or its one give-up failure)
            continue
        if not tasks and str(state).lower() in _FAILED_TASK_STATES:  # crash, stall or owner exit: no per-task rows
            tasks = [{"task_index": i, "error": result.get("error")} for i in task.get("task_indexes") or [0]]
        for entry in tasks:
            status = str(entry.get("status") or state or "").lower()
            if status not in _FAILED_TASK_STATES or waiting_on_resume(entry):
                continue
            raw_index = entry.get("task_index")
            index = raw_index if isinstance(raw_index, int) and not isinstance(raw_index, bool) else 0
            error = entry.get("error") or result.get("error")
            failed.append({
                "delegation_id": delegation_id, "task_index": index, "status": status,
                # ``goals`` is the whole call's list (split units store it too); task_index indexes it.
                "goal": str((goals[index] if 0 <= index < len(goals) else goals[0]) or ""),
                "error": str(error) if error else None,
                "dispatched_at": dispatched_at, "completed_at": completed_at})
    return failed[:limit]


# ── In-memory registry queries ──────────────────────────────────────────────
def _get_executor(max_workers: int) -> ThreadPoolExecutor:
    """Lazily create (or grow in place, never shrink) the shared daemon executor. Raising
    ``_max_workers`` is enough: the next ``submit`` spawns threads up to the new cap."""
    global _executor, _executor_max_workers
    with _executor_lock:
        if _executor is None:
            _executor = _DaemonThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="async-delegate")
            _executor_max_workers = max_workers
        elif max_workers > _executor_max_workers:
            _executor._max_workers = max_workers
            _executor_max_workers = max_workers
        return _executor


def active_count(*, home: Optional[Path] = None) -> int:
    """Number of live async delegation UNITS (one per completion message: a task group or an ungrouped task);
    *home*: only the ones that profile dispatched."""
    key = hermes_home_key(home) if home is not None else None
    with _records_lock:
        return sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES
                   and (key is None or r.get("_home") == key))


def kanban_active_count() -> int:
    """The live units of ``active_count`` that run on the kanban runtime (their own processes)."""
    with _records_lock:
        return sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES and r.get("kanban_unit"))


def cross_process_active_count() -> int:
    """Live units running (or about to run) outside this gateway PID, across all profiles."""
    with _records_lock:
        return sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES
                   and (r.get("execution_pid", os.getpid()) != os.getpid()
                        or r.get("kanban_unit") or r.get("detached_unit")))


def in_process_active_count() -> int:
    """The live units of ``active_count`` this process runs, from ONE snapshot: the difference of
    two separately locked counts can hide one when a kanban unit lands between them."""
    with _records_lock:
        return sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES and not r.get("kanban_unit"))


def active_task_count() -> int:
    """Number of running child subagents (a batch of N contributes N; a batch with
    no goal list counts 1) — the truthful observability figure, unlike slots."""
    with _records_lock:
        return sum(
            len(r.get("task_indexes") or r["goals"])
            if r.get("is_batch") and isinstance(r.get("goals"), (list, tuple)) and r["goals"] else 1
            for r in _records.values() if r.get("status") in {"running", "finalizing"})


def _session_records(statuses, session_key: str, origin_ui_session_id: str, parent_session_id: str) -> list:
    """Records in ``statuses`` owned by a session: any non-empty selector claims the
    record — ``origin_ui_session_id`` (TUI tab), ``session_key`` (routing key at
    dispatch), or ``parent_session_id`` (spawner's durable id — the right one for
    gateway chats, whose session_key survives ``/new`` while the session id rotates)."""
    selectors = [(field, wanted) for field, wanted in (
        ("origin_ui_session_id", origin_ui_session_id), ("session_key", session_key),
        ("parent_session_id", parent_session_id)) if wanted]
    if not selectors:
        return []
    with _records_lock:
        return [r for r in _records.values() if r.get("status") in statuses
                and any(str(r.get(field) or "") == wanted for field, wanted in selectors)]


def owed_result_count(session_key: str = "", origin_ui_session_id: str = "", parent_session_id: str = "") -> int:
    """Live units of a session whose completion has NOT yet been handed to the delivery queue. A
    ``finalizing`` record stays live until its status flips, which lands just AFTER the publish; a
    parent turn that consumed that result must not count it (it would wait for a wake already spent)."""
    return sum(1 for r in _session_records(_LIVE_STATES, session_key, origin_ui_session_id, parent_session_id)
               if not r.get("_result_published"))


def has_live_for_session(session_key: str = "", origin_ui_session_id: str = "", parent_session_id: str = "") -> bool:
    """Whether a session still owns any live (running/stalling/finalizing) delegation."""
    return bool(_session_records(_LIVE_STATES, session_key, origin_ui_session_id, parent_session_id))


def _new_delegation_id() -> str:
    return f"deleg_{uuid.uuid4().hex[:8]}"


def _prune_completed_locked() -> None:
    """Drop the oldest completed records beyond the cap. Caller holds ``_records_lock``.
    ``stalling``/``finalizing`` are still live: evicting one makes the late runner return hit
    ``_finalize``'s missing-record path and silently drop a real result."""
    # Live states are always literal ``str``; a terminal status is runner data (fork guard: an unhashable
    # or hostile ``__hash__`` status must not abort the prune — set membership would hash it).
    completed = [(rid, r) for rid, r in _records.items()
                 if not (type(r.get("status")) is str and r.get("status") in _LIVE_STATES)]
    completed.sort(key=lambda kv: kv[1].get("completed_at") or kv[1].get("dispatched_at") or 0)
    for rid, _ in completed[: max(0, len(completed) - _MAX_RETAINED_COMPLETED)]:
        _records.pop(rid, None)


def _current_origin_session_id() -> str:
    """Raw session id of the ORIGINATING api_server request, or ``""``. ``HERMES_SESSION_ID``
    is unsafe here: building the child agent calls ``set_current_session_id(child.session_id)``
    just before dispatch, so the wake would self-post into the subagent's own session. The
    request-scoped ``HERMES_SESSION_CHAT_ID`` (raw X-Hermes-Session-Id on api_server) survives
    child construction; on push platforms chat_id is a chat, not a session => ``""``."""
    try:
        from gateway.session_context import get_session_env
        is_api = get_session_env("HERMES_SESSION_PLATFORM", "") == "api_server"
        return (get_session_env("HERMES_SESSION_CHAT_ID", "") or "") if is_api else ""
    except Exception:
        return ""


# ── Dispatch ────────────────────────────────────────────────────────────────
def _single_crash(error: str, duration: float) -> dict[str, Any]:
    return {"status": "error", "summary": None, "error": error, "api_calls": 0, "duration_seconds": duration}


def _batch_crash(error: str, duration: float) -> dict[str, Any]:
    return {"results": [], "error": error, "total_duration_seconds": duration}


def _child_status(child: Any) -> str | None:
    """Read a batch child's status without trusting the child.

    Two ways an untrusted child breaks classification, both of which discard
    EVERY child in the handler and destroy healthy siblings' real answers:

    1. ``isinstance`` accepts a dict SUBCLASS whose ``get`` raises.
    2. Even a plain dict can hold a status object whose ``__eq__`` raises, so
       the membership COMPARISON blows up after a successful lookup.

    Return an exact ``str`` or ``None`` so the caller only ever compares
    trusted values. A child must never break the batch.
    """
    if not _output.isinstance_safe(child, dict):
        return None
    status = _output._safe_get(child, "status")
    # Return an EXACT str or None -- never anything the caller must trust.
    #
    # Only ``type(x) is str`` is safe here. Every softer test has already been
    # escaped by a hostile child in review:
    #   * ``isinstance`` invokes a ``__class__`` property,
    #   * ``==`` invokes ``__eq__``,
    #   * ``str()`` invokes ``__str__``, which may return self.
    # ``type()`` reads the real type slot and cannot be overridden, so anything
    # that is not exactly a str is simply refused rather than inspected.
    return status if type(status) is str else None


def _batch_status(combined: dict[str, Any]) -> str:
    """Batch status: completed unless every child errored/was interrupted.

    Children are runner-controlled: a non-list ``results``, or an entry that is not a dict, must
    NOT crash this classification (it would discard the real children and report a completed batch
    as an error). Only children whose status we can actually READ get a vote; ``timed_out_running``
    means still working, never a failure."""
    child_results = _output._safe_sequence(_output._safe_get(combined, "results"))
    try:
        votes = [s for s in (_child_status(child) for child in child_results) if s is not None]
        # delegate_task's batch runner joins every timed_out_running child (join_late) before
        # returning, so a unit must never reach here with one still live. If one does, name it:
        # its result lands only in the durable late-result record.
        if "timed_out_running" in votes:
            logger.warning(
                "async_delegation_batch_open_children delegation_id=%s live=%d (late results: delegate_task action='list')",
                _output._safe_get(combined, "delegation_id"), votes.count("timed_out_running"))
        all_failed = bool(votes) and all(s not in ("completed", "success", "timed_out_running") for s in votes)
    except Exception:
        logger.warning("async_delegation_child_classification_failed", exc_info=True)
        all_failed = False
    return "error" if all_failed else "completed"


def _coerce_runner_result(raw: Any, label: str) -> dict[str, Any]:
    """No truth test on a runner-controlled object (``__bool__`` can raise), and a non-mapping
    return is NOT a success: reporting it completed would deliver a fabricated green."""
    if raw is None:
        return {}
    if _output.isinstance_safe(raw, dict):
        return raw
    raise TypeError(f"{label}runner returned {type(raw).__name__}, expected a mapping")


def _single_status(result: dict[str, Any]) -> str:
    # No == on runner data (__eq__ is user-defined); the store guards hostile values. Default only when absent.
    status = _output._safe_get(result, "status")
    if status is None or (type(status) is str and not status):
        error = _output._safe_get(result, "error")  # a refused build answers an error and no status (t_e3b71296)
        return "error" if type(error) is str and error else "completed"
    return status


def _envelope_status(result: dict[str, Any]) -> str:
    # Field presence through the store's safe reader: ``in`` runs a runner-controlled ``__contains__``.
    has_results = _output._safe_get(result, "results", _output._MISSING) is not _output._MISSING
    return _batch_status(result) if has_results else _single_status(result)


def preflight_admission(*, max_async_children: int, durable: bool) -> Optional[dict[str, Any]]:
    """Would a background unit be admitted right now? None, or a ``rejected`` dispatch result.

    delegate_task calls this BEFORE it builds any child: a refusal costs zero child sessions. It does
    not reserve anything; the dispatch re-checks both under its own lock."""
    with _records_lock:
        active_slots = {r.get("slot_key") or r["delegation_id"] for r in _records.values()
                        if r.get("status") in _ACTIVE_STATES}
    if len(active_slots) >= max_async_children:
        return {"status": "rejected", "reason": "pool_capacity",
                "error": f"Async delegation capacity reached ({max_async_children} running)."}
    if durable:
        rejection = _store.admission_refusal(profile_home=_registry_path().parent.parent,
                                             max_records=_MAX_REGISTRY_RECORDS)
        if rejection is not None:
            return registry_refusal(rejection, _registry_path())
    return None


def _drop_unsubmitted(record: dict[str, Any], *, confirmed: bool) -> bool:
    """Undo a record inserted BEFORE its worker was submitted: release its capacity slot, then retract only
    this registration's durable row. A failed persist (a full disk) may leave no row to retract, so a
    retraction failure is not an error — the leaked slot it would otherwise pin is. False when a retraction
    it attempted failed: the row may remain and still holds the ID."""
    delegation_id = record["delegation_id"]
    with _records_lock:
        if _records.get(delegation_id) is not record:
            return True
        del _records[delegation_id]
    retracted = _retract_durable_intent(record)
    try:
        if registration_id := record.get("_registration_id"):
            with _DB_LOCK, _ledger() as store:
                store.coordination.delete_unscheduled_delegation(
                    delegation_id=delegation_id, registration_id=registration_id)
        elif confirmed and (remote := worker_ledger()):
            remote.unscheduled(delegation_id)
    except Exception:  # health: allow BLE001 -- best-effort retraction; the slot is already free
        logger.debug("Async delegation %s: could not retract its unsubmitted ledger row", delegation_id, exc_info=True)
        return False
    return retracted


def _retract_durable_intent(record: dict[str, Any]) -> bool:
    """End the fork registry's attempt of a unit that never started, so no later boot re-runs or announces it: the
    dispatching call answers the refusal itself."""
    attempt_id = record.get("attempt_id")
    if not attempt_id:
        return True
    profile_home = _record_profile_home(record)
    try:
        payload = _store.fail_attempt(record["delegation_id"], attempt_id, "dispatch withdrawn before it started",
                                      profile_home=profile_home)
        if payload is not None:
            _store.acknowledge(payload["event_id"], outcome="dropped", reason="dispatch_withdrawn",
                               profile_home=profile_home)
    except Exception:  # health: allow BLE001 -- best-effort retraction, reported to the caller
        logger.warning("Async delegation %s: could not retract its durable intent", record["delegation_id"], exc_info=True)
        return False
    return True


def _persist_durable_intents(records: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Register every unit that carries a ``durable_spec`` in the restart-durable registry; caller holds
    ``_records_lock``. A refusal retracts the units already registered and answers the call: nothing started."""
    global _sync_fallback_registry_cap
    profile_home = _registry_path().parent.parent
    for i, record in enumerate(records):
        spec = record.get("_durable_spec")
        if spec is None:
            continue
        durable, rejection = _store.persist_dispatch(
            delegation_id=record["delegation_id"], durable_spec=spec, boot_id=record["owner_boot_id"],
            dispatched_at=record["dispatched_at"], profile_home=profile_home, max_records=_MAX_REGISTRY_RECORDS)
        if durable is None:
            if rejection == "registry_cap":
                _sync_fallback_registry_cap += 1
            for earlier in records[:i]:
                _retract_durable_intent(earlier)
                earlier.pop("attempt_id", None)  # a retry of a busy registry registers it afresh
            return registry_refusal(rejection, _registry_path())
        record["attempt_id"] = durable["attempt"]["attempt_id"]
        record["registry_profile_home"] = str(profile_home)
    for record in records:
        record.pop("_durable_spec", None)
    return None


@contextmanager
def registered_dispatches(units, *, max_async_children, capacity_error, unwithdrawn=None):
    """Register every unit passed in, in ONE durable write before any of them starts, then yield
    ``submit(delegation_id, runner)``. A refused registration yields a ``submit`` that answers that refusal;
    on exit every registered unit that was not submitted is withdrawn, and the ID of each withdrawal that
    failed is appended to ``unwithdrawn``: its row may remain, so registering it again would be refused."""
    with backend_retirement.retirement.work() as admitted:
        if not admitted:
            retiring = {"status": "rejected", "reason": RETIRING, "error": "backend is retiring; reconnect to continue"}
            yield lambda _delegation_id, _runner: retiring
            return
        now = time.time()
        records = [_dispatch_record(dispatched_at=now, **fields) for fields in units]
        live_units, refusal = spill.retry_busy_registry(
            lambda: _register_dispatch(records, max_async_children, capacity_error), lambda outcome: outcome[1])
        if refusal is not None:
            yield lambda _delegation_id, _runner: refusal
            return
        pending = {record["delegation_id"]: record for record in records}

        def submit(delegation_id, runner):
            record = pending.pop(delegation_id)
            with _records_lock:
                if _records.get(delegation_id) is not record:
                    return {"status": "rejected", "reason": ADMISSION_FAILED, "error": ADMISSION_ERROR}
            # Units of one call share a slot, so units can exceed slots: size the pool by units or a
            # unit queues behind a full pool and the stale monitor kills it before its child ever starts.
            handle = _submit_dispatch(record, runner, max(max_async_children, live_units))
            if handle["status"] == "dispatched":
                _log_dispatched(record)
            return handle

        try:
            yield submit
        finally:
            for record in pending.values():
                if not _drop_unsubmitted(record, confirmed=True) and unwithdrawn is not None:
                    unwithdrawn.append(record["delegation_id"])


def _log_dispatched(record: dict[str, Any]) -> None:
    delegation_id, session_key = record["delegation_id"], record["session_key"] or "<cli>"
    if record.get("is_batch"):
        tasks = record.get("task_indexes") or record["goals"]
        logger.info("Dispatched async delegation batch %s (%d task(s), session_key=%s)",
                    delegation_id, len(tasks), session_key)
    else:
        logger.info("Dispatched async delegation %s (session_key=%s): %s",
                    delegation_id, session_key, (record["goal"] or "")[:80])


def _dispatch(*, runner, max_async_children, capacity_error, **kwargs) -> dict[str, Any]:
    with registered_dispatches([kwargs], max_async_children=max_async_children, capacity_error=capacity_error) as submit:
        return submit(kwargs["delegation_id"], runner)


def _register_dispatch(
    records: list[dict[str, Any]], max_async_children: int, capacity_error: str,
) -> tuple[int, Optional[dict[str, str]]]:
    """Capacity check + insert of every record happen under ONE lock hold so concurrent dispatches can't both
    pass the check and exceed the cap. At capacity the call is REJECTED (never queued) so a runaway model can't
    pile up unbounded background work. The first record's ``slot_key`` names the pool slot the call occupies;
    the units of one delegate_task call share it, so splitting a call takes no extra slot while that slot is
    held. A later registration round of the call (after an inline fallback) needs a slot of its own once the
    slot's first unit finished. One durable write then records them all.

    A unit with a ``durable_spec`` (fork) is first registered in the restart-durable JSON registry; a registry refusal
    rejects the call with its ``reason``."""
    record = records[0]
    additions = {r["delegation_id"]: r for r in records}
    delegation_id = record["delegation_id"]
    failed = {"status": "rejected", "reason": ADMISSION_FAILED, "error": ADMISSION_ERROR}
    try:
        worker_ledger()  # refuse unbound workers before publishing a live record
        with _records_lock:
            if any((field, record[field]) in _refused_by for field in _FENCED_FIELDS):
                return 0, SESSION_CLOSED
            if len(additions) != len(records) or any(did in _records for did in additions):
                logger.warning("Async delegation %s refused: an ID of the call is repeated or already in use in this process", delegation_id)
                return 0, {**failed, "error": ADMISSION_CONFLICT_ERROR}
            active_slots = {r.get("slot_key") or r["delegation_id"] for r in _records.values()
                            if r.get("status") in _ACTIVE_STATES}
            if record["slot_key"] not in active_slots and len(active_slots) >= max_async_children:
                return 0, {"status": "rejected", "reason": "pool_capacity", "error": capacity_error}
            if (rejection := _persist_durable_intents(records)) is not None:
                return 0, rejection
            _records.update(additions)
            live_units = sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES)
        _persist_dispatch(*records)
    except BaseException as exc:
        # A full disk (or any storage failure) after the capacity insert must release the slot:
        # a leaked slot permanently narrows the pool for every later delegation. A worker RPC can fail
        # after commit, so an unconfirmed worker row is never withdrawn.
        for item in records:
            _drop_unsubmitted(item, confirmed=False)
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, AuthorityRefusal) and exc.reason == "admission_conflict":
            logger.warning("Async delegation %s refused: an ID of the call is already recorded", delegation_id)
            return 0, {**failed, "error": ADMISSION_CONFLICT_ERROR}
        if isinstance(exc, AuthorityRefusal) and exc.reason == "delegation_capacity":
            # ``reason``: no pool setting frees a report slot, so the caller says so.
            logger.warning("Async delegation %s refused: too many child reports are still owed", delegation_id)
            return 0, {"status": "rejected", "reason": REPORTS_FULL, "error": _REPORTS_FULL_ERROR}
        logger.exception("Could not register background delegation %s", delegation_id)
        return 0, failed
    return live_units, None


def _dispatch_record(
    *, delegation_id: str, goal: str, goals: Optional[list[str]], context: Optional[str],
    toolsets: Optional[list[str]], role: str, model: Optional[str], session_key: str,
    parent_session_id: Optional[str], dispatched_at: float, origin_ui_session_id: str,
    origin_session_id: str, interrupt_fn: Optional[Callable[[], None]],
    progress_fn: Optional[Callable[[], tuple]], slot_key: Optional[str] = None,
    task_indexes: Optional[list[int]] = None,
    task_transcripts: Optional[dict[str, str]] = None,
    durable_spec: Optional[dict[str, Any]] = None, current_boot_id: Optional[str] = None,
    detached: Optional[dict[str, Any]] = None, kanban: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    is_batch = goals is not None
    return {
        "delegation_id": delegation_id, "goal": goal, **({"goals": list(goals)} if is_batch else {}),
        "context": context, "toolsets": list(toolsets) if toolsets else None, "role": role, "model": model,
        "session_key": session_key, "origin_ui_session_id": origin_ui_session_id,
        "origin_session_id": origin_session_id, "parent_session_id": parent_session_id,
        **_capture_routing_origin(),
        "status": "running", "dispatched_at": dispatched_at, "completed_at": None,
        "interrupt_fn": interrupt_fn, **({"is_batch": True} if is_batch else {}), "progress_fn": progress_fn,
        "slot_key": slot_key or delegation_id,
        **({"_durable_spec": durable_spec, "owner_boot_id": current_boot_id or ""} if durable_spec is not None else {}),
        # A kanban unit is one from dispatch on: a shutdown racing its spawn must leave it running (I9).
        **({"kanban_unit": True} if kanban is not None and durable_spec is not None else {}),
        # The event is set once the unit's launch settles where it runs (``kanban_runtime``); delegate_task reports it.
        **({"_kanban": kanban, "_kanban_launched": threading.Event()} if kanban is not None else {}),
        **({"_detached": detached} if detached is not None else {}),
        # Recovery may run under a different terminal policy from dispatch.
        **({"task_transcripts": dict(task_transcripts), "hide_transcript_paths": not show_transcript_paths()}
           if task_transcripts else {}),
        # Which of the call's ``goals`` this unit runs (None = all of them).
        **({"task_indexes": list(task_indexes)} if task_indexes is not None else {}),
        # The one stale-monitor thread serves every profile and starts with an empty Context;
        # a forced finalization runs under the dispatcher's so it settles the same state.db.
        "_context": contextvars.copy_context(),
        # Stale-monitor bookkeeping (see _stale_monitor_loop).
        "_progress_token": None, "_progress_ts": dispatched_at, "_interrupted_at": None,
        "_home": hermes_home_key(get_hermes_home())}  # the profile that dispatched it (``active_count(home=...)``)


def _refused_submission(record: dict[str, Any], exc: BaseException, label: str) -> dict[str, Any]:
    """The rejection of a unit whose worker could not be scheduled. A registered attempt keeps its failure event for
    the caller to settle (``fallback_event_id``) once it knows what became of the work."""
    refusal: dict[str, Any] = {"status": "rejected", "reason": "submission_failed",
                               "delegation_id": record["delegation_id"],
                               "error": f"Failed to schedule async delegation{label}: {exc}"}
    if attempt_id := record.pop("attempt_id", None):
        profile_home = _record_profile_home(record)
        payload = _store.fail_attempt(record["delegation_id"], attempt_id,
                                      f"submission failed: {type(exc).__name__}: {exc}", profile_home=profile_home)
        refusal.update(fallback_event_id=(payload or {}).get("event_id"), _registry_profile_home=str(profile_home or ""))
    _drop_unsubmitted(record, confirmed=True)
    return refusal


def _submit_dispatch(record: dict[str, Any], runner: Callable[[], dict[str, Any]], pool_size: int) -> dict[str, Any]:
    """Schedule one registered unit. ``kanban`` (docs/dev/delegate-background-on-kanban-runtime.md §5.2): the unit runs
    as a card on the ``delegations`` board; its runner owns the terminal write and the card-end watcher settles this
    live record. ``detached``: it runs in a child process that outlives this one. Both need a registered attempt."""
    delegation_id, dispatched_at = record["delegation_id"], record["dispatched_at"]
    kanban, detached = record.pop("_kanban", None), record.pop("_detached", None)
    is_batch = record.get("is_batch")
    label = " batch" if is_batch else ""
    # A batch result without ``results`` is an envelope (a detached child's infrastructure error):
    # its own top-level status decides, exactly as adoption classifies it (_adopt_detached).
    classify = _envelope_status if is_batch else _single_status
    crash_result = _batch_crash if is_batch else _single_crash
    try:
        executor = _get_executor(pool_size)
        lease = notify_lease.acquire(record["session_key"])
    except Exception as exc:  # health: allow BLE001 -- the slot is released; the caller gets the rejection
        # An executor or lease failure must release the slot too.
        logger.warning("Async delegation%s %s could not be admitted: %s", label, delegation_id, exc)
        return _refused_submission(record, exc, label)
    with _records_lock:
        record["_approval_lease"] = lease

    def _run_here() -> Any:
        return notify_lease.run(lease, runner)

    def _worker() -> None:
        from tools.delegate_detached import HandedOff

        result: dict[str, Any] = {}
        status = "error"
        with _records_lock:
            rec = _records.get(delegation_id)
            if rec is not None:
                # The stall clock starts when the runner starts; a unit queued behind a full pool is not stalled.
                rec.update(_started=True, _progress_ts=time.time())
        if record.get("attempt_id"):
            try:
                submitted = _store.mark_submitted(
                    delegation_id, record["attempt_id"], profile_home=_record_profile_home(record))
            except Exception as exc:
                _note_kanban_launch(delegation_id, "none (unit did not start)")
                _finalize(delegation_id, crash_result(
                    f"submission telemetry failed: {type(exc).__name__}: {exc}",
                    round(time.time() - dispatched_at, 2)), status)
                return
            if not submitted:
                _note_kanban_launch(delegation_id, "none (unit did not start)")
                logger.info("async_delegation_start_skipped delegation_id=%s attempt_id=%s "
                            "reason=cancelled_or_superseded", delegation_id, record["attempt_id"])
                return

        job_dir = None
        handed_off = False
        kanban_spawned = False
        try:
            launch = None
            if kanban is not None and record.get("attempt_id"):
                launch = _launch_kanban_unit(delegation_id, record, kanban)
                kanban_spawned = launch == LAUNCH_KANBAN
            if kanban_spawned:
                raw = None  # the runner owns the terminal write; the card-end watcher settles this record
            elif launch == LAUNCH_DETACHED:
                # The card could not spawn: a detached child, never a gateway thread (t_49e02567).
                raw, job_dir = _run_detached_unit(
                    delegation_id, record["attempt_id"], _record_profile_home(record), continuation=None,
                    live_delegation_id=delegation_id, fallback_runner=_refuse_in_process,
                    on_spawned=kanban.get("on_spawned"))
            elif detached is not None and record.get("attempt_id"):
                raw, job_dir = _run_detached_unit(
                    delegation_id, record["attempt_id"], _record_profile_home(record), continuation=None,
                    live_delegation_id=detached.get("live_delegation_id"), fallback_runner=_run_here,
                    on_spawned=detached.get("on_spawned"))
            else:
                raw = _run_here()
            result = _coerce_runner_result(raw, label.strip() + " " if label else "")
            status = classify(result)
        except HandedOff:
            # Shutdown handed the unit to the next boot; it adopts and finalizes. ``finally`` still runs:
            # an adopter may already own the live record, so this supervisor must not touch it.
            handed_off = True
        except Exception as exc:
            logger.exception(f"Async delegation{label} %s crashed", delegation_id)
            result = crash_result(f"{error_type_name(exc)}: {exc}", round(time.time() - dispatched_at, 2))
            status = "error"
        finally:
            if not handed_off and not kanban_spawned:
                _finalize(delegation_id, result, status)
                if job_dir is not None:
                    _cleanup_detached_job(delegation_id, job_dir, _record_profile_home(record))

    retirement = backend_retirement.retirement

    # The outer dispatch reservation prevents a freeze during this handoff. Retain a worker
    # reservation too: the stall monitor may finalize its registry record before it really exits.
    def worker_done(completed):
        try:
            lease.release()
            if completed.cancelled():
                _finalize(delegation_id, crash_result("Worker cancelled before start", 0), "interrupted")
        finally:
            retirement.release()

    retirement.acquire()
    try:
        future = executor.submit(propagate_context_to_thread(_worker))
    except Exception as exc:
        logger.exception("Executor refused delegation %s", delegation_id)
        retirement.release()
        lease.release()
        return _refused_submission(record, exc, label)
    if future is not None:
        future.add_done_callback(worker_done)
    else:
        # Fork test doubles hand back no future (they run the worker themselves later); nothing to track, so
        # drop the worker reservation here instead of leaking it. The worker still releases the lease.
        retirement.release()
    if record["progress_fn"] is not None:
        _ensure_stale_monitor()
    return {"status": "dispatched", "delegation_id": delegation_id}


def dispatch_async_delegation(
    *, goal: str, context: Optional[str], toolsets: Optional[list[str]], role: str, model: Optional[str],
    session_key: str, parent_session_id: Optional[str] = None, runner: Callable[[], dict[str, Any]],
    origin_ui_session_id: str = "", origin_session_id: str = "", interrupt_fn: Optional[Callable[[], None]] = None,
    max_async_children: Optional[int] = None, progress_fn: Optional[Callable[[], tuple]] = None,
    durable_spec: Optional[dict[str, Any]] = None, current_boot_id: Optional[str] = None,
) -> dict[str, Any]:
    """Spawn ``runner`` on the daemon executor and return a handle immediately.
    ``session_key``/``parent_session_id`` are captured on the parent thread (the worker carries
    no contextvars) and route the completion back to the spawning session.
    ``progress_fn() -> (token, in_tool)`` enables stale monitoring; omitted = unmonitored.
    ``durable_spec``/``current_boot_id`` register a restart-durable attempt (see ``_register_dispatch``).
    Returns ``{"status": "dispatched", "delegation_id"}`` or ``{"status": "rejected", "error"}``.
    A rejection with ``reason="admission_failed"`` must not be retried inline."""
    max_async_children = _max_async(max_async_children)
    return _dispatch(
        delegation_id=_new_delegation_id(), goal=goal, goals=None, context=context,
        toolsets=toolsets, role=role, model=model, session_key=session_key,
        parent_session_id=parent_session_id, runner=runner,
        origin_ui_session_id=origin_ui_session_id, origin_session_id=origin_session_id,
        interrupt_fn=interrupt_fn, max_async_children=max_async_children, progress_fn=progress_fn,
        durable_spec=durable_spec, current_boot_id=current_boot_id,
        capacity_error=(
            f"Async delegation capacity reached ({max_async_children} running). Wait for one to finish "
            "(its result will re-enter the chat), or run this task synchronously (background=false). "
            "Raise delegation.max_concurrent_children in config.yaml to allow more concurrent background subagents."))


def _batch_goal(goals, task_indexes):
    selected = [goals[i] for i in task_indexes] if task_indexes is not None else goals
    return selected[0] if len(selected) == 1 else f"{len(selected)} parallel subagents: " + "; ".join(g[:40] for g in selected)


def registered_batch(units, *, goals, context, role, max_async_children, toolsets=None, slot_key=None,
                     unwithdrawn=None, **routing):
    """``registered_dispatches`` for the units of one delegate_task call. A unit dict may carry its own
    ``durable_spec``, ``detached`` and ``kanban`` launch options; ``routing`` may carry ``current_boot_id``."""
    slot_key = slot_key or units[0]["delegation_id"]
    fields = [dict(**unit, goal=_batch_goal(goals, unit["task_indexes"]), goals=goals, context=context,
                   role=role, toolsets=toolsets, slot_key=slot_key, **routing) for unit in units]
    return registered_dispatches(
        fields, max_async_children=max_async_children, unwithdrawn=unwithdrawn,
        capacity_error=(
            f"Async delegation capacity reached ({max_async_children} running). Wait for one to finish "
            "(its result will re-enter the chat), or raise delegation.max_concurrent_children in "
            "config.yaml to allow more concurrent background units."))


def dispatch_async_delegation_batch(
    *, goals: list[str], context: Optional[str], toolsets: Optional[list[str]], role: str, model: Optional[str],
    session_key: str, parent_session_id: Optional[str] = None, runner: Callable[[], dict[str, Any]],
    origin_ui_session_id: str = "", origin_session_id: str = "", interrupt_fn: Optional[Callable[[], None]] = None,
    max_async_children: Optional[int] = None, delegation_id: Optional[str] = None,
    progress_fn: Optional[Callable[[], tuple]] = None, slot_key: Optional[str] = None,
    task_indexes: Optional[list[int]] = None,
    task_transcripts: Optional[dict[str, str]] = None, registration: Optional[Callable] = None,
    durable_spec: Optional[dict[str, Any]] = None, current_boot_id: Optional[str] = None,
    detached: Optional[dict[str, Any]] = None, kanban: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Dispatch a fan-out unit (a whole batch, or one ``group`` of a delegate_task call) as ONE
    background unit: ``runner`` runs its tasks and returns the combined ``{"results": [...],
    "total_duration_seconds": N}`` dict. The unit occupies ONE async slot — or joins the slot named
    by ``slot_key`` (in-unit parallelism is bounded separately) — and produces a SINGLE completion
    event carrying per-task ``results``. ``registration`` is the per-unit hand-off seam: the ``submit`` of an
    open ``registered_batch`` that already recorded this unit. With it only ``delegation_id`` and ``runner`` are
    used and every other argument is ignored; without it the unit registers on its own."""
    delegation_id = delegation_id or _new_delegation_id()
    if registration is not None:
        return registration(delegation_id, runner)
    unit = dict(delegation_id=delegation_id, model=model, interrupt_fn=interrupt_fn, progress_fn=progress_fn,
                task_indexes=task_indexes, task_transcripts=task_transcripts,
                durable_spec=durable_spec, detached=detached, kanban=kanban)
    max_async_children = _max_async(max_async_children)
    with registered_batch(
        [unit], goals=goals, context=context, toolsets=toolsets, role=role, session_key=session_key,
        parent_session_id=parent_session_id, origin_ui_session_id=origin_ui_session_id, origin_session_id=origin_session_id,
        max_async_children=max_async_children, slot_key=slot_key, current_boot_id=current_boot_id,
    ) as submit:
        return submit(delegation_id, runner)


# ── Detached units (docs/dev/delegate-detached-background.md) ───────────────
#: Backoff between kanban launch attempts that failed on a transient error (registry/board lock
#: contention): the unit's card is retried before it leaves the kanban runtime (t_49e02567).
_KANBAN_LAUNCH_RETRY_DELAYS = (1.0, 3.0)
_TRANSIENT_LAUNCH_ERRORS = ("TimeoutError", "OperationalError")

#: ``_launch_kanban_unit`` outcomes: the card runs the unit / a detached child must / a gateway thread does.
LAUNCH_KANBAN, LAUNCH_DETACHED, LAUNCH_IN_PROCESS = "kanban", "detached", "in_process"


def _launch_kanban_unit(delegation_id: str, record: dict[str, Any], kanban: dict[str, Any]) -> str:
    """§5.2 steps 2-5, on the dispatch worker after ``mark_submitted``. ``LAUNCH_KANBAN``: the unit's
    card runs it (this live record becomes a ``kanban_unit`` the card-end watcher settles). Otherwise the
    attempt is superseded onto ``record["attempt_id"]`` and the unit runs as a detached child
    (``LAUNCH_DETACHED``, default) or, under the ``background_kanban_fallback: in_process`` kill switch, in
    this process (``LAUNCH_IN_PROCESS``). Raises when nothing may run (the attempt is no longer current,
    the card is unfenced, or the host cannot detach a child and the kill switch is off)."""
    from tools import async_delegation_kanban as _akb

    from hermes_constants import profile_name_for_home

    profile_home = _record_profile_home(record) or _registry_path().parent.parent
    # The home that owns the unit names the profile its worker runs as. The record's own ``profile`` is the
    # chat's delivery stamp, empty (stored "default") on a gateway launched as a named profile (t_57f23232).
    owner_profile = profile_name_for_home(profile_home)
    old_attempt = str(record["attempt_id"])
    for delay in (*_KANBAN_LAUNCH_RETRY_DELAYS, None):
        launched = _akb.launch_unit(
            delegation_id=delegation_id, attempt_id=old_attempt, profile_home=Path(profile_home),
            profile=owner_profile, goal=str(record.get("goal") or ""),
            cwd=str(kanban.get("cwd") or ""), session_id=kanban.get("session_id"),
            spawn_fn=kanban.get("spawn_fn"), slot_key=record.get("slot_key"),
            flagship_reason=kanban.get("flagship_reason"))
        transient = str(launched.get("error") or "").split(":", 1)[0] in _TRANSIENT_LAUNCH_ERRORS
        # Retry only a launch that failed before creating a card. An archived card names the still-current
        # attempt: released from its fence it would be drained as a dead runner and fail the attempt (Prism
        # 9fd4d9c1e37e / 9e36f53682e3). Once a card exists the fallback supersedes the attempt under the fence.
        if launched.get("ok") or launched.get("task_id") or not transient or delay is None:
            break
        logger.info("async_delegation_kanban_spawn_retry delegation_id=%s error=%s delay=%.1fs",
                    delegation_id, launched.get("error"), delay)
        time.sleep(delay)
    if launched.get("ok"):
        with _records_lock:
            rec = _records.get(delegation_id)
            if rec is not None:
                rec.update(interrupt_fn=_akb.cancel_fn(delegation_id, Path(profile_home)),
                           progress_fn=None, kanban_unit=True, kanban_task_id=launched.get("task_id"))
        # A stop accepted while the card was being spawned signalled the old in-process callback: the
        # runner past its record read would never see it. Re-read the durable record now that the
        # card's cancel is installed, and archive the card if it was cancelled meanwhile.
        if _akb.cancelled_during_launch(delegation_id, old_attempt, Path(profile_home)):
            _akb.cancel_unit(delegation_id, Path(profile_home))
        on_spawned = kanban.get("on_spawned")
        if on_spawned is not None:
            try:
                on_spawned()
            except Exception:
                logger.debug("kanban on_spawned hook failed", exc_info=True)
        logger.info("async_delegation_kanban_spawned delegation_id=%s task_id=%s pid=%s",
                    delegation_id, launched.get("task_id"), launched.get("pid"))
        _note_kanban_launch(delegation_id, KANBAN_SPAWNED_RUNTIME)
        return LAUNCH_KANBAN
    logger.warning("async_delegation_kanban_spawn_failed delegation_id=%s attempt_id=%s error=%s",
                   delegation_id, old_attempt, launched.get("error"))
    # One rule at one point: a launch refused OR failed while this host is held never falls back (in-process or
    # detached would run it on the held host). A pause refusal names its hold; any other failure (a tick-lock
    # timeout raises before spawn_now's pause fence, Prism c-fe2befb7c5f6b742) re-checks it. No hold: today's path.
    # The Studio agent pause is the exception: it began after this unit was found eligible, and the unit is safe in
    # this process, where each child waits for a pool host.
    from hermes_cli import studio_agent_pause as _sap

    held = launched.get("paused") or _local_hold_reason()
    agent_pause = _sap.is_wait(held)
    if held and not agent_pause:
        task_id = launched.get("task_id")
        try:
            # The card must end in a state the dispatcher honours, never only in this process's memory: the
            # in-memory fence never stopped dispatch (Prism c-0f03927fd807dfe8).
            parked = _park_held_card(task_id, held) if task_id else ""
        finally:
            _akb.release_launch_fence(task_id)    # every path: the card-end watcher drains the card normally
        failed = "" if launched.get("paused") else f" (launch failed: {launched.get('error')})"
        _note_kanban_launch(delegation_id, "none (kanban pause hold; not run)")
        raise RuntimeError(f"background unit not started: {held}{failed}{parked}; no in-process "
                           "fallback while the host is held")
    error_class = str(launched.get("error") or "").split(":", 1)[0] or "unknown"
    from agent.subagents.config import _get_kanban_launch_fallback

    mode = (LAUNCH_IN_PROCESS if agent_pause or _get_kanban_launch_fallback() == "in_process"
            else LAUNCH_DETACHED)
    try:
        if mode == LAUNCH_DETACHED:
            from tools import delegate_detached as dd

            if dd.spawn_mode() == "degraded":
                raise RuntimeError(f"background unit not started: kanban spawn failed ({error_class}) and this "
                                   "host cannot run a detached child; no in-process fallback "
                                   "(delegation.background_kanban_fallback: in_process restores it)")
        _fall_back_in_process(delegation_id, record, launched, old_attempt, profile_home,
                              detached=mode == LAUNCH_DETACHED)
    except Exception:
        _note_kanban_launch(delegation_id, f"none (kanban spawn failed: {error_class}; not run)")
        raise
    finally:
        _akb.release_launch_fence(launched.get("task_id"))
    _note_kanban_launch(delegation_id, f"{mode} (kanban spawn failed: {error_class})")
    _note_kanban_fallback_receipt(delegation_id, mode, error_class, record)
    return mode


def _note_kanban_fallback_receipt(delegation_id: str, mode: str, reason: str, record: dict) -> None:
    """Best-effort fleet #logs receipt via the existing sandbox-aware notify boundary."""
    logger.warning("async_delegation_runtime_fallback delegation_id=%s runtime=%s reason=%s",
                   delegation_id, mode, reason)
    try:
        from gateway.kanban_watchers import _alert_notify_script, _needs_input_channels, _notify_send

        script = _alert_notify_script()
        if script is not None:
            _notify_send(script, f"delegate_task {delegation_id}: kanban ineligible ({reason}); "
                         f"runtime={mode}", ["--target", _needs_input_channels()[1]],
                         profile=str(record.get("profile") or "default"))
    except Exception:
        logger.warning("async_delegation_fallback_receipt_failed delegation_id=%s", delegation_id,
                       exc_info=True)


def _refuse_in_process() -> dict[str, Any]:
    """Fallback runner of a unit that left the kanban runtime for a detached child: when the child cannot
    spawn either, the unit errors instead of running inside the gateway (t_49e02567)."""
    raise RuntimeError("background unit not started: kanban spawn and detached spawn both failed; no "
                       "in-process fallback (delegation.background_kanban_fallback: in_process restores it)")


#: Archive attempts on a held launch's card once it is parked, the pause between them, and how long the park waits for
#: the board's dispatch lock (spawn_now's own wait).
_HELD_ARCHIVE_TRIES = 3
_HELD_ARCHIVE_RETRY_SECONDS = 0.5
_HELD_PARK_LOCK_WAIT_SECONDS = 30.0
#: Passes over a card the park re-reads after a state change it made (a stopped runner) or lost (a claim).
_HELD_PARK_PASSES = 3


def _local_hold_reason() -> Optional[str]:
    """The live FWA hold closing this host to new kanban work, else ``None`` (also under the kill switch). An
    unreadable hold is no hold, as before this check existed: the kill-switch path stays today's."""
    from hermes_cli import kanban_pause_hold as _kph

    try:
        return _kph.local_destination_wait({})
    except Exception:
        logger.warning("async_delegation_kanban_hold_unreadable", exc_info=True)
        return None


def _held_card_status(task_id: str) -> Optional[str]:
    from tools import async_delegation_kanban as _akb

    kb = _akb._kb()
    try:
        with kb.connect_closing(board=_akb._board()) as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    except Exception:
        logger.warning("async_delegation_kanban_card_unreadable task_id=%s", task_id, exc_info=True)
        return None
    return row["status"] if row is not None else None


def _park_held_card(task_id: str, why: str) -> str:
    """Make a held launch's card durably un-dispatchable, in ONE step under the board's dispatch lock (the lock
    spawn_now and a tick take, so park and dispatch are serialized; Prism c-e276793faf9cd84a). Park FIRST: a ready
    card is blocked naming the hold (a ready-and-unclaimed compare-and-set, so it never relabels a running card); a
    card found running has its runner stopped (the identity-checked reclaim kill) and is then parked. Only then is
    the archive tried (bounded retries). Returns the failure-text suffix: ``""`` when archived with nothing stopped."""
    from hermes_cli import kanban_db_connect as _kbc
    from tools import async_delegation_kanban as _akb

    kb = _akb._kb()
    deadline = time.monotonic() + _HELD_PARK_LOCK_WAIT_SECONDS
    while True:
        with _kbc._dispatch_tick_lock(kb.kanban_db_path(board=_akb._board())) as locked:
            if locked or time.monotonic() >= deadline:
                if not locked:
                    # The block is still a compare-and-set on ready+unclaimed: a claim that wins is re-read as
                    # running and stopped, never relabelled.
                    logger.warning("async_delegation_kanban_park_unlocked task_id=%s", task_id)
                return _park_held_card_locked(task_id, why)
        time.sleep(0.2)


def _park_held_card_locked(task_id: str, why: str) -> str:
    from tools import async_delegation_kanban as _akb

    kb = _akb._kb()
    reason = f"delegation launch refused on a held host: {why}"
    stopped = unstoppable = False
    status = None
    try:
        with kb.connect_closing(board=_akb._board()) as conn:
            for _ in range(_HELD_PARK_PASSES):
                row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                status = row["status"] if row is not None else None
                if status == "running":
                    # A runner started before the lock: stop it the way a cancel does (identity-checked kill, the
                    # claim released), then park it on the next pass. Never block_task a running card: that
                    # clears worker_pid and leaves the worker running.
                    if kb.reclaim_task(conn, task_id, reason=reason):
                        stopped = True
                        logger.warning("async_delegation_kanban_held_card_runner_stopped task_id=%s", task_id)
                        continue
                    unstoppable = True
                    break
                if status == "ready" and kb.block_task(conn, task_id, kind="capability", reason=reason,
                                                       require_unclaimed_ready=True):
                    status = "blocked"
                    logger.warning("async_delegation_kanban_held_card_blocked task_id=%s", task_id)
                    break
                if status != "ready":
                    break
    except Exception:
        logger.warning("async_delegation_kanban_park_failed task_id=%s", task_id, exc_info=True)
    note = f"; card {task_id} was running; its runner was stopped" if stopped else ""
    if status != "archived":
        # Parked first; now the archive (it also stops a runner the reclaim could not prove dead).
        for attempt in range(_HELD_ARCHIVE_TRIES):
            if _akb._archive_quietly(task_id):
                status = "archived"
                break
            if attempt + 1 < _HELD_ARCHIVE_TRIES:
                time.sleep(_HELD_ARCHIVE_RETRY_SECONDS)
        else:
            status = _held_card_status(task_id)
    if status == "archived":
        return note
    if status == "blocked":
        return f"{note}; card {task_id} could not be archived and is blocked"
    if unstoppable and status == "running":
        logger.error("async_delegation_kanban_held_card_runner_unstopped task_id=%s", task_id)
        return f"{note}; card {task_id} is running and its runner could not be stopped or archived"
    logger.error("async_delegation_kanban_held_card_unparked task_id=%s status=%s", task_id, status)
    return (f"{note}; card {task_id} could not be archived or blocked (status {status}; its runner finds no "
            "running attempt; the card-end watcher drains it)")


#: ``runtime`` delegate_task reports for a unit whose card spawned.
KANBAN_SPAWNED_RUNTIME = "kanban"


def _note_kanban_launch(delegation_id: str, runtime: str) -> None:
    """Record where a kanban-eligible unit actually runs and wake :func:`kanban_launch_runtime`."""
    with _records_lock:
        rec = _records.get(delegation_id) or {}
        event = rec.get("_kanban_launched")
        if event is None:
            return  # not a kanban-eligible unit
        rec["kanban_runtime"] = runtime
    event.set()


def kanban_launch_runtime(delegation_id: str, timeout: float) -> Optional[str]:
    """Where a dispatched kanban-eligible unit runs (``kanban``, ``in_process (kanban spawn
    failed: <class>)``, ...), waiting up to ``timeout`` for the launch; ``None`` while pending."""
    with _records_lock:
        rec = _records.get(delegation_id) or {}
        event = rec.get("_kanban_launched")
    if event is None or not event.wait(timeout):
        return None
    with _records_lock:
        return rec.get("kanban_runtime")


def _fall_back_in_process(delegation_id: str, record: dict[str, Any], launched: dict[str, Any],
                          old_attempt: str, profile_home: Any, *, detached: bool = False) -> None:
    if not launched.get("fenced"):
        # The card could not be archived and its runner may have started: running the unit here too
        # would put two writers on one tree. Deliver the error instead (Q1: no automatic re-run).
        raise RuntimeError(f"background unit card {launched.get('task_id')} not fenced after a failed "
                           f"spawn ({launched.get('error')}); not run in-process")
    new_attempt = _store.supersede_attempt(delegation_id, old_attempt, profile_home=profile_home,
                                           detached=detached)
    if new_attempt is None:
        raise RuntimeError("background unit stopped before it started (attempt no longer current)")
    with _records_lock:
        record["attempt_id"] = new_attempt
        record.pop("kanban_unit", None)  # the card-end watcher no longer owns this attempt
        # Publish before the child can edit, not after Popen/supervision (a profile with both knobs
        # off must already take the shared lock). Zero reserves a PID outside this gateway.
        record["execution_pid"] = 0 if detached else os.getpid()
    if not _store.mark_submitted(delegation_id, new_attempt, profile_home=profile_home):
        raise RuntimeError("background unit stopped before it started (fallback attempt refused)")


def _durable_record(delegation_id: str, profile_home: Optional[Path]) -> Optional[dict[str, Any]]:
    with _store.locked_registry(profile_home, write=False, snapshot=True) as registry:
        record = registry["records"].get(delegation_id)
        return json.loads(json.dumps(record)) if isinstance(record, dict) else None


def _handed_off_ids() -> list[str]:
    with _records_lock:
        return [r["delegation_id"] for r in _records.values()
                if r.get("detached_handed_off") and r.get("attempt_id")]


def _install_detached_supervision(delegation_id: str, pid: Any, create_time: Any, job_dir: Path, *,
                                  started: bool = True) -> bool:
    """Point the live record's cancel + liveness at the child process and arm the stale monitor.
    False when shutdown already began for this record (it stays a plain recoverable unit).
    ``started=False`` (adoption): the stall clock arms when the supervisor thread actually runs."""
    from tools import delegate_detached as dd

    with _records_lock:
        rec = _records.get(delegation_id)
        if rec is None or rec.get("detached_handed_off") or rec.get("recover_on_shutdown"):
            return False
        rec.update(
            interrupt_fn=lambda: dd.terminate_job(job_dir, pid, create_time),
            progress_fn=dd.heartbeat_progress_fn(lambda: job_dir),
            detached_unit=True, execution_pid=pid, _started=started, _progress_token=None, _progress_ts=time.time())
    _ensure_stale_monitor()
    return True


def _owner_boot_id(delegation_id: str) -> str:
    """The boot that dispatched THIS process's live record (its durable owner unless adopted away)."""
    with _records_lock:
        rec = _records.get(delegation_id) or {}
    return str(rec.get("owner_boot_id") or current_boot_id())


def _handed_off_check(delegation_id: str) -> Callable[[], bool]:
    """True once THIS process's live record for the unit was handed to the next boot (or replaced)."""
    with _records_lock:
        mine = _records.get(delegation_id)

    def _check() -> bool:
        with _records_lock:
            return mine is None or bool(mine.get("detached_handed_off")) or _records.get(delegation_id) is not mine
    return _check


_STAND_DOWN_RETRY_DELAYS = (0.2, 0.5, 1.0)


def _fence_stand_down(delegation_id: str, attempt_id: str, profile_home: Optional[Path],
                      block: Optional[dict[str, Any]] = None) -> Optional[bool]:
    """``_store.stand_down_detached`` retried with a short backoff; None when the outcome stays unknown
    (a registry error says nothing about whether another boot already adopted the attempt)."""
    for delay in (*_STAND_DOWN_RETRY_DELAYS, None):
        try:
            return _store.stand_down_detached(
                delegation_id, attempt_id, _owner_boot_id(delegation_id), profile_home=profile_home,
                block=block)
        except Exception:
            logger.warning("async_delegation_detached_stand_down_failed delegation_id=%s",
                           delegation_id, exc_info=True)
        if delay is not None:
            time.sleep(delay)
    return None


def _run_detached_unit(
    delegation_id: str, attempt_id: str, profile_home: Optional[Path], *, continuation: Optional[str],
    live_delegation_id: Optional[str], fallback_runner: Callable[[], Any],
    on_spawned: Optional[Callable[[], None]] = None,
) -> tuple:
    """Spawn the unit's detached child and wait for its result: ``(result, job_dir)``. A spawn the host
    cannot make restart-safe, or a failed spawn, runs ``fallback_runner`` in-process (``job_dir`` None)."""
    from tools import delegate_detached as dd

    spawned = None
    try:
        durable = _durable_record(delegation_id, profile_home)
        if durable is not None:
            spawned = dd.spawn_child(
                record=durable, attempt_id=attempt_id,
                profile_home=Path(profile_home or _registry_path().parent.parent),
                continuation=continuation, live_delegation_id=live_delegation_id)
    except Exception:
        logger.warning("async_delegation_detached_spawn_failed delegation_id=%s attempt_id=%s",
                       delegation_id, attempt_id, exc_info=True)
        spawned = None
    if spawned is None:
        logger.info("async_delegation_detached_fallback delegation_id=%s: running in-process", delegation_id)
        try:
            _store.clear_detached(delegation_id, attempt_id, profile_home=profile_home)
        except Exception:
            logger.debug("could not clear execution.detached for %s", delegation_id, exc_info=True)
        return fallback_runner(), None
    if on_spawned is not None:  # the gateway-built children never run: close them
        try:
            on_spawned()
        except Exception:
            logger.debug("detached on_spawned hook failed", exc_info=True)
    # Flag the live record BEFORE the registry advertises the child, so a shutdown racing this spawn
    # either sees a detached unit (hand-off) or stood this one down (terminate below; re-dispatch).
    advertise_error: Optional[BaseException] = None
    try:
        advertised = _install_detached_supervision(
            delegation_id, spawned.pid, spawned.create_time, spawned.job_dir) and _store.set_detached_block(
                delegation_id, attempt_id, spawned.block(attempt_id), profile_home=profile_home)
    except Exception as exc:
        # A child nobody supervises or can adopt must not run on (its side effects would repeat on retry).
        logger.warning("async_delegation_detached_supervision_failed delegation_id=%s pid=%s",
                       delegation_id, spawned.pid, exc_info=True)
        advertised, advertise_error = False, exc
    if not advertised:
        # Cancelled, superseded or shutting down between persist and spawn: the child must not run on,
        # and its job dir must not look adoptable (a shutdown re-dispatches the unit on the next boot).
        # Fence it first: an overlapping boot that already adopted this attempt owns the child now.
        stand_down = _fence_stand_down(delegation_id, attempt_id, profile_home, spawned.block(attempt_id))
        if stand_down is None:
            # Unknown: another boot may own the child. Never kill on an unknown; leave the child and its
            # job dir to the next boot's adoption pass (adopts it, or kills it if cancelled/age-capped).
            logger.warning("async_delegation_detached_stand_down_unknown delegation_id=%s pid=%s: "
                           "leaving the child for the next boot", delegation_id, spawned.pid)
            dd.mark_stand_down_unknown(spawned.job_dir)
            with _records_lock:
                rec = _records.get(delegation_id)
                if rec is not None:  # frees the slot; the durable record is the next boot's to decide
                    rec.update(detached_handed_off=True, interrupt_fn=None, progress_fn=None,
                               status="interrupted", completed_at=time.time())
            raise dd.HandedOff(str(spawned.job_dir))
        if not stand_down:
            logger.info("async_delegation_detached_adopted_elsewhere delegation_id=%s pid=%s",
                        delegation_id, spawned.pid)
            raise dd.HandedOff(str(spawned.job_dir))
        dd.terminate_job(spawned.job_dir, spawned.pid, spawned.create_time)
        if dd.wait_for_exit(spawned.pid, spawned.create_time, popen=spawned.popen, job_dir=spawned.job_dir):
            # Confirmed dead: only now may a later generation run (the fence held it back until here).
            try:
                _store.clear_detached_fenced(delegation_id, attempt_id, profile_home=profile_home)
            except Exception:
                logger.warning("could not clear the stood-down fence of %s; the next boot re-checks it",
                               delegation_id, exc_info=True)
            dd.remove_job_dir(spawned.job_dir)
        # Raise, not return: a returned payload with no per-task results classifies as a completed batch.
        cause = (f" Could not record the child in the delegation registry: "
                 f"{type(advertise_error).__name__}: {advertise_error}" if advertise_error is not None else "")
        raise RuntimeError(f"Background delegation stopped before its detached child started work.{cause}")
    abort = _handed_off_check(delegation_id)
    try:
        return dd.wait_for_result(spawned.job_dir, spawned.pid, spawned.create_time, spawned.popen,
                                  abort=abort), spawned.job_dir
    except dd.HandedOff:
        logger.info("async_delegation_detached_handed_off delegation_id=%s pid=%s", delegation_id, spawned.pid)
        raise


def _cleanup_detached_job(delegation_id: str, job_dir: Path, profile_home: Optional[Path]) -> None:
    """Remove the job dir once its result is owned by a terminal record; a result refused by a shutdown
    handoff (record ``recoverable``) stays on disk for the adopting boot."""
    from tools import delegate_detached as dd

    try:
        record = _durable_record(delegation_id, profile_home) or {}
    except Exception:
        return
    if record.get("state") in {"done", "failed", "cancelled"} or not record:
        dd.remove_job_dir(job_dir)


def _adopt_detached(
    durable: dict[str, Any], profile_home: Path, max_async_children: int,
) -> None:
    """Register + supervise one adopted detached unit (same live record shape as the dispatcher's)."""
    from tools import delegate_detached as dd

    delegation_id = durable["delegation_id"]
    attempt_id = durable["attempt"]["attempt_id"]
    block = durable.get("detached") or {}
    job_dir = Path(block.get("job_dir") or dd.job_dir_for(profile_home, attempt_id))
    pid, create_time = block.get("pid"), block.get("create_time")
    source = durable.get("source") or {}
    route = durable.get("route") or {}
    goals = [str(t.get("goal") or "") for t in source.get("tasks") or [] if isinstance(t, dict)]
    with _records_lock:
        _records[delegation_id] = {
            "delegation_id": delegation_id, "goal": goals[0] if len(goals) == 1 else f"{len(goals)} parallel subagents",
            "goals": goals, "context": source.get("shared_context"), "role": "leaf",
            "model": (durable.get("execution") or {}).get("model"),
            "session_key": route.get("session_key", ""), "origin_ui_session_id": route.get("origin_ui_session_id", ""),
            "parent_session_id": route.get("parent_session_id"), "status": "running",
            "dispatched_at": durable.get("created_at"), "completed_at": None,
            "is_batch": source.get("kind") == "batch" or len(goals) > 1, "attempt_id": attempt_id,
            "registry_profile_home": str(profile_home), "slot_key": delegation_id,
            "origin_session_id": route.get("origin_session_id", ""), "_home": hermes_home_key(profile_home),
            "owner_boot_id": (durable.get("attempt") or {}).get("owner_boot_id"),
            "_context": contextvars.copy_context()}
        # The pool is process-wide (every served profile): size it by every live unit, not this profile's.
        live_units = sum(1 for r in _records.values() if r.get("status") in _LIVE_STATES)
    _install_detached_supervision(delegation_id, pid, create_time, job_dir, started=False)
    abort = _handed_off_check(delegation_id)
    executor = _get_executor(max(max_async_children, live_units))

    def _supervise() -> None:
        result: dict[str, Any] = {}
        status = "error"
        handed_off = False
        with _records_lock:
            rec = _records.get(delegation_id)
            if rec is not None:
                rec.update(_started=True, _progress_ts=time.time())  # a queued supervisor is not stalled
        try:
            result = dd.wait_for_result(job_dir, pid, create_time, abort=abort)
            status = _envelope_status(result)
        except dd.HandedOff:
            handed_off = True  # handed to the next boot at shutdown; it adopts and finalizes
        except Exception as exc:
            result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if not handed_off:
                _finalize(delegation_id, result, status, attempt_id=attempt_id,
                          registry_path=_store.registry_path(profile_home))
                _cleanup_detached_job(delegation_id, job_dir, profile_home)

    executor.submit(propagate_context_to_thread(_supervise))


# ── Finalization + completion events ────────────────────────────────────────
def _keep_finished_children(record: dict[str, Any], result: Any, status: str) -> Any:
    """A batch unit that stalled or whose runner raised has no per-task results: children that already
    finished (``record_unit_child``) keep theirs, and only the rest take the unit's status."""
    finished = record.get("_finished_children")  # only batch units record children
    if not finished or result.get("results"):
        return result
    indexes = record.get("task_indexes") or range(len(record.get("goals") or []))
    results = [finished.get(i) or {"task_index": i, "status": status, "summary": None, "error": result.get("error")}
               for i in indexes]
    mark_shared_workspace(results)  # the unfinished ones may have edited: finished children's checks are not current
    return {**result, "results": results}


def _finalize(
    delegation_id: str, result: Any, status: str, *,
    attempt_id: Optional[str] = None, registry_path=None,
) -> None:
    """Atomically claim terminal delivery, push the completion event, then mark ``status``.
    ``result`` is a dict or a callable receiving the record snapshot (stall path). The record
    stays active ("finalizing") until durable persistence and queue publication finish; otherwise
    process shutdown can kill this daemon worker after status flips but before SQLite commits.
    A second call for the same id (late runner return after a forced stall) is a no-op.

    Fork registry protocol: a record carrying an ``attempt_id`` publishes through the canonical
    JSON outbox (``_store.append_terminal`` → ``_publish_restartable_completion``); ``attempt_id``
    guards a late finalize from a superseded attempt. A record flagged ``recover_on_shutdown``
    whose runner was interrupted keeps its running intent for boot-scan recovery; a runner that
    FINISHED inside the shutdown window keeps its real result (Greptile P1 2026-07-11)."""
    with _records_lock:
        record = _records.get(delegation_id)
        if record is None or record.get("status") not in _ACTIVE_STATES:
            return
        expected_attempt = attempt_id or record.get("attempt_id")
        if expected_attempt and record.get("attempt_id") not in {None, expected_attempt}:
            return
        if record.get("detached_handed_off"):
            return  # shutdown handed this detached unit to the next boot (interrupt_all recoverable)
        # Read before the status flips: the stall monitor stopped this unit (``_push_completion_event``).
        record["_stall_stopped"] = record.get("status") == "stalling"
        record["status"] = "finalizing"
        record["completed_at"] = time.time()
        record["interrupt_fn"] = None  # drop the closure; child is done
        record["progress_fn"] = None  # stop stale-monitor sampling
        snapshot = dict(record)
    lease = snapshot.get("_approval_lease")
    if lease is not None:
        lease.release()
    final = result(snapshot) if callable(result) else result
    if snapshot.get("recover_on_shutdown") and status != "completed":
        return
    final = _keep_finished_children(snapshot, final, status)
    if expected_attempt:
        profile_home = (
            registry_path.parent.parent
            if registry_path is not None
            else _record_profile_home(snapshot)
        )
        # The canonical outbox is a persisted copy, and its payload is also what gets queued: the store
        # redacts both, after it has turned the untrusted runner result into plain JSON.
        try:
            payload = _store.append_terminal(
                delegation_id, expected_attempt, final, status, profile_home=profile_home)
        except spill.ResultSpilled as exc:
            logger.error("Async delegation %s: %s; the gateway's drain delivers it", delegation_id, exc)
            _finish_finalization(delegation_id, status)
            return
        if payload is None:
            return
        if snapshot["_stall_stopped"]:
            payload.update(_stall_meta(snapshot))
        # The registry keeps each child's own outcome; only the notice projects a promised resume as waiting.
        children = payload.get("results") or []
        waiting = [waiting_on_resume(child) for child in children]
        if any(waiting) and not all(waiting):
            payload["results"] = [{**child, "status": "waiting_to_resume"} if waits else child
                                  for child, waits in zip(children, waiting)]
        _publish_restartable_completion(payload, final, status, profile_home, silent=bool(waiting) and all(waiting))
        return
    _push_completion_event(snapshot, final, status)
    _finish_finalization(delegation_id, status)


def _finalize_batch(delegation_id: str, combined: dict[str, Any], status: str) -> None:
    """Batch units finalize through the shared ``_finalize`` (fork tests drive it directly)."""
    _finalize(delegation_id, combined, status)


def _finish_finalization(delegation_id: str, status: str) -> None:
    with _records_lock:
        if delegation_id in _records:
            _records[delegation_id]["status"] = status
            # Only an active record is ever force-finalized under its dispatcher's Context; a
            # retained completed one would otherwise pin that turn's agent and history.
            _records[delegation_id].pop("_context", None)
            _records[delegation_id].pop("_finished_children", None)
        _prune_completed_locked()


#: Registry state -> live status for a settled kanban unit (spec §5.4 step 3).
_KANBAN_SETTLE_STATUS = {"done": "completed", "failed": "error", "cancelled": "cancelled"}


def _settle_kanban_record(delegation_id: str, state: Optional[str]) -> bool:
    """Move a ``kanban_unit`` live record out of the active states once its registry record is
    terminal (fixed table; any other state: no settle, retried next tick). The ONLY path that does,
    so the unit's capacity slot, ``active_count`` and ``has_live_for_session`` end with it (I10)."""
    status = _KANBAN_SETTLE_STATUS.get(str(state or ""))
    if status is None:
        return False
    with _records_lock:
        rec = _records.get(delegation_id)
        if rec is None or not rec.get("kanban_unit") or rec.get("status") not in _LIVE_STATES:
            return False
        rec.update(interrupt_fn=None, progress_fn=None, completed_at=time.time(), status=status)
        _prune_completed_locked()
    return True


def _publish_restartable_completion(
    payload: dict[str, Any], result: dict[str, Any], status: str,
    profile_home: Optional[Path], *, silent: bool = False,
) -> None:
    """Synchronize the delivery mirror before exposing the canonical outbox event. ``silent``: every child waits on a
    promised automatic resume, so the outcome is recorded as delivered and the parent hears nothing."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from terminal_backends.process_registry import process_registry

    delegation_id = payload["delegation_id"]
    payload["_registry_profile_home"] = str(profile_home or "")
    token = set_hermes_home_override(profile_home) if profile_home is not None else None
    try:
        if silent:
            _store.acknowledge(payload["event_id"], outcome="delivered", profile_home=profile_home)
        # The JSON outbox is already durable. A failed mirror write must not
        # lose that result or prevent delivery; bound retries and log the gap.
        for attempt in range(3):
            try:
                _persist_completion(payload, result, **({"delivery": "delivered"} if silent else {}))
                break
            except Exception:
                logger.warning(
                    "Async delegation %s: terminal mirror failed (attempt %d/3)",
                    delegation_id, attempt + 1, exc_info=True,
                )
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
        if silent:
            logger.info("Async delegation %s: every child waits on an automatic resume; no completion delivered",
                        delegation_id)
            return
        _mark_result_published(delegation_id)  # before the put: a consumer must never see it owed
        try:
            process_registry.completion_queue.put(payload)
        except Exception:
            logger.error(
                "Async delegation %s: enqueue failed; terminal result retained in outbox",
                delegation_id, exc_info=True,
            )
    finally:
        if token is not None:
            reset_hermes_home_override(token)
        _finish_finalization(delegation_id, status)


def completion_event(record: dict[str, Any], result: dict[str, Any], status: str) -> tuple[dict, dict, bool]:
    """``(event, result, silent)`` for a finished unit: the type='async_delegation' event, the result it carries,
    and whether every child waits on a promised automatic resume (the parent then hears nothing)."""
    result = redact_child_result(result, force=False)
    if record.get("_stall_stopped") and "stall_grace_seconds" not in result:
        # Its runner unwound on the stall monitor's stop inside the grace window: the children read as
        # interrupted, exactly like a user stop. The stall context says which one it was.
        result = {**result, **_stall_meta(record)}
    is_batch = bool(record.get("is_batch"))
    children = result.get("results") or ([] if is_batch else [result])
    waiting = [r for r in children if isinstance(r, dict) and waiting_on_resume(r)]
    silent = bool(children) and len(waiting) == len(children)  # every child will resume: the parent hears nothing
    dispatched_at = record.get("dispatched_at") or time.time()
    completed_at = record.get("completed_at") or time.time()
    if is_batch:
        # Only the notice projects a promise as waiting. Keep the original outcome if a session stop wins.
        if waiting and not silent:
            children = [{**r, "status": "waiting_to_resume"} if r in waiting else r for r in children]
        payload = {
            "is_batch": True, "results": children,
            "live_transcripts": result.get("live_transcripts"), "error": result.get("error"),
            "total_duration_seconds": result.get("total_duration_seconds"),
            **{k: result[k] for k in _store.PLACEMENT_KEYS if k in result},
            **({"group": result["group"]} if result.get("group") is not None else {})}
    else:
        # A runner with no measured count (a cron run without a session) omits api_calls: never a fake 0.
        payload = {
            "summary": result.get("summary"), "error": result.get("error"),
            **({"api_calls": result["api_calls"]} if result.get("api_calls") is not None else {}),
            "duration_seconds": result.get("duration_seconds", round(completed_at - dispatched_at, 2)),
            **{k: result[k] for k in _output.SCHEMA_KEYS if k in result}}
    evt = {
        "type": "async_delegation", "delegation_id": record.get("delegation_id"),
        # session_key routes back to the originating gateway session; "" => CLI.
        "session_key": record.get("session_key", ""),
        "origin_ui_session_id": record.get("origin_ui_session_id", ""),
        "origin_session_id": record.get("origin_session_id", ""),
        "parent_session_id": record.get("parent_session_id"),
        "goal": record.get("goal", ""), **({"goals": record.get("goals")} if is_batch else {}),
        "context": record.get("context"), "toolsets": record.get("toolsets"), "role": record.get("role"),
        "model": record.get("model") if is_batch else (result.get("model") or record.get("model")),
        "status": status, **payload, "dispatched_at": dispatched_at, "completed_at": completed_at,
        **({} if is_batch else {"exit_reason": result.get("exit_reason")}),
        **{k: record[k] for k in _ROUTING_KEYS if record.get(k)},
        **{k: result[k] for k in _STALL_META_KEYS if k in result}}
    return evt, result, silent


def _mark_result_published(delegation_id: Optional[str]) -> None:
    with _records_lock:
        if delegation_id in _records:
            _records[delegation_id]["_result_published"] = True


def _push_completion_event(record: dict[str, Any], result: dict[str, Any], status: str) -> None:
    """Push a type='async_delegation' event onto the shared completion queue. Batch records
    (``is_batch``) carry the per-task ``results`` list (plus live transcript paths, the
    full-fidelity record of each child's run) instead of a single summary. Best-effort: failure
    must not crash the worker, but it WOULD mean a silently-lost result, so we log loudly.

    The queued event is the parent's in-process copy and honours ``security.redact_secrets: false``;
    ``_persist_completion`` re-scrubs with force for the durable row (and the worker IPC)."""
    label = " batch" if record.get("is_batch") else ""
    try:
        from terminal_backends.process_registry import process_registry
    except Exception as exc:  # pragma: no cover  # health: allow BLE001 -- a worker thread logs the lost result
        logger.error(f"Async delegation{label} %s finished but process_registry import failed; "
                     "result lost: %s", record.get("delegation_id"), exc)
        return
    evt, result, silent = completion_event(record, result, status)
    try:
        if _persist_completion(evt, result, delivery="delivered" if silent else "pending") == "dropped":
            return
    except Exception as exc:
        logger.error(f"Async delegation{label} %s: durable completion write failed; delivering in-memory "
                     "only (a restart may report this unit as unknown): %s", record.get("delegation_id"), exc)
    if silent:
        logger.info("Async delegation %s: every child waits on an automatic resume; no completion delivered",
                    record.get("delegation_id"))
        return
    _mark_result_published(record.get("delegation_id"))  # before the put: a consumer must never see it owed
    try:
        process_registry.completion_queue.put(evt)
    except Exception as exc:  # pragma: no cover
        logger.error(f"Async delegation{label} %s: failed to enqueue completion event; "
                     "result lost: %s", record.get("delegation_id"), exc)


def push_task_failure_notice(delegation_id: str, entry: dict[str, Any], *, n_tasks: int) -> None:
    """Surface ONE failed child of a still-running detached batch to the parent now, instead of
    when the slowest sibling finishes. In a 1,393-agent run every wave-1 child died in a 401 storm
    at 08:29 and the parent learned of it at 09:36, when the batch's "unknown outcome" block finally
    arrived: 66 minutes of a dead wave with nothing running. The notice rides the same
    ``type="async_delegation"`` event shape as the batch result (so every drain/route/format path
    treats it identically) with ``task_failure_notice=True`` and a single-entry ``results`` list; the
    batch record is NOT finalized and its consolidated result still arrives. In-process queue only, so the parent's copy
    honours ``security.redact_secrets: false``."""
    entry = redact_child_result(entry, force=False)
    with _records_lock:
        record = _records.get(delegation_id)
        if record is None or record.get("status") not in _ACTIVE_STATES:
            return
        snapshot = dict(record)
    try:
        from terminal_backends.process_registry import process_registry
    except Exception as exc:  # pragma: no cover
        logger.error("Async delegation batch %s: task failure notice dropped (process_registry import): %s", delegation_id, exc)
        return
    evt = {
        "type": "async_delegation", "task_failure_notice": True, "is_batch": True, "n_tasks": n_tasks,
        "delegation_id": delegation_id, "results": [entry],
        "session_key": snapshot.get("session_key", ""),
        "origin_ui_session_id": snapshot.get("origin_ui_session_id", ""),
        "origin_session_id": snapshot.get("origin_session_id", ""),
        "parent_session_id": snapshot.get("parent_session_id"),
        "goal": snapshot.get("goal", ""), "goals": snapshot.get("goals"), "context": snapshot.get("context"),
        "toolsets": snapshot.get("toolsets"), "role": snapshot.get("role"), "model": snapshot.get("model"),
        "status": "running", "dispatched_at": snapshot.get("dispatched_at") or time.time(), "completed_at": time.time(),
        **{k: snapshot[k] for k in _ROUTING_KEYS if snapshot.get(k)}}
    try:
        process_registry.completion_queue.put(evt)
    except Exception as exc:  # pragma: no cover
        logger.error("Async delegation batch %s: failed to enqueue task failure notice: %s", delegation_id, exc)


# ── Stale monitor ───────────────────────────────────────────────────────────
def _ensure_stale_monitor() -> None:
    """Start (once) the stale-delegation monitor thread. One daemon thread serves
    every dispatch; it exits when no monitorable records remain and is restarted
    by the next dispatch with a ``progress_fn``."""
    global _monitor_thread
    with _monitor_lock:
        if _monitor_thread is not None and _monitor_thread.is_alive():
            return
        _monitor_stop.clear()
        _monitor_thread = threading.Thread(
            target=_stale_monitor_loop, name="async-delegate-stale-monitor", daemon=True)
        _monitor_thread.start()


def _sweep_stale_locked(now: float):
    """One monitor pass over ``_records``; caller holds ``_records_lock``. Returns
    ``(stalled, expired, any_monitorable)``: newly-stalling ``(delegation_id, quiet_for, in_tool)``
    tuples, stalling ids past the grace window, and whether anything is left to monitor."""
    stalled, expired, any_monitorable = [], [], False  # (delegation_id, quiet_for, in_tool) / ids past grace
    for record in _records.values():
        status = record.get("status")
        if status == "stalling":
            any_monitorable = True
            if now - (record.get("_interrupted_at") or now) >= _STALL_GRACE_SECONDS:
                expired.append(record["delegation_id"])
            continue
        progress_fn = record.get("progress_fn")
        if status != "running" or progress_fn is None:
            continue
        any_monitorable = True
        if not record.get("_started"):
            continue  # queued behind a full pool: not stalled, but keep the monitor alive for when it starts
        try:
            token, in_tool = progress_fn()
        except Exception:
            # An unreadable child must not look permanently healthy —
            # keep the last timestamp running instead of refreshing it.
            token, in_tool = record.get("_progress_token"), False
        if token != record.get("_progress_token"):
            record.update(_progress_token=token, _progress_ts=now)
            continue
        quiet_for = now - (record.get("_progress_ts") or now)
        limit = _STALE_IN_TOOL_SECONDS if in_tool else _STALE_IDLE_SECONDS
        if quiet_for >= limit:
            # Stall context feeds the terminal event and status listings.
            record.update(
                status="stalling", _interrupted_at=now, _stall_quiet_seconds=round(quiet_for, 2),
                _stall_threshold_seconds=limit, _stall_in_tool=bool(in_tool))
            stalled.append((record["delegation_id"], quiet_for, in_tool))
    return stalled, expired, any_monitorable


def _call_interrupt(fn, msg: str, *args) -> bool:
    """Invoke an ``interrupt_fn``; True on success, else debug-log ``msg`` (+ exc)."""
    if not callable(fn):
        return False
    try:
        fn()
        return True
    except Exception as exc:
        logger.debug(msg, *args, exc)
        return False


def _stale_monitor_loop() -> None:
    """Sweep running delegations for stalled progress. A changed progress token refreshes the
    record's timestamp; a frozen token past the idle/in-tool threshold marks the record
    ``stalling`` and calls ``interrupt_fn``; a ``stalling`` record still unreturned after the
    grace window is force-finalized with a terminal ``stalled`` event."""
    while not _monitor_stop.wait(_STALE_CHECK_INTERVAL):
        now = time.time()
        with _records_lock:
            stalled, expired, any_monitorable = _sweep_stale_locked(now)
        for delegation_id, quiet_for, in_tool in stalled:
            logger.warning("Async delegation %s made no progress for %.0fs "
                           "(in_tool=%s) — interrupting; grace window %.0fs",
                           delegation_id, quiet_for, in_tool, _STALL_GRACE_SECONDS)
            with _records_lock:
                fn = (_records.get(delegation_id) or {}).get("interrupt_fn")
            _call_interrupt(fn, "Async delegation %s stall interrupt failed: %s", delegation_id)
        for delegation_id in expired:
            with _records_lock:
                ctx = (_records.get(delegation_id) or {}).get("_context") or contextvars.copy_context()
            ctx.run(_finalize, delegation_id, lambda rec, d=delegation_id: _stalled_result(d, rec), "stalled")
        if not any_monitorable:
            return


def _stalled_error_text(event_record: dict[str, Any]) -> str:
    """Human wording for a force-finalized stall. This string reaches the user (CLI timeline, Desktop
    async-result card), so it names the task, how long it was silent, and what to do — no issue
    numbers or worker internals (those stay in the log line and the stall_* metadata)."""
    goal = " ".join(str(event_record.get("goal") or "").split())
    label = f'Background task "{goal[:120]}"' if goal else "The background task"
    quiet = float(event_record.get("_stall_quiet_seconds") or 0)
    silence = f" after {round(quiet / 60)} min of no progress" if quiet >= 60 else ""
    return (f"{label} stopped responding{silence} and was cancelled. Nothing else was affected; "
            "ask me to run it again if you still need it.")


def _stall_meta(event_record: dict[str, Any]) -> dict[str, Any]:
    """Structured stall context: lets parents/UIs tell a stall-monitor stop from other outcomes
    without parsing the error string."""
    stall_in_tool = event_record.get("_stall_in_tool")
    return {
        "stalled_after_quiet_seconds": event_record.get("_stall_quiet_seconds"),
        "stall_threshold_seconds": event_record.get("_stall_threshold_seconds"),
        "stall_phase": "in_tool" if stall_in_tool else "idle" if stall_in_tool is not None else None,
        "stall_grace_seconds": _STALL_GRACE_SECONDS}


def _stalled_result(delegation_id: str, event_record: dict[str, Any]) -> dict[str, Any]:
    """Synthetic terminal result for a stalling delegation whose runner never returned."""
    completed_at = event_record.get("completed_at") or time.time()
    duration = round(completed_at - (event_record.get("dispatched_at") or completed_at), 2)
    error = _stalled_error_text(event_record)
    logger.error("Async delegation %s force-finalized as stalled after %.0fs", delegation_id, duration)
    stall_meta = _stall_meta(event_record)
    if event_record.get("is_batch"):
        return {**_batch_crash(error, duration), **stall_meta}
    return {**_single_crash(error, duration), "status": "stalled", "exit_reason": "stalled", **stall_meta}


# ── Observability + control ─────────────────────────────────────────────────
def _children_activity_from_token(token: Any, now: float) -> Optional[list]:
    """Parse a progress token into per-child activity dicts (best-effort): child_run
    emits one ``(api_call_count, current_tool, last_activity_ts)`` tuple per child;
    foreign token shapes degrade to ``None`` entries."""
    try:
        parts = list(token)
    except TypeError:
        return None
    out: list[Optional[dict[str, Any]]] = []
    for part in parts:
        if not (isinstance(part, (list, tuple)) and len(part) >= 2):
            out.append(None)
            continue
        entry: dict[str, Any] = {"api_calls": part[0], "current_tool": part[1]}
        if len(part) >= 3 and isinstance(part[2], (int, float)):
            entry["seconds_since_activity"] = round(max(0.0, now - float(part[2])), 1)
        out.append(entry)
    return out


_RESTART_CONTINUATION = (
    "This job was interrupted by a gateway restart at {timestamp}, so this is not its "
    "first attempt. What an earlier attempt already wrote, sent, pushed or deployed "
    "stands: check its real state before you do it again. Read any "
    "partial artifact at paths explicitly named in the original goal or context, "
    "then CONTINUE from that work rather than starting over. Do not assume an "
    "artifact exists; inspect before using it."
)


# Detached units a recovery pass could not settle (identity unknown, a kill not yet confirmed) are
# re-checked in the same boot: the startup pass runs once per boot, so without this one transient
# inspection failure would leave a live child unsupervised (and its result undelivered) until restart.
_RECOVERY_RETRY_DELAYS = (15.0, 30.0, 60.0, 120.0, 300.0)  # the last delay repeats while undecided
_recovery_retry_pending: dict[str, threading.Timer] = {}
_recovery_retry_attempts: dict[str, int] = {}
_recovery_retries_lock = threading.Lock()


def _schedule_recovery_retry(kwargs: dict[str, Any], undecided: list[str]) -> None:
    key = str(kwargs["profile_home"])
    with _recovery_retries_lock:
        if key in _recovery_retry_pending:
            return
        attempt = _recovery_retry_attempts.get(key, 0)
        _recovery_retry_attempts[key] = attempt + 1
    delay = _RECOVERY_RETRY_DELAYS[min(attempt, len(_RECOVERY_RETRY_DELAYS) - 1)]
    logger.info("async_delegation_detached_recovery_retry home=%s undecided=%d in=%.0fs",
                key, len(undecided), delay)

    def _retry() -> None:
        with _recovery_retries_lock:
            _recovery_retry_pending.pop(key, None)
        if str(current_boot_id()) != str(kwargs["current_boot_id"]):
            return  # this process no longer owns that boot
        try:
            recover_async_delegations(**kwargs)
        except Exception:
            logger.warning("async_delegation_detached_recovery_retry_failed home=%s", key, exc_info=True)
            _schedule_recovery_retry(kwargs, undecided)

    timer = threading.Timer(delay, propagate_context_to_thread(_retry))
    timer.daemon = True
    with _recovery_retries_lock:
        _recovery_retry_pending[key] = timer
    timer.start()


def _detached_attempt_alive(ident: dict[str, Any]) -> bool:
    """Is anything of this attempt possibly still running? Its leader, a recorded tool, or a tool still in
    the leader's process group that no members.json captured (the dispatcher died before its kill).
    Unknown counts as alive: this only decides whether a fence / block may be released, never a signal."""
    from tools import delegate_detached as dd

    pid, create_time = ident.get("pid"), ident.get("create_time")
    job_dir = Path(ident["job_dir"]) if ident.get("job_dir") else None
    if dd.group_state(pid, create_time, job_dir) is not False:
        return True
    if job_dir is None:
        return False
    left = dd.group_survivors(job_dir, pid, create_time)
    return left is None or bool(left)


def recover_async_delegations(
    *,
    current_boot_id: str,
    runner_factory: Callable[[dict[str, Any], str], Any],
    resume_enabled: bool = True,
    profile_home=None,
    max_async_children: Optional[int] = None,
) -> dict[str, int]:
    """Claim and submit restartable records once for one profile/boot."""
    max_async_children = _max_async(max_async_children)
    profile_home = _store.registry_path(profile_home).parent.parent
    from tools import delegate_detached as dd

    # Detached units first, unconditionally (resume_on_restart / detached_background do not gate a child
    # that is already running): adopt live/finished children; a dead child loses its block and falls
    # through to claim_recoveries below as a normal re-dispatch.
    undecided: list[str] = []
    adopted, kill = _store.claim_detached_adoptions(
        current_boot_id=current_boot_id, profile_home=profile_home, owner_alive=is_boot_id_alive,
        probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for,
        stand_down_unknown=dd.stand_down_unknown_dirs, undecided=undecided, survivors=dd.group_survivors,
        alive=_detached_attempt_alive)
    for ident in kill:
        job_dir = Path(ident["job_dir"]) if ident.get("job_dir") else None
        if ident.get("pid") is not None:
            dd.terminate_group(ident.get("pid"), ident.get("create_time"), job_dir=job_dir)
        if ident.get("fenced"):
            # A stood-down child whose dispatcher died before the kill: confirm it (and every tool it
            # started) dead before the re-dispatch below may run its unit again.
            if dd.wait_for_exit(ident.get("pid"), ident.get("create_time"), job_dir=job_dir):
                _store.clear_detached_fenced(ident["fenced"], ident["attempt_id"], profile_home=profile_home)
                dd.remove_job_dir(job_dir)
        elif ident.get("remove_job_dir") and (
                ident.get("pid") is None
                or dd.group_state(ident.get("pid"), ident.get("create_time"), job_dir) is False):
            # An unowned orphan's dir + marker are its only identity: removed only once it is confirmed
            # gone. A child just signalled keeps them; the next pass finds it dead and removes them.
            dd.remove_job_dir(job_dir)
    for durable in adopted:
        _adopt_detached(durable, profile_home, max_async_children)
    if undecided:
        _schedule_recovery_retry(dict(
            current_boot_id=current_boot_id, runner_factory=runner_factory, resume_enabled=resume_enabled,
            profile_home=profile_home, max_async_children=max_async_children), undecided)
    claimed, summary = _store.claim_recoveries(
        current_boot_id=current_boot_id,
        resume_enabled=resume_enabled,
        profile_home=profile_home,
        owner_alive=is_boot_id_alive,
    )
    executor = _get_executor(max_async_children)
    for durable in claimed:
        delegation_id = durable["delegation_id"]
        attempt_id = durable["attempt"]["attempt_id"]
        source = durable.get("source") or {}
        route = durable.get("route") or {}
        tasks = source.get("tasks") or []
        goals = [str(task.get("goal") or "") for task in tasks if isinstance(task, dict)]
        continuation = _RESTART_CONTINUATION.format(
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        )
        try:
            produced = runner_factory(durable, continuation)
            if isinstance(produced, tuple):
                runner, interrupt_fn = produced
            else:
                runner, interrupt_fn = produced, None
            if not callable(runner):
                raise TypeError("resume runner factory did not return a callable")
            if ((durable.get("execution") or {}).get("detached") and _detached_enabled()
                    and dd.spawn_mode() != "degraded"):
                # A detached unit whose child died re-dispatches as a new detached child.
                runner = _detached_recovery_runner(
                    delegation_id, attempt_id, profile_home, continuation, runner)
        except Exception as exc:
            payload = _store.fail_attempt(
                delegation_id,
                attempt_id,
                f"reconstruction failed: {type(exc).__name__}: {exc}",
                profile_home=profile_home,
            )
            if payload:
                from terminal_backends.process_registry import process_registry

                payload["_registry_profile_home"] = str(profile_home or "")
                process_registry.completion_queue.put(payload)
            summary["failed_validation"] += 1
            continue

        live_record: dict[str, Any] = {
            "delegation_id": delegation_id,
            "goal": goals[0] if len(goals) == 1 else f"{len(goals)} parallel subagents",
            "goals": goals,
            "context": source.get("shared_context"),
            "toolsets": (durable.get("execution") or {}).get("toolsets"),
            "role": (tasks[0].get("role") if tasks else "leaf"),
            "model": (durable.get("execution") or {}).get("model"),
            "session_key": route.get("session_key", ""),
            "origin_ui_session_id": route.get("origin_ui_session_id", ""),
            "origin_session_id": route.get("origin_session_id", ""),
            "parent_session_id": route.get("parent_session_id"),
            "_home": hermes_home_key(profile_home),
            "status": "running",
            "dispatched_at": durable.get("created_at"),
            "completed_at": None,
            "interrupt_fn": interrupt_fn,
            "is_batch": source.get("kind") == "batch" or len(goals) > 1,
            "attempt_id": attempt_id,
            "owner_boot_id": current_boot_id,
            "registry_profile_home": str(
                profile_home or _registry_path().parent.parent
            ),
        }
        with _records_lock:
            _records[delegation_id] = live_record

        def _worker(
            _runner=runner,
            _delegation_id=delegation_id,
            _attempt_id=attempt_id,
        ) -> None:
            result: dict[str, Any] = {}
            status = "error"
            handed_off = False
            try:
                # Before the attempt is marked started: a wait the next restart cuts spent no relaunch.
                prepare = getattr(_runner, "prepare", None)
                if prepare is not None and prepare() is False:
                    handed_off = True
                    with _records_lock:
                        _records.pop(_delegation_id, None)
                    return
                submitted = _store.mark_submitted(
                    _delegation_id,
                    _attempt_id,
                    profile_home=profile_home,
                )
                if not submitted:
                    logger.info(
                        "async_delegation_recovery_skipped delegation_id=%s attempt_id=%s reason=cancelled_or_superseded",
                        _delegation_id,
                        _attempt_id,
                    )
                    return
                logger.info(
                    "async_delegation_redispatched delegation_id=%s attempt_id=%s current_boot_id=%s",
                    _delegation_id,
                    _attempt_id,
                    current_boot_id,
                )
                value = _runner()
                result = value if isinstance(value, dict) else {}
                child_results = result.get("results") or []
                if child_results and all(
                    item.get("status") not in {"completed", "success"} for item in child_results
                ):
                    status = "error"
                else:
                    status = _single_status(result)
            except dd.HandedOff:
                handed_off = True  # shutdown handed the re-dispatched child to the next boot
            except Exception as exc:
                logger.exception(
                    "Recovered async delegation %s crashed", _delegation_id
                )
                result = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            finally:
                if not handed_off:
                    _finalize(
                        _delegation_id,
                        result,
                        status,
                        attempt_id=_attempt_id,
                        registry_path=_store.registry_path(profile_home),
                    )

        try:
            executor.submit(propagate_context_to_thread(_worker))
        except Exception as exc:
            with _records_lock:
                _records.pop(delegation_id, None)
            payload = _store.fail_attempt(
                delegation_id,
                attempt_id,
                f"submission failed: {type(exc).__name__}: {exc}",
                profile_home=profile_home,
            )
            if payload:
                from terminal_backends.process_registry import process_registry

                payload["_registry_profile_home"] = str(profile_home or "")
                process_registry.completion_queue.put(payload)
    return summary


def _detached_enabled() -> bool:
    from agent.subagents.config import _get_detached_background

    return _get_detached_background()


def _detached_recovery_runner(delegation_id, attempt_id, profile_home, continuation, fallback_runner):
    """Re-dispatch of a detached unit whose child died: spawn a new child for the new attempt."""
    def _runner() -> dict[str, Any]:
        result, job_dir = _run_detached_unit(
            delegation_id, attempt_id, profile_home, continuation=continuation,
            live_delegation_id=None, fallback_runner=fallback_runner)
        if job_dir is not None:
            # Cleanup after _finalize: the job dir is removed once the record is terminal.
            threading.Timer(5.0, _cleanup_detached_job, args=(delegation_id, job_dir, profile_home)).start()
        return result
    return _runner


def enqueue_pending_outbox(
    *, current_boot_id: str, profile_home=None
) -> int:
    """Replay both restart and terminal events through the existing queue."""
    profile_home = _store.registry_path(profile_home).parent.parent
    payloads = _store.enqueue_pending_outbox(
        current_boot_id=current_boot_id,
        profile_home=profile_home,
    )
    if payloads:
        from terminal_backends.process_registry import process_registry

        for payload in payloads:
            payload["_registry_profile_home"] = str(
                profile_home or _registry_path().parent.parent
            )
            process_registry.completion_queue.put(payload)
    return len(payloads)


def acknowledge_outbox_event(
    event_id: str,
    *,
    outcome: str,
    reason: Optional[str] = None,
    profile_home=None,
    admission: Optional[dict[str, Any]] = None,
) -> bool:
    return _store.acknowledge(
        event_id,
        outcome=outcome,
        reason=reason,
        profile_home=profile_home,
        admission=admission,
    )


def list_async_delegations() -> list[dict[str, Any]]:
    """Snapshot of async delegations (running + recently completed) without callables or private
    monitor bookkeeping; adds computed live fields for UIs (``seconds_since_progress``,
    ``children_activity``/``in_tool`` sampled from ``progress_fn``) and stall context once tripped.
    Durable (JSON registry) records without a live handle are listed too, with their attempt
    generation and cancel attribution (fork, Phase-0 forensics).

    Safe to call from any thread. See #51690.
    """
    now = time.time()
    samplers: dict[str, Callable] = {}
    with _records_lock:
        live: dict[str, dict[str, Any]] = {}
        for r in _records.values():
            item = {k: v for k, v in r.items() if k not in {"interrupt_fn", "progress_fn"} and not k.startswith("_")}
            if r.get("_home"):
                item["profile_home"] = r["_home"]
            status = r.get("status")
            if status in _ACTIVE_STATES:
                if r.get("_progress_ts"):
                    item["seconds_since_progress"] = round(now - r["_progress_ts"], 1)
                if callable(r.get("progress_fn")):
                    samplers[str(r.get("delegation_id"))] = r["progress_fn"]
            if status in ("stalling", "stalled"):
                for src, dst in _STALL_FIELD_MAP:
                    if r.get(src) is not None:
                        item[dst] = r.get(src)
            live[str(r.get("delegation_id"))] = item
    try:
        durable_records = _store.read_registry().get("records", {})
    except _store.RegistryError:
        durable_records = {}
    for delegation_id, record in durable_records.items():
        if not isinstance(record, dict):
            continue
        if delegation_id in live:
            # The runner thread can outlive a durable cancel by many seconds;
            # surface the durable attribution even while the in-memory handle
            # still reports the delegation as running (Phase-0 forensics).
            cancel_attribution = record.get("cancel_attribution")
            if isinstance(cancel_attribution, dict) and "cancel_attribution" not in live[delegation_id]:
                live[delegation_id]["cancel_attribution"] = {
                    "reason": cancel_attribution.get("reason"),
                    "caller": cancel_attribution.get("caller"),
                    "cancelled_at": cancel_attribution.get("cancelled_at"),
                }
            continue
        source = record.get("source") or {}
        execution = record.get("execution") or {}
        attempt = record.get("attempt") or {}
        terminal = record.get("terminal") or {}
        tasks = source.get("tasks") or []
        goal = tasks[0].get("goal") if tasks and isinstance(tasks[0], dict) else ""
        live[delegation_id] = {
            "delegation_id": delegation_id,
            "status": record.get("state"),
            "generation": attempt.get("generation", 0),
            "redispatch_count": attempt.get("redispatch_count", 0),
            "dispatched_at": record.get("created_at"),
            "completed_at": terminal.get("completed_at"),
            "model": execution.get("model"),
            "goal": str(goal or "")[:160],
        }
        cancel_attribution = record.get("cancel_attribution")
        if isinstance(cancel_attribution, dict):
            live[delegation_id]["cancel_attribution"] = {
                "reason": cancel_attribution.get("reason"),
                "caller": cancel_attribution.get("caller"),
                "cancelled_at": cancel_attribution.get("cancelled_at"),
            }

    items = list(live.values())
    # Sample OUTSIDE the lock — progress_fn reads child-agent attributes and a
    # slow/broken sampler must not block every dispatch/finalize.
    for item in items:
        fn = samplers.get(str(item.get("delegation_id")))
        if fn is None:
            continue
        try:
            token, in_tool = fn()
        except Exception:
            continue
        activity = _children_activity_from_token(token, now)
        if activity is not None:
            item["children_activity"] = activity
        item["in_tool"] = bool(in_tool)
    return items


def _mark_recoverable(
    delegation_ids: list[str], *, lock_timeout: float = 0.1,
    reason: str = "unspecified", caller: str = "",
) -> bool:
    return _store.transition_owned(
        delegation_ids,
        "recoverable",
        timeout=lock_timeout,
        reason=reason,
        caller=caller,
    )


def _immediate_caller(depth: int = 2) -> str:
    """``file:line:func`` of the runtime frame that asked for a cancel.

    Phase-0 cancel forensics: cheap single-frame lookup (no full traceback)
    naming WHO invoked ``interrupt_all``/``interrupt_for_session`` so the
    durable record's ``cancel_attribution.caller`` is meaningful even without
    reading the captured stack.
    """
    try:
        import sys

        frame = sys._getframe(depth)
        return f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno}:{frame.f_code.co_name}"
    except Exception:  # pragma: no cover - forensics must never break a cancel
        return "unknown"


def _interrupt_records(targets: list[dict[str, Any]], caller: str, reason: str, msg: str) -> int:
    """Call ``interrupt_fn`` on each record; log ``msg`` once; returns how many succeeded."""
    for record in targets:
        lease = record.get("_approval_lease")
        if lease is not None:
            lease.release()
    count = sum(
        _call_interrupt(r.get("interrupt_fn"), "%s: %s interrupt failed: %s", caller, r.get("delegation_id"))
        for r in targets)
    if count:
        logger.info(msg, count, reason)
    return count


def interrupt_all(
    reason: str = "shutdown", *, recoverable: bool = False, lock_timeout: float = 0.1,
    boot_id: Optional[str] = None, include_kanban: bool = False, resumable: bool = False,
) -> int:
    """Signal every running async delegation to stop (``/stop``, shutdown). Returns how
    many. The child still emits a completion event (status='interrupted') via the
    normal finalize path. ``resumable`` (gateway shutdown): a restart, not a person, stops
    them, so each child keeps a resumable record (``resumable``).

    ``recoverable`` (gateway shutdown) marks the records for boot-scan re-dispatch instead of
    terminal cancel. ``boot_id`` scopes the DURABLE cancel to the caller's own boot, matching
    the in-memory half (which only ever signals records in this process's ``_records``). It
    DEFAULTS to this process's boot id, so the scoping is structural: no shutdown path has to
    remember to opt in. Pass ``""`` to deliberately cancel across boots.

    ``include_kanban``: kanban-runtime units (``kanban_unit``) run in their own process and are
    skipped in both modes unless set: no ``recover_on_shutdown``, no recoverable flip (which would
    make the runner's terminal write refused), no signal, no durable cancel (I9). A shutdown leaves
    them running for the next boot; only a session-scoped stop reaches them.
    """
    caller = _immediate_caller()
    if resumable:
        from agent.subagents.resumable import note_gateway_shutdown
        note_gateway_shutdown()
    if boot_id is None:
        boot_id = current_boot_id()
    with _records_lock:
        targets = [r for r in _records.values() if r.get("status") in _ACTIVE_STATES
                   and (include_kanban or not r.get("kanban_unit"))]
        if recoverable:
            for record in targets:
                record["recover_on_shutdown"] = True
                if record.get("detached_unit"):
                    # A detached unit's child is its own process: it keeps running across the restart
                    # and the next boot adopts it (docs/dev/delegate-detached-background.md). Mark it
                    # recoverable, never signal it, and hand it off: this process's supervisor must
                    # neither finalize nor signal it again (the adopter reuses the same attempt id, so
                    # append_terminal alone would not fence us off).
                    record.update(detached_handed_off=True, interrupt_fn=None, progress_fn=None)
            targets = [r for r in targets if not r.get("detached_unit")]
        # Snapshot under the lock: a detached unit installing its supervision after this point
        # (it sees recover_on_shutdown and stands down) must not have its child signalled here.
        targets = [dict(r) for r in targets]
    durable_ids = [r["delegation_id"] for r in targets if r.get("attempt_id")]
    durable_ids += [d for d in _handed_off_ids() if d not in durable_ids] if recoverable else []
    if recoverable and durable_ids:
        # Best-effort optimization only. Lock acquisition is bounded so shutdown
        # never stalls; running+dead-boot recovery is the guaranteed equivalent.
        _mark_recoverable(durable_ids, lock_timeout=lock_timeout, reason=reason, caller=caller)
    elif not recoverable:
        # /stop and other explicit parent/user cancellation are terminal,
        # including resume-disabled records without a live handle.
        _store.cancel_matching(
            all_active=True, owner_boot_id=str(boot_id or ""), reason=reason, caller=caller,
            include_kanban=include_kanban)
    return _interrupt_records(targets, "interrupt_all", reason, "Interrupted %d async delegation(s) (%s)")


def interrupt_for_session(
    session_key: str = "", origin_ui_session_id: str = "", parent_session_id: str = "", reason: str = "session_end",
) -> int:
    """Signal running async delegations owned by ONE ending session to stop (any
    selector matches, see ``_session_records``). Returns how many.

    Greptile P1 2026-07-11: when BOTH ``session_key`` and ``parent_session_id`` are supplied,
    the pair is a SCOPED selector — ``session_key`` alone must not claim records spawned by a
    PRIOR session in the same chat (the platform key survives /new resets). A record with no
    recorded parent_session_id (legacy) still matches by key; a record WITH one must agree."""
    if not session_key and not origin_ui_session_id and not parent_session_id:
        return 0
    # Cancel pending resumes before reading the live runs. A child that starts during cancellation
    # is already registered, so the interrupt can still reach it.
    from agent.subagents.auto_resume import supersede_for_session
    try:
        supersede_for_session(session_key=session_key, origin_ui_session_id=origin_ui_session_id,
                              parent_session_id=parent_session_id, reason=reason)
    except Exception:  # health: allow BLE001 -- the interrupt itself must still run
        logger.warning("could not cancel automatic resumes for an ending session", exc_info=True)
    targets = _session_records(_ACTIVE_STATES, session_key, origin_ui_session_id, parent_session_id)
    if session_key and parent_session_id:
        targets = [r for r in targets
                   if (origin_ui_session_id and str(r.get("origin_ui_session_id") or "") == origin_ui_session_id)
                   or str(r.get("parent_session_id") or "") in ("", parent_session_id)]
    # Explicit cancellation is durable before the signal, including records
    # left untouched while resume_on_restart was disabled.
    _store.cancel_matching(
        session_key=session_key, parent_session_id=parent_session_id,
        origin_ui_session_id=origin_ui_session_id, reason=reason, caller=_immediate_caller())
    return _interrupt_records(
        targets, "interrupt_for_session", reason, "Interrupted %d async delegation(s) for ending session (%s)")


def refuse_for_session(token: Any, *, session_key: str = "", parent_session_ids=()) -> None:
    """Refuse new dispatches for ONE closing session (any selector matches) until ``allow_for_session``.
    Set before ``interrupt_for_session``: a dispatch registered first is interrupted, a later one refused."""
    fence = {("session_key", session_key)} if session_key else set()
    fence.update(("parent_session_id", parent) for parent in parent_session_ids if parent)
    with _records_lock:
        _unfence(token)
        _refused[token] = frozenset(fence)
        for selector in fence:
            _refused_by.setdefault(selector, set()).add(token)


def refused_for_session(token: Any) -> bool:
    """Whether *token*'s session is closed to new dispatches (``refuse_for_session``, not yet lifted)."""
    with _records_lock:
        return token in _refused


def allow_for_session(token: Any) -> None:
    """Lift ONE session's refusal: a viewer attached again, or the owner retired its live state."""
    with _records_lock:
        _unfence(token)


def _unfence(token: Any) -> None:
    """Drop *token*'s refusal; caller holds ``_records_lock``."""
    for selector in _refused.pop(token, ()):
        tokens = _refused_by[selector]
        tokens.discard(token)
        if not tokens:
            del _refused_by[selector]


def _reset_for_tests() -> None:
    """Test-only: clear all state and tear down the executor + monitor."""
    global _executor, _executor_max_workers, _monitor_thread, _sync_fallback_registry_cap
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=False)
        _executor = None
        _executor_max_workers = 0
    _monitor_stop.set()
    with _monitor_lock:
        thread, _monitor_thread = _monitor_thread, None
    if thread is not None and thread.is_alive():
        thread.join(timeout=2)
    with _records_lock:
        _records.clear()
        _refused.clear()
        _refused_by.clear()
    with _recovery_retries_lock:
        for timer in _recovery_retry_pending.values():
            timer.cancel()
        _recovery_retry_pending.clear()
        _recovery_retry_attempts.clear()
    with _orphan_lock:
        _offered.clear()
        _startup_replayed.clear()
        _drop_counted.clear()
        _last_orphan_sweep.clear()
        _reoffered_at.clear()
    with _held_lock:
        _held_copies.clear()
    _sync_fallback_registry_cap = 0
