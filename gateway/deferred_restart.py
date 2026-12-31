"""Durable per-session SELF restart requests.

Plain resume requests are one-shot dropbox messages. Deferred restarts are a
separate typed lifecycle: the initiating turn arms its own request, one task
wins a gateway-wide mkdir CAS, and the next boot is the sole terminal consumer.
A later boot never signals; that boot already satisfied the restart intent.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from gateway.resume_requests import dropbox_dir

logger = logging.getLogger(__name__)

# How long a restart leader waits for one peer request's delivery barrier, from first seeing it.
# Above the 30s barrier the gateway arms with, so a live peer always reports first; only a request
# whose owning task died (it will never report) runs this out.
PEER_DELIVERY_TIMEOUT_S = 35.0
PEER_DELIVERY_POLL_S = 0.05
BOOT_GATE_BUDGET_S = 10.0  # all a boot may wait for the restart gate, however many requests are held

DEFERRED_RESTART_KIND = "deferred_restart"
REQUEST_STATES = frozenset(
    {
        "held",  # stored, but its approval is not settled: nothing arms it, and the next boot asks the gate
        "submitted",
        "armed",
        "claimed",
        "coalesce_pending",
        "consumed",
        "rejected",
    }
)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _state_from_name(path: Path) -> str:
    parts = path.name.split(".")
    if len(parts) < 3 or parts[-1] != "json":
        raise ValueError(f"invalid deferred restart filename: {path.name}")
    state = parts[-2]
    if state not in REQUEST_STATES:
        raise ValueError(f"invalid deferred restart state: {state}")
    return state


@dataclass(frozen=True)
class DeferredRestartRequest:
    request_id: str
    session_key: str
    handoff: str
    boot_id: str
    intent_ts: float
    state: str
    path: Path
    requester: str = ""  # who asked; empty in a request an older runtime wrote
    reason: str = ""
    approval_record: str = ""  # the gate's record of the owner's word this request spends; empty when he was asked

    @classmethod
    def load(cls, path: Path) -> "DeferredRestartRequest":
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if payload.get("kind") != DEFERRED_RESTART_KIND:
            raise ValueError("not a deferred restart request")
        state = _state_from_name(Path(path))
        return cls(
            request_id=str(payload["request_id"]),
            session_key=str(payload["session_key"]),
            handoff=str(payload.get("handoff") or ""),
            boot_id=str(payload["boot_id"]),
            intent_ts=float(payload["intent_ts"]),
            state=state,
            path=Path(path),
            requester=str(payload.get("requester") or ""),
            reason=str(payload.get("reason") or ""),
            approval_record=str(payload.get("approval_record") or ""),
        )

    def payload(self, *, state: str | None = None) -> dict[str, Any]:
        return {
            "kind": DEFERRED_RESTART_KIND,
            "request_id": self.request_id,
            "session_key": self.session_key,
            "handoff": self.handoff,
            "boot_id": self.boot_id,
            "intent_ts": self.intent_ts,
            "state": state or self.state,
            "requester": self.requester,
            "reason": self.reason,
            "approval_record": self.approval_record,
        }


def submit_deferred_restart(
    hermes_home: Path,
    *,
    session_key: str,
    handoff: str,
    boot_id: str,
    intent_ts: float | None = None,
    request_id: str | None = None,
    requester: str = "",
    reason: str = "",
    approval_record: str = "",
    state: str = "submitted",
) -> DeferredRestartRequest:
    """Atomically publish a typed deferred SELF restart request."""
    if not session_key:
        raise ValueError("session_key is required")
    if not boot_id:
        raise ValueError("boot_id is required")
    if state not in REQUEST_STATES:
        raise ValueError(f"invalid deferred restart state: {state}")
    rid = str(request_id or uuid.uuid4().hex)
    if not rid or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in rid):
        raise ValueError("request_id contains unsafe characters")
    directory = dropbox_dir(Path(hermes_home))
    path = directory / f"{rid}.{state}.json"
    request = DeferredRestartRequest(
        request_id=rid,
        session_key=str(session_key),
        handoff=str(handoff or ""),
        boot_id=str(boot_id),
        # Persist wall time: monotonic epochs reset across host reboots, while
        # deferred requests intentionally survive both process and host boots.
        intent_ts=float(time.time() if intent_ts is None else intent_ts),
        state=state,
        path=path,
        requester=str(requester or ""),
        reason=str(reason or ""),
        approval_record=str(approval_record or ""),
    )
    _atomic_write_json(path, request.payload())
    return request


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class DeferredRestartCoordinator:
    """Own same-boot arm/election while boot reconciliation owns deletion."""

    def __init__(self, hermes_home: Path, *, boot_id: str) -> None:
        self.hermes_home = Path(hermes_home)
        self.boot_id = str(boot_id)
        self.requests_dir = dropbox_dir(self.hermes_home)
        self.leader_dir = self.hermes_home / "gateway" / ".restart-leader.d"
        self._scheduled: dict[str, asyncio.Task] = {}
        self._owned_requests: dict[str, DeferredRestartRequest] = {}
        self._delivery_ready: set[str] = set()
        self._approved_ids: set[str] = set()
        # Leader-latch I/O is serialized so a durable write running on a worker
        # thread cannot interleave with the compensating cleanup that runs when
        # the awaiting coroutine is cancelled mid-write. Without this, the
        # cleanup rmtree's the latch and the straggler write then RESURRECTS it
        # (``_atomic_write_json`` re-mkdirs its parent), leaving an orphaned
        # ``committed: true`` latch for a restart that was never signalled.
        self._latch_io = threading.Lock()
        self._latch_abandoned = False
        self._latch_discard_thread: threading.Thread | None = None

    def scan(self) -> list[DeferredRestartRequest]:
        try:
            paths = sorted(self.requests_dir.glob("*.json"))
        except OSError:
            return []
        requests: list[DeferredRestartRequest] = []
        for path in paths:
            try:
                requests.append(DeferredRestartRequest.load(path))
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
        return requests

    def transition(
        self, request: DeferredRestartRequest, state: str
    ) -> DeferredRestartRequest:
        """CAS by rename, then atomically refresh the redundant payload state."""
        if state not in REQUEST_STATES:
            raise ValueError(f"invalid deferred restart state: {state}")
        if request.state == state:
            return request
        destination = request.path.with_name(f"{request.request_id}.{state}.json")
        os.replace(request.path, destination)
        updated = replace(request, state=state, path=destination)
        if state in {"armed", "claimed", "coalesce_pending"}:
            self._owned_requests[updated.session_key] = updated
        else:
            self._owned_requests.pop(updated.session_key, None)
        try:
            _atomic_write_json(destination, updated.payload())
        except OSError:
            # The filename is the authoritative lifecycle state. Once the CAS
            # rename succeeds, a redundant payload refresh must not orphan the
            # durable request before its in-memory owner can be scheduled.
            logger.warning(
                "Deferred restart payload refresh failed after transition to %s; "
                "filename state remains authoritative for %s",
                state,
                request.request_id,
                exc_info=True,
            )
        return updated

    def reject(self, request: DeferredRestartRequest, reason: str) -> DeferredRestartRequest:
        rejected = self.transition(request, "rejected")
        payload = rejected.payload()
        payload["rejected_reason"] = str(reason)
        _atomic_write_json(rejected.path, payload)
        logger.warning(
            "Deferred restart request %s rejected: %s", request.request_id, reason
        )
        return rejected

    def pending_for_session(self, session_key: str) -> DeferredRestartRequest | None:
        """This boot's request for *session_key* that has not finished, if there is one."""
        return next((request for request in self.scan()
                     if request.session_key == session_key and request.boot_id == self.boot_id
                     and self._settled(request) and request.state not in {"consumed", "rejected"}), None)

    def _settled(self, request: DeferredRestartRequest) -> bool:
        return request.state != "held" or request.request_id in self._approved_ids

    def submit_approved(self, *, session_key: str, reason: str, requester: str) -> DeferredRestartRequest:
        """File a request a person approved in this process.

        It arms without a breadcrumb: that file is how an outside script proves which session asked, and it
        expires after ten minutes, which a long turn outlives. This proof is held in memory instead."""
        return self.approve_held(self.submit_held(session_key=session_key, reason=reason, requester=requester))

    def submit_held(self, *, session_key: str, reason: str, requester: str,
                    approval_record: str = "") -> DeferredRestartRequest:
        """Store a request that no turn end arms until ``approve_held``. A one-use approval is spent in between, so
        that nothing which can fail is left to do once it is spent. The file itself says it is held: a gateway that
        goes away in between leaves a request perhaps nobody approved. The next boot asks the gate whether
        *approval_record* was spent for it, and drops it unless the gate says so."""
        return submit_deferred_restart(
            self.hermes_home, session_key=session_key, boot_id=self.boot_id, state="held",
            handoff=f"The gateway restart you requested is done. Why you asked for it: {reason}",
            requester=requester, reason=reason, approval_record=approval_record)

    def approve_held(self, request: DeferredRestartRequest) -> DeferredRestartRequest:
        """Let the next turn end arm *request*. This process's memory is enough for that; the rename only keeps the
        request for the next boot, should the gateway go away before the turn ends."""
        self._approved_ids.add(request.request_id)
        submitted = request.path.with_name(f"{request.request_id}.submitted.json")
        try:
            os.replace(request.path, submitted)
        except OSError:
            logger.warning("Approved restart request %s is still marked held on disk", request.request_id, exc_info=True)
            return request
        return replace(request, state="submitted", path=submitted)

    def withdraw_held(self, request: DeferredRestartRequest) -> None:
        """Drop a held request that got no approval. One that cannot be deleted stays held, so it never arms."""
        try:
            request.path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Held restart request %s could not be deleted; it stays held", request.request_id, exc_info=True)

    def arm_for_session(
        self,
        session_key: str,
        *,
        consume_breadcrumb: Callable[[str], bool],
    ) -> str:
        """Validate and atomically arm this session's submitted request."""
        matching = [
            request
            for request in self.scan()
            if request.state in {"submitted", "held"} and request.session_key == session_key
            and self._settled(request)
        ]
        if not matching:
            return "absent"
        request = matching[0]
        if request.boot_id != self.boot_id:
            self.reject(request, "stale boot_id")
            return "rejected"
        try:
            breadcrumb_ok = request.request_id in self._approved_ids or bool(consume_breadcrumb(session_key))
        except Exception:
            breadcrumb_ok = False
        if not breadcrumb_ok:
            self.reject(request, "missing, mismatched, or replayed breadcrumb")
            return "rejected"
        try:
            armed = self.transition(request, "armed")
        except FileNotFoundError:
            return "lost"
        self._owned_requests[session_key] = armed
        return "armed"

    def schedule_armed(
        self,
        session_key: str,
        *,
        delivery_event: asyncio.Event,
        delivery_timeout: float,
        record_replay: Callable[[DeferredRestartRequest], Any],
        mark_self: Callable[[DeferredRestartRequest], Any],
        signal_restart: Callable[[], Any],
        checkpoint: Callable[[str, DeferredRestartRequest], Any] | None = None,
    ) -> asyncio.Task:
        existing = self._scheduled.get(session_key)
        if existing is not None and not existing.done():
            return existing
        request = self._owned_requests.get(session_key)
        if request is None or request.state not in {"armed", "claimed"}:
            request = next(
                (
                    item
                    for item in self.scan()
                    if item.session_key == session_key
                    and item.state in {"armed", "claimed"}
                ),
                None,
            )
        if request is None:
            raise LookupError(f"no armed deferred restart for {session_key}")
        self._owned_requests[session_key] = request
        task = asyncio.create_task(
            self._run_armed(
                request,
                delivery_event=delivery_event,
                delivery_timeout=delivery_timeout,
                record_replay=record_replay,
                mark_self=mark_self,
                signal_restart=signal_restart,
                checkpoint=checkpoint,
            )
        )
        self._scheduled[session_key] = task
        return task

    def _publish_leader_meta(
        self,
        request: DeferredRestartRequest,
        *,
        committed: bool,
        commit_ts: float | None = None,
    ) -> None:
        with self._latch_io:
            if self._latch_abandoned:
                # This leadership attempt was already compensated (the awaiting
                # coroutine was cancelled and the latch discarded). Writing now
                # would re-create the latch directory underneath the cleanup and
                # publish a committed latch for a restart nobody will signal.
                logger.debug(
                    "leader meta publish skipped for %s; latch already abandoned",
                    request.request_id,
                )
                return
            _atomic_write_json(
                self.leader_dir / "meta.json",
                {
                    "request_id": request.request_id,
                    "epoch": self.boot_id,
                    "pid": os.getpid(),
                    "boot_id": self.boot_id,
                    "committed": bool(committed),
                    "commit_ts": commit_ts,
                },
            )

    def _claim_leader_latch(self) -> None:
        """Mark a freshly-won latch as live again after a previous discard."""
        with self._latch_io:
            self._latch_abandoned = False

    def _settle_leader_latch(self) -> None:
        """Block until any pending discard has finished removing the latch.

        The retry loop re-attempts the ``os.mkdir`` CAS; if a discard from the
        previous attempt were still pending, it would delete the latch this
        attempt just won.
        """
        thread = self._latch_discard_thread
        if thread is not None:
            thread.join(timeout=5.0)
            self._latch_discard_thread = None

    def _discard_leader_latch(self) -> None:
        """Abandon this leadership attempt and remove the latch.

        Runs on a daemon thread rather than inline: it must be able to WAIT for
        an in-flight worker-thread meta publish to finish, and its caller is a
        ``finally`` block that may already be unwinding a cancellation (where an
        ``await`` would immediately re-raise) and must not block the event loop
        on latch I/O either way.
        """

        def _discard() -> None:
            with self._latch_io:
                self._latch_abandoned = True
                shutil.rmtree(self.leader_dir, ignore_errors=True)

        thread = threading.Thread(
            target=_discard, name="deferred-restart-latch-discard", daemon=True
        )
        self._latch_discard_thread = thread
        thread.start()

    def _read_leader_meta(self) -> dict[str, Any] | None:
        try:
            payload = json.loads((self.leader_dir / "meta.json").read_text(encoding="utf-8-sig"))
            return payload if isinstance(payload, dict) else None
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    async def _run_armed(
        self,
        request: DeferredRestartRequest,
        *,
        delivery_event: asyncio.Event,
        delivery_timeout: float,
        record_replay: Callable[[DeferredRestartRequest], Any],
        mark_self: Callable[[DeferredRestartRequest], Any],
        signal_restart: Callable[[], Any],
        checkpoint: Callable[[str, DeferredRestartRequest], Any] | None,
    ) -> str:
        try:
            await asyncio.wait_for(delivery_event.wait(), timeout=max(0.0, delivery_timeout))
        except asyncio.TimeoutError:
            logger.warning(
                "SELF restart delivery barrier timed out for %s; delivery state is UNKNOWN "
                "and the final response may be lost",
                request.session_key,
            )
        self._delivery_ready.add(request.request_id)

        retry_delay = 0.01
        while True:
            # A discard from a previous attempt runs on its own thread; let it
            # finish before re-running the CAS, or it would delete the latch
            # this attempt is about to win.
            await asyncio.to_thread(self._settle_leader_latch)
            try:
                os.mkdir(self.leader_dir)
                winner = True
            except FileExistsError:
                winner = False
            if winner:
                self._claim_leader_latch()
                try:
                    return await self._run_as_leader(
                        request,
                        record_replay=record_replay,
                        mark_self=mark_self,
                        signal_restart=signal_restart,
                        checkpoint=checkpoint,
                    )
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    # A checkpoint/fallible callback may inject cancellation
                    # without cancelling the owning task. Keep durable work
                    # owned in the one-request case instead of requiring an
                    # incidental second initiator to re-elect.
                except Exception:
                    logger.exception(
                        "Deferred SELF restart leader failed before commit; retrying %s",
                        request.request_id,
                    )

                meta = self._read_leader_meta()
                if meta and meta.get("committed") is True:
                    raise RuntimeError(
                        "deferred restart signal failed after actuation commit"
                    )
                retryable = self._owned_requests.get(request.session_key)
                if retryable is None or retryable.state not in {"armed", "claimed"}:
                    retryable = next(
                        (
                            candidate
                            for candidate in self.scan()
                            if candidate.session_key == request.session_key
                            and candidate.state in {"armed", "claimed"}
                        ),
                        None,
                    )
                if retryable is None:
                    raise LookupError(
                        "deferred restart request disappeared during retry: "
                        f"{request.request_id}"
                    )
                request = retryable
                await asyncio.sleep(retry_delay)
                retry_delay = min(1.0, retry_delay * 2.0)
                continue

            meta = self._read_leader_meta()
            leader_boot = meta.get("boot_id") if meta else None
            if (
                isinstance(leader_boot, str)
                and leader_boot
                and leader_boot != self.boot_id
            ):
                # Epoch ownership, never PID liveness, proves this latch stale.
                shutil.rmtree(self.leader_dir, ignore_errors=True)
                if self.leader_dir.exists():
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(1.0, retry_delay * 2.0)
                else:
                    retry_delay = 0.01
                continue
            commit_ts: float | None = None
            if meta and meta.get("committed") is True:
                raw_commit_ts = meta.get("commit_ts")
                if (
                    isinstance(raw_commit_ts, (int, float))
                    and not isinstance(raw_commit_ts, bool)
                    and math.isfinite(float(raw_commit_ts))
                    and float(raw_commit_ts) > 0.0
                ):
                    commit_ts = float(raw_commit_ts)
            if commit_ts is not None:
                if request.intent_ts <= commit_ts:
                    await _maybe_await(record_replay(request))
                    await _maybe_await(mark_self(request))
                    current = await asyncio.to_thread(
                        DeferredRestartRequest.load, request.path
                    )
                    await asyncio.to_thread(
                        self.transition, current, "coalesce_pending"
                    )
                    return "coalesced"
                return "pending_next_boot"

            # committed:false, missing, or torn metadata is never a coalescence
            # trigger. Stay armed and retry after the winner releases the latch.
            await asyncio.sleep(retry_delay)
            retry_delay = min(1.0, retry_delay * 2.0)

    async def _run_as_leader(
        self,
        request: DeferredRestartRequest,
        *,
        record_replay: Callable[[DeferredRestartRequest], Any],
        mark_self: Callable[[DeferredRestartRequest], Any],
        signal_restart: Callable[[], Any],
        checkpoint: Callable[[str, DeferredRestartRequest], Any] | None,
    ) -> str:
        committed = False
        current = request
        try:
            await asyncio.to_thread(
                self._publish_leader_meta, current, committed=False
            )
            if checkpoint:
                checkpoint("after_meta_publish", current)

            current = await asyncio.to_thread(self.transition, current, "claimed")
            if checkpoint:
                checkpoint("after_claim", current)

            await _maybe_await(record_replay(current))
            if checkpoint:
                checkpoint("after_replay_mark", current)

            await _maybe_await(mark_self(current))
            if checkpoint:
                checkpoint("after_self_mark", current)

            first_seen: dict[str, float] = {}
            while True:
                scanned = await asyncio.to_thread(self.scan)
                pending_delivery_ids = {
                    candidate.request_id
                    for candidate in [*self._owned_requests.values(), *scanned]
                    if candidate.boot_id == self.boot_id
                    and candidate.state in {"armed", "claimed"}
                } - self._delivery_ready
                now = time.monotonic()
                if all(
                    now - first_seen.setdefault(rid, now) >= PEER_DELIVERY_TIMEOUT_S
                    for rid in pending_delivery_ids
                ):
                    if pending_delivery_ids:
                        logger.warning(
                            "SELF restart proceeding without a delivery report from %s after %.0fs; "
                            "the next boot reconciles them",
                            sorted(pending_delivery_ids),
                            PEER_DELIVERY_TIMEOUT_S,
                        )
                    break
                await asyncio.sleep(PEER_DELIVERY_POLL_S)
            if checkpoint:
                checkpoint("after_peer_deliveries", current)

            if checkpoint:
                checkpoint("before_commit_publish", current)
            commit_ts = time.time()
            await asyncio.to_thread(
                self._publish_leader_meta,
                current,
                committed=True,
                commit_ts=commit_ts,
            )
            committed = True
            signal_restart()
            return "signaled"
        finally:
            if not committed:
                self._discard_leader_latch()


