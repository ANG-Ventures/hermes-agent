"""Per-session turn lease — serializes the [load history -> run -> flush] region.

Busy guards are keyed by ROUTING KEY but the transcript is owned by SESSION_ID, and
``switch_session()`` makes key->id many-to-one (/resume from a second chat, CLI-continuity,
delegation pinning, topic tip-walks), so two keys could interleave flushes on one transcript
(``user;user`` wedge). The lease serializes per RESOLVED session_id: acquired right before the
transcript load, released in the dispatch layer's ``finally``; identity-checked release; a
timed-out waiter fails CLOSED (:class:`TurnLeaseTimeoutError`); only idle entries evict. Limits:
CLI-continuity processes are outside this lock; mid-turn rotation alias is closed by ``rebind``.
"""

import asyncio
import contextvars
import inspect
import logging
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Cap on tracked leases. Idle entries evict oldest-first; live leases never do, so a burst of
# distinct sessions may transiently exceed the cap rather than break serialization.
DEFAULT_MAX_LEASES = 512
# Fallback wait (seconds) when the caller passes no positive timeout (bridged via
# HERMES_TURN_LEASE_TIMEOUT — lease contention is not agent inactivity). Fail-closed but short:
# never pin a sequential platform updater for minutes.
DEFAULT_LEASE_WAIT = 5.0


def _holder_desc(holder: "Optional[TurnLeaseToken]") -> tuple:
    return (holder.owner_key, holder.generation) if holder else ("?", "?")

# Wait bound (seconds) for a waiter queued behind a STALE-generation holder —
# a turn whose run generation was already invalidated by /stop or /new but
# whose thread is still unwinding (parked in a tool call the cooperative
# interrupt has not reached yet). That holder is a zombie by construction: it
# will never produce user-visible output, so making the next message wait the
# full DEFAULT_LEASE_WAIT is pure dead time. A much shorter bound converts an
# invisible 30-minute stall into a prompt, actionable rejection.
DEFAULT_STALE_LEASE_WAIT = 90.0

# A stale-generation holder that keeps the lease longer than this emits ONE
# structured PHASE=stale_lease_holder line so the class is observable in
# gateway.log instead of silently eating the user's next turn.
STALE_HOLDER_LOG_AFTER = 60.0


def _holder_tool_name(holder: "TurnLeaseToken") -> Optional[str]:
    """Best-effort name of the tool the holder's turn is parked in.

    The dispatch layer may attach a zero-arg callable to the token
    (``tool_name_hint``) that reads the live agent's ``_current_tool``. Purely
    diagnostic: any failure yields ``None`` and the detector line says
    ``tool=unknown``.
    """
    hint = getattr(holder, "tool_name_hint", None)
    if hint is None:
        return None
    try:
        value = hint() if callable(hint) else hint
    except Exception:
        return None
    return str(value) if value else None


async def _invoke_stale_notice(callback: Callable[..., Any], **kwargs: Any) -> None:
    """Fire the stale-holder notice callback, sync or async, never raising.

    Delivering a user-visible notice must never be able to break lease
    acquisition — a failed notice degrades observability, not correctness.
    """
    try:
        result = callback(**kwargs)
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.debug("stale-lease notice callback failed", exc_info=True)


class TurnLeaseTimeoutError(TimeoutError):
    """Lease held for the full wait budget; fail-closed: caller must not enter the turn region."""

    def __init__(self, session_id: str, *, owner_key: str, generation: int, wait_seconds: float):
        self.session_id, self.owner_key = session_id, owner_key
        self.generation, self.wait_seconds = generation, wait_seconds
        super().__init__(f"turn lease wait timed out after {wait_seconds:.0f}s on session "
                         f"{session_id} for routing key {owner_key} (gen {generation})")


