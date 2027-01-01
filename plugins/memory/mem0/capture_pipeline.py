"""Capture pipeline orchestration for mem0 salient auto-capture (Track A-lite, A3 wiring).

Owns the queue + drain-worker lifecycle and the two guards the review demanded, so the change to
the plugin __init__ is minimal (compose, don't inline):
  - the DURABLE QUEUE (capture_queue.CaptureQueue) + the DRAIN WORKER (capture_drain.CaptureDrainWorker)
  - the SALIENCE GATE string + its VERSION (D-11 gate-version guard): capture PAUSES if the live gate
    version != the eval-certified version, so we never write through an uncertified gate
  - the CROSS-PROCESS bg-review INTERLOCK (D-7): a single resolver both the plugin and the bgr writer
    read at DECISION TIME, so both-ON is impossible across processes

sync_turn() becomes: if capture on AND gate certified -> enqueue (tiny, non-blocking) and let the
worker do the slow server-side extraction. Everything here is degrade-safe: any failure disables
capture (falls back to today's off state) rather than breaking a turn (INV-3).
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_ASSET_DIR = os.path.join(os.path.dirname(__file__), "assets")
_DEFAULT_QUEUE_PATH = "~/.hermes/state/mem0-capture/capture_queue.db"
# A queued conclude exists because the store just refused/timed out; the first drain waits this
# long instead of hammering a store that is down right now.
_CONCLUDE_FIRST_DRAIN_DELAY_S = 15.0
# At most one capped retention pass per pipeline per this many seconds.
_RETENTION_CHECK_S = 3600.0


def default_queue_path() -> str:
    return os.path.expanduser(_DEFAULT_QUEUE_PATH)

# The gate version that was actually CERTIFIED by the A0 eval (gpt-5.4-mini, P=0.97 LB 0.92, n=90).
# This is PINNED IN CODE on purpose (Greptile P1): the D-11 guard must compare the shipped asset
# against a fixed, human-reviewed value — not against the asset's own self-reported version, which
# would let any swapped-in gate self-certify. The <hash> segment is the sha256[:12] of the certified
# gate STRING, so editing capture_gate_v3.txt without re-running the eval + bumping this constant
# breaks certification and auto-capture fail-safes OFF.
PINNED_GATE_VERSION = "v3:a1f60b86c7d6"


def load_certified_gate() -> tuple[str, str]:
    """Return (gate_string, gate_version). Empty gate ('','') if assets missing -> capture stays off
    (fail-safe: no certified gate => don't auto-capture)."""
    gate_path = os.path.join(_ASSET_DIR, "capture_gate_v3.txt")
    ver_path = os.path.join(_ASSET_DIR, "gate_version.txt")
    try:
        gate = open(gate_path, encoding="utf-8-sig").read()
        raw = open(ver_path, encoding="utf-8-sig").read().strip()
        # gate_version.txt is "GATE_VERSION=v3:<hash>"
        version = raw.split("=", 1)[1] if "=" in raw else raw
        if gate.strip() and version:
            return gate, version
    except Exception as e:
        logger.warning("mem0 capture: certified gate assets not loadable (%s) — capture disabled", e)
    return "", ""


def gate_string_matches_version(gate: str, version: str) -> bool:
    """True iff the gate STRING actually hashes to the hash embedded in its version tag
    (v<n>:<sha256[:12]>). Prevents a hand-edited gate keeping a certified-looking version tag."""
    try:
        import hashlib
        want = version.split(":", 1)[1]
        got = hashlib.sha256(gate.encode("utf-8")).hexdigest()[:len(want)]
        return bool(want) and got == want
    except Exception:
        return False


def bgr_write_allowed(capture_is_on: bool) -> bool:
    """Cross-process interlock (D-7): the bg-review mem0 writer calls this at DECISION TIME (each
    write attempt). If foreground auto-capture is ON, the bgr writer must NOT also write (both-ON
    impossible). Read fresh each call so a live capture flip is honored without a restart."""
    return not capture_is_on


class CapturePipeline:
    def __init__(
        self,
        *,
        capture_on_fn: Callable[[], bool],       # reads the LIVE capture state each call
        add_fn: Callable[[List[Dict[str, str]], Dict[str, Any]], Any],
        recall_idem_fn: Callable[[str], int],
        scrub_fn: Callable[[List[str]], "tuple[List[str], List[dict]]"],
        forget_fn: Optional[Callable[[str], None]],
        get_written_fn: Optional[Callable[[str], List[Dict[str, Any]]]],
        write_filters: Dict[str, Any],
        breaker_open_fn: Optional[Callable[[], bool]] = None,
        alert_fn: Optional[Callable[[str], None]] = None,
        queue_path: Optional[str] = None,
        expected_gate_version: Optional[str] = None,  # None => the code-pinned PINNED_GATE_VERSION
        router: Optional[Any] = None,   # Arm-B capture router (Phase 2.5); None => flag OFF (no-op)
        conclude_add_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        conclude_exists_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
        target: str = "",   # the mem0 host this provider writes to; scopes the shared queue file
        retention: Optional[Dict[str, Any]] = None,  # mem0.json capture_retention; None => off
        drain_workers: Any = None,  # mem0.json capture_drain_workers; None => one row at a time
    ):
        try:
            from .capture_queue import CaptureQueue
            from .capture_drain import CaptureDrainWorker, worker_count
        except ImportError:  # flat import (unit tests run with PYTHONPATH=<dir>)
            from capture_queue import CaptureQueue
            from capture_drain import CaptureDrainWorker, worker_count

        self._capture_on = capture_on_fn
        self._alert = alert_fn or (lambda m: logger.warning("mem0 capture alert: %s", m))
        self._gate, self._gate_version = load_certified_gate()
        # D-11 gate-version guard (Greptile P1): compare the shipped asset against the CODE-PINNED
        # certified version (default), NOT the asset's own self-reported version — otherwise any
        # swapped-in gate self-certifies. Also verify the gate STRING actually hashes to the version
        # tag, so a hand-edited gate that kept a certified-looking tag is rejected.
        self._expected_version = expected_gate_version or PINNED_GATE_VERSION
        self._certified = (
            bool(self._gate)
            and self._gate_version == self._expected_version
            and gate_string_matches_version(self._gate, self._gate_version)
        )
        if not self._certified:
            self._alert(
                f"mem0 auto-capture DISABLED: gate version mismatch/absent "
                f"(live={self._gate_version!r} expected={self._expected_version!r})")
        qp = os.path.expanduser(queue_path) if queue_path else default_queue_path()
        self._queue = CaptureQueue(qp)
        self._target = target or ""
        self._stamp = {k: write_filters[k] for k in ("agent_id", "metadata") if k in write_filters}
        self._worker = CaptureDrainWorker(
            self._queue,
            add_fn=add_fn,
            recall_idem_fn=recall_idem_fn,
            scrub_fn=scrub_fn,
            forget_fn=forget_fn,
            get_written_fn=get_written_fn,
            gate=self._gate,
            write_filters=write_filters,
            breaker_open_fn=breaker_open_fn,
            alert_fn=self._alert,
            router=router,
            conclude_add_fn=conclude_add_fn,
            conclude_exists_fn=conclude_exists_fn,
            # Turn rows are auto-capture writes: only while capture is active (on + certified).
            # Conclude rows are deliberate writes the agent already made; they drain regardless.
            turn_rows_allowed=lambda: self.active,
            target=self._target,
            workers=worker_count(drain_workers),
        )
        self._concludes = conclude_add_fn is not None and conclude_exists_fn is not None
        self._started = False
        self._lock = threading.Lock()
        # Retention of done turn rows (capture_retention.py), default OFF. Checked when the worker
        # starts, at most once per _RETENTION_CHECK_S per pipeline, always on its own daemon
        # thread, deleting at most max_rows_per_run rows. Only rows of this pipeline's (non-empty)
        # target are deleted; a profile with no target runs no retention.
        self._retention = None
        try:
            try:
                from .capture_retention import resolve_policy
            except ImportError:
                from capture_retention import resolve_policy
            pol = resolve_policy(retention)
            if pol and not (self._target or "").strip():
                logger.warning("mem0 capture retention: this profile has no mem0 host (target), "
                               "so it owns no rows to prune; retention off")
                pol = None
            self._retention = pol
        except Exception as e:
            logger.warning("mem0 capture retention: policy unreadable (retention off): %s", e)
        self._retention_checked_at = 0.0
        self._retention_thread: Optional[threading.Thread] = None
        # Startup drain path (Greptile P1): if this process inherited pending/expired rows from a
        # prior lifetime AND capture is active, start the worker+reaper NOW — don't wait for a new
        # turn to arrive (an idle agent would otherwise never drain durable rows).
        self.maybe_start_pending()

    def maybe_start_pending(self) -> None:
        """Start the drain+reaper worker if capture is active and there is un-drained work already in
        the durable queue. Safe to call any time; no-op if already started, inactive, or empty."""
        try:
            kinds = None if self.active else (("conclude",) if self._concludes else ())
            if kinds == ():
                return
            counts = self._queue.counts(kinds=kinds, target=self._target)
            if (counts.get("pending", 0) + counts.get("inflight", 0)) > 0:
                self.start()
        except Exception as e:
            logger.warning("mem0 capture: startup-drain check failed (non-fatal): %s", e)

    @property
    def active(self) -> bool:
        """Capture is active only if it's on AND the gate is certified (D-11)."""
        return self._certified and self._capture_on()

    def start(self) -> None:
        with self._lock:
            if not (self._certified or self._concludes):
                return
            self._worker.start()
            first_start = not self._started
            self._started = True
            if first_start:
                logger.info("mem0 capture pipeline started (gate %s, queue depth %s)",
                            self._gate_version, self._queue.counts())
        self._maybe_retention()

    def _maybe_retention(self, now: Optional[float] = None) -> Optional[threading.Thread]:
        """Start one retention check in the background if the policy is on. Never raises.
        The calling (turn) thread does no I/O here: an in-memory throttle, then a daemon thread
        that runs the capped delete pass."""
        pol = self._retention
        if not pol:
            return None
        try:
            import time as _time
            now = _time.time() if now is None else now
            if now - self._retention_checked_at < _RETENTION_CHECK_S:
                return None
            self._retention_checked_at = now
            if self._retention_thread is not None and self._retention_thread.is_alive():
                return None
            db_path, target = self._queue.db_path, self._target

            def _run():
                try:
                    try:
                        from .capture_retention import run_retention
                    except ImportError:
                        from capture_retention import run_retention
                    s = run_retention(db_path, keep_days=pol["keep_days"], target=target,
                                      max_rows=pol["max_rows"])
                    logger.info("mem0 capture retention: %s", {k: s.get(k) for k in (
                        "selected", "deleted", "more")})
                except Exception as e:
                    logger.warning("mem0 capture retention run failed: %s", e)

            t = threading.Thread(target=_run, name="mem0-capture-retention", daemon=True)
            self._retention_thread = t
            t.start()
            return t
        except Exception as e:
            logger.warning("mem0 capture retention check failed (non-fatal): %s", e)
            return None

    def stop(self) -> None:
        with self._lock:
            if self._started:
                self._worker.stop()
                self._started = False

    def enqueue_turn(self, user_content: str, assistant_content: str, *,
                     session_id: str = "", turn_ordinal: int = 0,
                     provenance: Optional[Dict[str, Any]] = None, attribution: str = "") -> bool:
        """The ONLY synchronous step (INV-3): a tiny durable INSERT. Returns True if enqueued.
        Degrade-safe: any failure is swallowed (never breaks the turn).

        provenance: the source_* metadata the drain stamps on every fact this turn yields
        (capture_provenance switch). None (switch off) leaves the payload byte-identical.
        attribution: the first line of the stored text (attribute_turns switch), "" likewise."""
        if not self.active:
            return False
        try:
            try:
                from .capture_queue import idem_key
                from .capture_router import active_home, active_profile_name
            except ImportError:
                from capture_queue import idem_key
                from capture_router import active_home, active_profile_name
            key = idem_key(session_id, turn_ordinal, user_content, assistant_content,
                           host=self._target)
            # Stamp the originating profile and home HERE, on the turn thread: the drain thread does
            # not inherit the per-request home ContextVar, so it cannot resolve them later. The
            # home (not the label) is what the experience lane reads its config from.
            payload = {"user": user_content, "assistant": assistant_content,
                       "session_id": session_id, "profile": active_profile_name(),
                       "home": active_home(), "stamp": self._stamp}
            if provenance:
                payload["provenance"] = dict(provenance)
            if attribution:
                payload["attribution"] = attribution
            enq = self._queue.enqueue(key, payload, target=self._target)
            # Start/restart the worker after every active enqueue. The worker
            # retires itself when the durable queue becomes empty; start() is
            # idempotent while it is still accepting work.
            self.start()
            return enq
        except Exception as e:
            logger.warning("mem0 capture enqueue failed (turn not captured, not broken): %s", e)
            return False

    def enqueue_conclude(self, key: str, payload: Dict[str, Any]) -> bool:
        """Durably queue a foreground memory_conclude the store could not take. Unlike enqueue_turn
        this RAISES on failure: the caller must report the original error rather than claim the
        fact was queued. Returns True if a new row was written (False = already queued)."""
        if not self._concludes:
            raise RuntimeError("conclude queue not wired")
        try:
            from .capture_queue import KIND_CONCLUDE
        except ImportError:
            from capture_queue import KIND_CONCLUDE
        enq = self._queue.enqueue(key, payload, kind=KIND_CONCLUDE,
                                  delay_s=_CONCLUDE_FIRST_DRAIN_DELAY_S, target=self._target)
        self.start()
        return enq

    def stats(self) -> Dict[str, Any]:
        out = {"certified": self._certified, "gate_version": self._gate_version,
               "queue": self._queue.counts()}
        out.update(self._worker.stats)
        return out