def _boot_gate_check() -> Callable[[DeferredRestartRequest], str | None]:
    """A check for one boot: None when the gate shows the owner's word was spent for a held request, else why not.

    It may neither stop nor hold up the boot: anything it raises means no receipt, all its calls share one budget, and
    after a call without a usable answer the gate is not asked again."""
    deadline, silent = time.monotonic() + BOOT_GATE_BUDGET_S, ""

    def why_not_spent(request: DeferredRestartRequest) -> str | None:
        nonlocal silent
        if not request.approval_record:
            return "it names no recorded word of the owner"
        if silent:
            return f"the restart gate was not asked again: {silent}"
        try:
            from tools.gateway_restart_tool import was_spent  # health: allow PLC0415 -- importing it registers a tool

            if was_spent(request.approval_record, request.request_id, timeout=deadline - time.monotonic()):
                return None
        except Exception as exc:
            logger.warning("The restart gate gave a boot no usable answer", exc_info=True)
            silent = f"the restart gate's answer could not be used ({type(exc).__name__}: {exc})"
            return silent
        return f"the restart gate shows no spend of {request.approval_record} for it"

    return why_not_spent


def reconcile_deferred_restarts_at_boot(
    hermes_home: Path,
    *,
    current_boot_id: str,
    boot_started_at: float,
    has_durable_mark: Callable[[DeferredRestartRequest], bool],
    record_replay: Callable[[DeferredRestartRequest], Any],
    mark_in_memory: Callable[[DeferredRestartRequest], Any],
    flush_sessions: Callable[[], Any],
    signal_restart: Callable[[], Any],
    checkpoint: Callable[[str, DeferredRestartRequest], Any] | None = None,
    session_exists: Callable[[DeferredRestartRequest], bool] | None = None,
) -> int:
    """Reconcile survivors before scheduling; never signal in a later boot."""
    del signal_restart  # Cross-boot authority is intentionally absent.
    coordinator = DeferredRestartCoordinator(hermes_home, boot_id=current_boot_id)
    reconciled, why_not_spent = 0, _boot_gate_check()
    for request in coordinator.scan():
        if request.state in {"consumed", "rejected"}:
            try:
                request.path.unlink()
            except FileNotFoundError:
                pass
            continue
        if request.state == "held":
            if why := why_not_spent(request):
                logger.warning("Dropping restart request %s of %s: the gateway went away before its approval was "
                               "settled, and %s", request.request_id, request.session_key, why)
                coordinator.withdraw_held(request)
                continue
            logger.warning("Restart request %s of %s was still marked held, but the owner's word was spent for it: "
                           "this boot is that restart", request.request_id, request.session_key)
            request = coordinator.approve_held(request)
        if boot_started_at < request.intent_ts:
            coordinator.reject(request, "boot start predates intent_ts")
            continue
        if session_exists is not None and not session_exists(request):
            coordinator.reject(request, "session does not exist")
            continue

        replay_result = record_replay(request)
        if inspect.isawaitable(replay_result):
            raise TypeError("boot reconciliation callbacks must be synchronous")

        if not has_durable_mark(request):
            mark_result = mark_in_memory(request)
            if inspect.isawaitable(mark_result):
                raise TypeError("boot reconciliation callbacks must be synchronous")
            if checkpoint:
                checkpoint("after_boot_mark_before_flush", request)
            flush_result = flush_sessions()
            if inspect.isawaitable(flush_result):
                raise TypeError("boot reconciliation callbacks must be synchronous")
            if checkpoint:
                checkpoint("after_boot_flush_before_consume", request)

        consumed = coordinator.transition(request, "consumed")
        if checkpoint:
            checkpoint("after_boot_consume_before_unlink", consumed)
        consumed.path.unlink(missing_ok=True)
        reconciled += 1

    # A leader latch belongs to one boot only. Remove stale/uncommitted state;
    # committed state is no longer needed after every request was reconciled.
    meta = coordinator._read_leader_meta()
    if coordinator.leader_dir.exists() and (
        not meta or meta.get("boot_id") != current_boot_id
    ):
        shutil.rmtree(coordinator.leader_dir, ignore_errors=True)
    return reconciled