class TurnLeaseToken:
    """Held-lease handle from :meth:`SessionTurnLeaseRegistry.acquire`; ``released`` makes
    release idempotent."""

    __slots__ = (
        "_notify",
        "_owner_task",
        "_workers",
        "generation",
        "lease",
        "owner_key",
        "release_requested",
        "released",
        "session_id",
        "tool_name_hint",
    )

    def __init__(self, session_id: str, owner_key: str, generation: int, lease: "_SessionLease") -> None:
        self.session_id, self.owner_key, self.generation = session_id, owner_key, generation
        self.released = False
        # The concrete lease, so release resolves by identity even after a rotation re-aliases
        # ``session_id`` (both ids map to this same lease).
        self.lease = lease
        # Optional zero-arg callable set by the dispatch layer so the
        # PHASE=stale_lease_holder detector can name the tool this turn is
        # parked in. Diagnostic only; never read on any correctness path.
        self.tool_name_hint: Optional[Callable[[], Optional[str]]] = None
        # Optional: the asyncio task whose ``finally`` releases this token, set
        # by the dispatch layer (see the ``owner_task`` property). None = never
        # reclaimed (standalone use).
        self._owner_task: Optional[asyncio.Task[Any]] = None
        # Executor work items (concurrent.futures / asyncio futures) running
        # on this turn's behalf. A cancelled handler task does NOT stop them:
        # the agent thread keeps writing the transcript until it returns, so
        # the lease stays held until every one is done (FleetReview #1409).
        self._workers: list[Any] = []
        # Set by release_when_idle(): the owner asked to release but a worker
        # is still running; the release happens when the last one finishes.
        self.release_requested = False
        # Registry callback (thread-safe) re-checking this holder when its
        # owner task or a worker finishes. Bound by the registry on acquire.
        self._notify: Optional[Callable[[], None]] = None

    @property
    def owner_task(self) -> Optional["asyncio.Task[Any]"]:
        return self._owner_task

    @owner_task.setter
    def owner_task(self, task: Optional["asyncio.Task[Any]"]) -> None:
        """Bind the task whose ``finally`` releases this token.

        Once that task is done() and no worker is running, nothing can release
        the token any more (e.g. a CancelledError landing on an await in the
        finally, 2026-09-27), so the registry frees it back to the lock's FIFO
        queue the moment the task finishes.
        """
        self._owner_task = task
        if task is not None:
            task.add_done_callback(self._fire_notify)

    def add_worker(self, future: Any) -> None:
        """Track an executor work item that belongs to this turn."""
        if self.released or future is None:
            return
        self._workers = [f for f in self._workers if not f.done()]
        self._workers.append(future)
        future.add_done_callback(self._fire_notify)

    def pending_workers(self) -> list[Any]:
        """Work items still running on this turn's behalf."""
        self._workers = [f for f in self._workers if not f.done()]
        return list(self._workers)

    def _fire_notify(self, *_args: Any) -> None:
        notify = self._notify
        if notify is not None:
            try:
                notify()
            except Exception:
                logger.debug("turn lease holder notify failed", exc_info=True)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (f"TurnLeaseToken(session_id={self.session_id!r}, owner_key={self.owner_key!r}, "
                f"generation={self.generation}, released={self.released})")


# The lease token of the turn running in the current asyncio context. Set once
# the lease is acquired; tasks the turn spawns (the agent's executor task)
# inherit it, so turn-pool work items can attach themselves to the token.
_CURRENT_TOKEN: "contextvars.ContextVar[Optional[TurnLeaseToken]]" = (
    contextvars.ContextVar("turn_lease_current_token", default=None)
)


def bind_current_token(token: Optional[TurnLeaseToken]) -> None:
    """Mark ``token`` as the lease of the turn running in this context."""
    _CURRENT_TOKEN.set(token)


def current_token() -> Optional[TurnLeaseToken]:
    """The held lease token of the current turn, if any."""
    token = _CURRENT_TOKEN.get()
    if token is None or token.released:
        return None
    return token


class _SessionLease:
    __slots__ = (
        "acquired_at",
        "holder",
        "last_used",
        "lock",
        "pending_acquires",
        "stale_logged",
    )

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.holder: Optional[TurnLeaseToken] = None
        self.acquired_at = 0.0
        self.last_used = time.time()
        self.pending_acquires = 0
        # One-shot latch for the PHASE=stale_lease_holder detector line, so a
        # long zombie drain logs once rather than once per poll.
        self.stale_logged = False

    @property
    def idle(self) -> bool:
        """True when evictable: nobody holds or awaits it."""
        return self.holder is None and not self.lock.locked() and self.pending_acquires == 0


class SessionTurnLeaseRegistry:
    """Asyncio lease per resolved session_id. Process-local, single-event-loop by design (same
    visibility scope as the routing-key guards it extends); call only from the gateway loop."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_LEASES,
        *,
        is_generation_current: Optional[Callable[[str, int], bool]] = None,
        is_generation_invalidated: Optional[Callable[[str, int], bool]] = None,
        stale_wait: float = DEFAULT_STALE_LEASE_WAIT,
    ) -> None:
        self._leases: dict[str, _SessionLease] = {}
        self._max_entries = max(1, int(max_entries))
        # Predicates supplied by the gateway runner. ``is_generation_invalidated``
        # (``GatewayRunner._is_session_run_invalidated``) answers "was this
        # holder's (routing key, generation) explicitly INVALIDATED by /stop,
        # /new, reset or eviction?" — True means the holder is merely draining,
        # a ZOMBIE, not a live turn. It is the authoritative stale test.
        # ``is_generation_current`` is the pre-t_d659b247 predicate kept as the
        # fallback for embedders that supply only it: "not current" then reads
        # as stale, which conflates a holder SUPERSEDED by a later inbound's own
        # generation bump (a live turn still flushing) with a stopped one — the
        # 2026-10-24 incident. Both optional so the registry stays usable
        # standalone: with no predicate every holder is treated as live.
        self._is_generation_current = is_generation_current
        self._is_generation_invalidated = is_generation_invalidated
        self._stale_wait = (
            float(stale_wait) if stale_wait and stale_wait > 0
            else DEFAULT_STALE_LEASE_WAIT
        )

    def _get_or_create(self, session_id: str) -> _SessionLease:
        if (lease := self._leases.get(session_id)) is None:
            self._evict_idle()
            lease = self._leases[session_id] = _SessionLease()
        lease.last_used = time.time()
        return lease

    def _evict_idle(self) -> None:
        """Drop oldest idle entries to fit a new lease under the cap; never a held/contended one."""
        if (overflow := len(self._leases) - self._max_entries + 1) <= 0:
            return
        idle = sorted((sid for sid, l in self._leases.items() if l.idle),
                      key=lambda sid: self._leases[sid].last_used)
        for sid in idle[:overflow]:
            self._leases.pop(sid, None)

    def _holder_is_stale(self, holder: Optional[TurnLeaseToken]) -> bool:
        """True when ``holder``'s run generation was explicitly INVALIDATED.

        A stale holder is a turn whose generation was invalidated by /stop,
        /new, reset or eviction while its thread was still parked in a tool
        call — the zombie case. A holder merely SUPERSEDED by a later inbound's
        ``_begin_session_run_generation`` is NOT stale: it is a live turn (in
        the 2026-10-24 incident, one still persisting + delivering its reply)
        and the waiter is ordinary contention. With only the legacy
        ``is_generation_current`` predicate the two are indistinguishable and
        "not current" reads as stale (pre-fix semantics, kept for embedders).
        Fail-open: with no predicate, or if the predicate raises, treat the
        holder as LIVE so a predicate bug can never shorten the wait for a
        genuinely-running turn.
        """
        if holder is None:
            return False
        invalidated = self._is_generation_invalidated
        try:
            if invalidated is not None:
                return bool(invalidated(holder.owner_key, holder.generation))
            current = self._is_generation_current
            if current is None:
                return False
            return not bool(current(holder.owner_key, holder.generation))
        except Exception:
            logger.debug("turn lease currency predicate failed", exc_info=True)
            return False

    def is_holder(self, token: Optional[TurnLeaseToken]) -> bool:
        """True when ``token`` is the current holder of its session's lease."""
        return token is not None and token.lease.holder is token

    def _bind_notifier(self, token: TurnLeaseToken) -> None:
        """Let ``token`` wake the registry when its task or a worker ends.

        Worker callbacks fire on executor threads, so the re-check is always
        marshalled onto the event loop that acquired the lease.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _notify() -> None:
            try:
                loop.call_soon_threadsafe(self._check_holder, token)
            except RuntimeError:
                pass  # loop closed: nothing left to serialize

        token._notify = _notify

    def _check_holder(self, token: Optional[TurnLeaseToken]) -> bool:
        """Free ``token``'s lease once nothing can use or release it any more.

        Two cases, both only when no worker of the turn is still running:

        * the owner asked to release (``release_when_idle``) while a worker ran;
        * the owner task is done() without releasing (dead holder).

        The lock is RELEASED, never handed to a caller, so the next turn is the
        head of the lock's FIFO queue: a later message cannot overtake a turn
        that was already waiting (FleetReview #1409).
        """
        if token is None or token.released:
            return False
        lease = token.lease
        if lease.holder is not token:
            return False
        if token.pending_workers():
            return False
        if token.release_requested:
            return self.release(token)
        task = token.owner_task
        if task is None or not task.done():
            return False
        held = time.time() - lease.acquired_at if lease.acquired_at else -1.0
        logger.warning(
            "PHASE=turn_lease_reclaimed session=%s key=%s gen=%s held=%.0fs: "
            "the holder's task finished without releasing the turn lease; "
            "releasing it to the next queued turn",
            token.session_id,
            token.owner_key,
            token.generation,
            held,
        )
        return self.release(token)

    def release_when_idle(self, token: Optional[TurnLeaseToken]) -> bool:
        """Release ``token`` now, or as soon as its last worker finishes.

        A cancelled turn handler unwinds while its agent thread may still be
        running (and writing the transcript). Handing the lease to the next
        turn then would interleave two writers, so the release is deferred to
        the worker's completion. Returns True when released or deferred.
        """
        if token is None or token.released:
            return False
        pending = token.pending_workers()
        if not pending:
            return self.release(token)
        token.release_requested = True
        logger.info(
            "turn lease release deferred on session %s (key %s gen %s): %d "
            "agent worker(s) still running",
            token.session_id,
            token.owner_key,
            token.generation,
            len(pending),
        )
        # A worker may have finished between the checks above.
        self._check_holder(token)
        return True

    def _log_stale_holder(
        self,
        session_id: str,
        lease: _SessionLease,
        holder: TurnLeaseToken,
        held: float,
    ) -> None:
        """Emit the one-shot structured detector line for a zombie holder.

        Machine-greppable by design: the class was invisible in gateway.log
        for 16 minutes during the 2026-09-20 incident because the only signal
        was a WARNING whose text blamed alias routing keys.
        """
        if lease.stale_logged or held < STALE_HOLDER_LOG_AFTER:
            return
        lease.stale_logged = True
        logger.warning(
            "PHASE=stale_lease_holder session=%s key=%s gen=%s held=%.0fs tool=%s",
            session_id,
            holder.owner_key,
            holder.generation,
            held,
            _holder_tool_name(holder) or "unknown",
        )

    async def acquire(
        self,
        session_id: str,
        *,
        owner_key: str,
        generation: int,
        timeout: Optional[float] = None,
        on_stale_holder: Optional[Callable[..., Any]] = None,
    ) -> Optional[TurnLeaseToken]:
        """Acquire the turn lease for ``session_id``, waiting if held.

        Returns a held :class:`TurnLeaseToken`. Raises
        :class:`TurnLeaseTimeoutError` when the wait budget expires; the caller
        must reject rather than enter the serialized region. Returns ``None``
        for a falsy ``session_id``.

        Two kinds of contention are distinguished (#64934 / the 2026-09-20
        zombie-lease incident):

        * **Alias-key contention** — the holder's generation is still current,
          so a genuinely-live turn on a second routing key is running. Wait the
          full ``timeout``; this is the case the lease was built for.
        * **Stale holder** — the holder's generation was already invalidated
          (/stop, /new) and its thread is merely draining a tool call. The
          holder will never emit user-visible output, so waiting the full
          budget strands the user's next message in silence. Wait only
          ``stale_wait``, log the HONEST reason (same routing key, stopped
          generation, still draining — NOT two aliased keys), fire
          ``on_stale_holder`` so the dispatch layer can send an immediate
          user-visible "your message is queued" notice, and emit the
          ``PHASE=stale_lease_holder`` detector line once past
          ``STALE_HOLDER_LOG_AFTER``.
        """
        if not session_id:
            return None
        wait = float(timeout) if timeout and timeout > 0 else DEFAULT_LEASE_WAIT
        lease = self._get_or_create(session_id)

        # A holder that can no longer release is freed back to the lock's
        # queue; this caller then queues behind any turn already waiting.
        self._check_holder(lease.holder)

        token = TurnLeaseToken(session_id, owner_key, int(generation), lease=lease)
        if lease.lock.locked():
            holder = lease.holder
            held = time.time() - lease.acquired_at if lease.acquired_at else -1.0
            stale = self._holder_is_stale(holder)
            if stale and holder is not None:
                # Bound the wait to the stale budget — never EXTEND a caller's
                # own shorter timeout.
                wait = min(wait, self._stale_wait)
                logger.warning(
                    "turn lease held by a STALE turn on session %s: routing "
                    "key %s (gen %s) is waiting behind routing key %s "
                    "(gen %s, held %.0fs) whose generation was already "
                    "invalidated — that turn was stopped and is still "
                    "draining (tool=%s), so this is NOT alias-key "
                    "contention; waiting at most %.0fs before rejecting",
                    session_id,
                    owner_key,
                    generation,
                    holder.owner_key,
                    holder.generation,
                    held,
                    _holder_tool_name(holder) or "none",
                    wait,
                )
                self._log_stale_holder(session_id, lease, holder, held)
                if on_stale_holder is not None:
                    await _invoke_stale_notice(
                        on_stale_holder,
                        session_id=session_id,
                        owner_key=holder.owner_key,
                        generation=holder.generation,
                        held_seconds=held,
                        wait_seconds=wait,
                        tool_name=_holder_tool_name(holder),
                    )
            else:
                logger.warning(
                    "turn lease contention on session %s: routing key %s (gen %s) "
                    "waiting behind in-flight turn held by routing key %s (gen %s, "
                    "held %.0fs) — two routing keys are mapped to one session_id "
                    "(#64934); serializing this turn behind the previous turn's "
                    "flush",
                    session_id,
                    owner_key,
                    generation,
                    holder.owner_key if holder else "?",
                    holder.generation if holder else "?",
                    held,
                )

        # Lock.release() wakes a waiter while leaving the lock momentarily
        # unlocked. Track every in-progress acquire across that handoff so
        # eviction cannot orphan the old lock and create a second lock for the
        # same session. Count even apparently-uncontended acquires: wait_for()
        # may schedule them before the underlying lock coroutine runs.
        lease.pending_acquires += 1
        try:
            await asyncio.wait_for(lease.lock.acquire(), timeout=wait)
        except TimeoutError:
            logger.error(
                "turn lease wait timed out after %.0fs on session %s (waiter: routing key %s gen "
                "%s; holder: routing key %s gen %s) — failing closed: refusing to run this turn "
                "UNSERIALIZED against the still-held lease",
                wait, session_id, owner_key, generation, *_holder_desc(lease.holder))
            raise TurnLeaseTimeoutError(
                session_id, owner_key=owner_key, generation=generation, wait_seconds=wait) from None
        finally:
            lease.pending_acquires -= 1
        # Lock held and no await before holder publication, so the lease cannot become
        # evictable after the pending count is cleared.
        lease.holder = token
        lease.acquired_at = time.time()
        lease.last_used = lease.acquired_at
        self._bind_notifier(token)
        return token

    def rebind(self, token: Optional[TurnLeaseToken], new_session_id: str) -> bool:
        """Alias a HELD lease onto ``new_session_id`` after mid-turn rotation (compression) so the
        flush target stays serialized: the SAME ``_SessionLease`` is registered under the new id
        (old mapping idle-evicts later), only the holder may rebind, the token follows. A live
        lease on the new id: log loudly, keep the old id (fail-open)."""
        if (token is None or token.released or not new_session_id
                or new_session_id == token.session_id):
            return False
        lease = token.lease
        if lease.holder is not token:
            return False
        existing = self._leases.get(new_session_id)
        if existing is not None and existing is not lease and not existing.idle:
            logger.warning(
                "turn lease rebind blocked: session %s rotated to %s mid-turn (holder: routing key "
                "%s gen %s) but the target session's lease is already live (holder: routing key %s "
                "gen %s) — keeping the lease on the old id; transcript writes on %s may "
                "interleave (#64934 rotation-alias edge)",
                token.session_id, new_session_id, token.owner_key, token.generation,
                *_holder_desc(existing.holder), new_session_id)
            return False
        self._leases[new_session_id] = lease
        lease.last_used = time.time()
        token.session_id = new_session_id
        return True

    def release(self, token: Optional[TurnLeaseToken]) -> bool:
        """Release ``token``'s lease. Idempotent; True only when this exact token was the current
        holder (a re-release or a stale token whose slot went to a newer turn is a safe no-op)."""
        if token is None or token.released:
            return False
        token.released = True
        lease = token.lease
        if lease.holder is not token:
            logger.debug("turn lease release skipped on session %s: token (key %s gen %s) is not "
                         "the current holder", token.session_id, token.owner_key, token.generation)
            return False
        lease.holder = None
        lease.acquired_at = 0.0
        lease.last_used = time.time()
        # Re-arm the detector: a LATER zombie on this session must log again.
        lease.stale_logged = False
        if lease.lock.locked():
            lease.lock.release()
        return True
