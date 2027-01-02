"""Startup sequence, resume/restore and handoff methods for GatewayRunner.

Split out of ``gateway/run.py``; bound onto ``GatewayRunner`` via the MRO.
``gateway.run`` internals are imported lazily inside method bodies (import cycle),
so ``patch("gateway.run.X")`` keeps intercepting them at call time.
"""

from __future__ import annotations

import asyncio
import dataclasses
import faulthandler
import logging
import os
import signal
import time
from contextlib import nullcontext, suppress
from contextvars import copy_context
from pathlib import Path
from agent.i18n import t
from gateway import kanban_wake_window, owner_reach, owner_receipts
from gateway.config import Platform
from gateway.delivery import looks_like_telegram_private_chat_id, prime_revived_egress
from gateway.drain_notice import drop_unwanted_notices, hand_over, restart_notices_off, stays_until_answered
from gateway.obligation_resend import chat_resends
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent, MessageType
from gateway.relay.obligation_replay import deliverable_targets
from gateway.session import SessionSource, build_session_key
from gateway.restart import (
    DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT, GATEWAY_FATAL_CONFIG_EXIT_CODE,
    is_foreign_startup_conflict, is_global_startup_conflict,
)
from gateway.run_shutdown import _log_suppressed, _send_error
from hermes_cli.conversations import ConversationStoreUnavailable
from hermes_cli.observability.shared_metrics_busy import note_running_chat_owner
from gateway.shutdown_watchdog import (
    DEFAULT_HEARTBEAT_INTERVAL_S, loop_heartbeat_forever,
)
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional, Tuple

if TYPE_CHECKING:
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.status_report.reporter import StatusReporter

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")
# What adapters' ``get_chat_info`` reports for a chat every member reads (a handoff home that is no DM).
_HANDOFF_SHARED_CHAT_TYPES = frozenset({"group", "channel", "forum", "room", "supergroup", "thread"})


def recover_left_core_in(home: Path, *, hydrate_secrets: bool = True) -> list[str]:
    """Install the catalog plugin of every feature that left core (Home Assistant) *home* uses, and every
    catalog platform plugin whose credentials *home* has (:mod:`hermes_cli.catalog_platforms`), in *home*'s
    runtime scope (its config, secrets and allow_lazy_installs); once per process per home and settings
    fingerprint. Returns the installed plugin names. Blocking: call it off the event loop."""
    from gateway.run import _profile_runtime_scope
    from hermes_cli.catalog_platforms import recover_in
    from hermes_cli.left_core_migration import defer_startup_notice, recover_at_startup
    with _profile_runtime_scope(Path(home), hydrate_secrets=hydrate_secrets):
        return recover_at_startup(gateway_start=True) + recover_in(Path(home), report=defer_startup_notice)


def recover_left_core_at_gateway_start() -> bool:
    """Left-core migration for the homes whose platform config the runner loads first: the launch
    home and the default root (the multiplex primary; a named launcher is then served as a
    secondary). Every secondary runs :func:`recover_left_core_in` before its plugins are discovered,
    so a platform plugin it gets starts its adapter in the same gateway start. True when a plugin
    that ships a gateway platform was installed: platform config loaded before it lacks the platform."""
    from hermes_cli.left_core_migration import LEFT_CORE, gateway_start_lock_budget
    from hermes_constants import get_default_hermes_root, get_hermes_home
    # The launch home too runs in its own scope: a multiplexing config load already armed fail-closed
    # secret reads, so an unscoped install read of its own .env raised. Its sources were hydrated at boot.
    launch = Path(get_hermes_home())
    with gateway_start_lock_budget():  # another installer holds the start back at most this long, in all
        installed = recover_left_core_in(launch, hydrate_secrets=False)
        root = Path(get_default_hermes_root())
        if root.resolve() != launch.resolve():
            installed += recover_left_core_in(root)
    moved = {feature.plugin for feature in LEFT_CORE if not feature.platform}
    return any(name not in moved for name in installed)  # every catalog platform install ships one



def _own_policy_envs(platform) -> Optional[tuple]:
    """``(dm_policy_env, group_policy_env, allow_all_env)`` for a platform that declares
    ``own_policy_env``, else None. The live entry wins; a bundled platform whose entry is absent
    (plugin disabled, safe mode) or lacks the field (a user plugin overriding it) falls back to the
    names its ``gateway_env.AUTHZ`` declares, so the startup refusal never weakens."""
    from gateway.platform_env import authz_field
    from gateway.platform_registry import platform_registry
    entry = platform_registry.get(platform.value)
    own = authz_field(platform.value, "own_policy_env", entry)
    if not own:
        return None
    return (*own, authz_field(platform.value, "allow_all_env", entry))


class GatewayStartupMixin:
    """Startup sequence, resume/restore and handoff methods for GatewayRunner."""

    _sdk_warmup_task: Optional[asyncio.Future] = None  # best-effort SDK warm-up, retained; the gate never awaits it

    if TYPE_CHECKING:
        config: GatewayConfig
        session_store: SessionStore

    @staticmethod
    def _log_agent_budget() -> None:
        """Report the ENFORCED per-turn budget: ``agent.max_turns`` is bridged into
        ``HERMES_MAX_ITERATIONS`` before this runs, so the env slot already carries the config value;
        resolve it the same way the turn loop does (``none``/``unlimited`` spellings included) instead of
        ``int()`` on the raw string with an invented ``500`` default (#116888)."""
        from hermes_cli.config import TURN_LIMIT_UNLIMITED, resolve_turn_limit
        limit = resolve_turn_limit(os.getenv("HERMES_MAX_ITERATIONS"))
        logger.info("Agent budget: max_iterations=%s (agent.max_turns from config.yaml, else the HERMES_MAX_ITERATIONS bridge)",
                    "unlimited" if limit == TURN_LIMIT_UNLIMITED else limit)

    # A configured platform failed non-retryably this boot and is parked: every "we are serving"
    # status stamp (startup, drain release, scale-to-zero wake) must say ``degraded``, not ``running``.
    _startup_parked_platforms: bool = False
    # A startup platform failure was a live foreign token/profile holder (exit 78 when nothing else runs).
    _startup_ownership_conflict: bool = False
    # A secondary-profile platform is queued to retry once the gateway runs: exiting 78 would strand it.
    _startup_secondary_retry_queued: bool = False

    def _serving_state(self) -> str:
        return "degraded" if self._startup_parked_platforms else "running"

    def _park_last_fatal_platform(self, adapter) -> bool:
        """Mid-run twin of the all-fatal startup case: the last platform failed non-retryably, so park it
        and stay up degraded for local clients and cron. Return False when the gateway must stop instead
        (retryable, or another gateway owns the token/profile)."""
        if adapter.fatal_error_retryable or is_global_startup_conflict(adapter.fatal_error_code):
            return False
        self._startup_parked_platforms = True
        # An active drain or shutdown owns the state; the drain release stamps _serving_state() itself.
        if not (self._external_drain_active or self._draining or not self._running):
            self._update_runtime_status(self._serving_state())
        logger.error(
            "%s is parked after a non-retryable error (fix it, then `hermes gateway restart`). The gateway "
            "is DEGRADED — it serves local clients and cron with no messaging platform. %s: %s",
            adapter.platform.value, adapter.fatal_error_code or "unknown",
            adapter.fatal_error_message or "unknown error",
        )
        return True

    async def _run_startup_resume_event(
        self, adapter: BasePlatformAdapter, event: MessageEvent, session_key: str,
        resume_reason: Optional[str] = None,
    ) -> None:
        """Dispatch one synthetic startup resume and wait for its agent turn (inbound stays queued
        until it finishes, else a user message can race it).

        The session is marked as running a boot-resume recovery turn (``_startup_resume_active``) so
        the busy-input path demotes ``interrupt`` to ``queue``: a user message seconds after a restart
        must not abort the recovery turn at iteration 1 (2026-07-10 live incident)."""
        from gateway.run import _AGENT_PENDING_SENTINEL, _auto_resume_max_attempts
        active = getattr(self, "_startup_resume_active", None)
        if active is None:
            active = self._startup_resume_active = set()
        active.add(session_key)
        dispatched_ok = False
        try:
            # Explain an UNCLEAN prior death BEFORE the resumed turn runs: the only surface left when no drain
            # ran (watchdog os._exit / SIGKILL). Best-effort; a cancelled send still needs the finally below.
            await self._maybe_notify_unclean_restart(adapter, event, session_key, resume_reason)
            from gateway.run_restored_delivery import startup_resume_superseded
            if startup_resume_superseded(self, event, session_key):  # the finally releases our slot
                # Whoever holds the slot now is no recovery turn: never leave it our protection marker.
                active.discard(session_key)
                getattr(self, "_startup_resume_modes", {}).pop(session_key, None)
                self._clear_pending_boot_resume(session_key)
                return
            prime_revived_egress(adapter, event)
            await adapter.handle_message(event)
            dispatched_ok = True
            # Capture the adapter task BEFORE any further await. Upstream's re-queue back-off
            # (#123229) tolerates exactly ONE self-bounce of the resume event off the pre-claim
            # sentinel; every extra event-loop turn spent here before the shield below lets the
            # drain bounce again and pushes the real recovery turn behind a 0.25s..1s back-off.
            session_tasks = getattr(adapter, "_session_tasks", {})
            task = session_tasks.get(session_key) if isinstance(session_tasks, dict) else None
            # Scheduling is not dispatch: cancelled wrappers cost no credit; charge only once the
            # adapter accepted the turn.
            if _auto_resume_max_attempts() > 0:
                try:
                    await asyncio.to_thread(
                        self._get_auto_resume_attempt_store().record_session_attempt, session_key,
                    )
                except Exception as exc:
                    logger.debug("Auto-resume attempt accounting failed for %s: %s", session_key, exc)
            if task is not None:
                await asyncio.shield(task)
        finally:
            # Marker ownership belongs to the TURN lifecycle (_release_running_agent_state clears it
            # at turn exit); the adapter task awaited above is NOT the agent turn, which can start
            # ~40ms after this finally runs. Discard here only when the slot is EMPTY.
            if self._running_agents.get(session_key) is None:
                active.discard(session_key)
                getattr(self, "_startup_resume_modes", {}).pop(session_key, None)
            # Release the pre-claimed slot (the resume event self-bounces off its own pre-claim and the
            # adapter's late-arrival drain re-dispatches it AFTER this). On a SUCCESSFUL dispatch the
            # protection marker must stay armed for that incoming recovery turn (AEGIS-RIG 2026-07-11);
            # on dispatch FAILURE nothing will ever run — clear everything.
            _pre_state = self._peek_session_state(session_key)
            _claim_ts = (event.metadata or {}).get("resume_claim_ts")
            if (_pre_state.turn.agent if _pre_state else None) is _AGENT_PENDING_SENTINEL and (
                _claim_ts is None or _pre_state.turn.started_ts == _claim_ts
            ):
                self._release_running_agent_state(
                    session_key, clear_startup_resume_protection=not dispatched_ok,
                )
                if not dispatched_ok:
                    active.discard(session_key)
                    getattr(self, "_startup_resume_modes", {}).pop(session_key, None)
                    self._clear_pending_boot_resume(session_key)

    def _queue_startup_restore_event(self, event: MessageEvent) -> None:
        queue = getattr(self, "_startup_restore_queue", None)
        if queue is None:
            queue = self._startup_restore_queue = []
        with suppress(Exception):
            event._hermes_startup_restore_queued_at = time.monotonic()
        queue.append(event)
        source = getattr(event, "source", None)
        with suppress(Exception):
            logger.info(
                "Queued inbound message during gateway startup restore: platform=%s chat=%s",
                source.platform.value if source and source.platform else "unknown",
                source.chat_id if source else "unknown",
            )
        # Acknowledge ONCE per chat so a queued message (esp. a slash command) does not look dead until
        # the gate releases; fire-and-forget, and a feedback nicety must never break queuing.
        try:
            if not restart_notices_off(self, source):  # else ``park_during_start`` tells what it cannot store
                self._maybe_ack_startup_restore_queue(source)
        except Exception as e:
            logger.debug("startup-restore ack scheduling failed: %s", e)

    async def _drain_startup_restore_queue(self) -> int:
        """Replay queued inbound without surrendering ownership on failure.

        Runs only after the global gate opens. The queue head is removed only after ``handle_message``
        accepts it: an unavailable adapter or a dispatch failure retains ownership and retries with
        backoff (warnings rate-limited to one per minute per event). Unrelated sessions may pass a
        blocked session, but FIFO within one session is preserved."""
        drained = 0
        queue = getattr(self, "_startup_restore_queue", None)
        if queue is None:
            return 0
        await drop_unwanted_notices(self, queue)
        retry_delay = 0.1
        last_warning_at: dict[int, float] = {}
        last_phase_warning_at: dict[int, float] = {}

        def _session_key(ev) -> Optional[str]:
            src = getattr(ev, "source", None)
            if src is None:
                return None
            try:
                return self._session_key_for_source(src)
            except ConversationStoreUnavailable:  # its chat all the same: the others go past it
                return repr((src.platform, src.chat_id, src.thread_id))
            except Exception:
                return None

        def _promote_other_session(blocked_event: MessageEvent) -> bool:
            blocked_key = _session_key(blocked_event)
            if blocked_key is None:
                return False
            # With restart notices off for any of them, one whose platform is up goes first: nobody was told to
            # wait, and two chats of a platform that is down would take turns at the head.
            quiet = any(restart_notices_off(self, e.source) for e in queue)
            for only_up in ((True, False) if quiet else (False,)):
                for index in range(1, len(queue)):
                    candidate_key = _session_key(queue[index])
                    if candidate_key is not None and candidate_key != blocked_key and not (
                            only_up and self._adapter_for_source(queue[index].source) is None):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                        queue.insert(0, queue.pop(index))
                        return True
            return False

        def _rate_limited_log(table: dict[int, float], ev, now: float):
            last = table.get(id(ev))
            emit = last is None or now - last >= 60.0
            if emit:
                table[id(ev)] = now
            return (logger.warning if emit else logger.debug), emit

        def _log_retry(reason: str, retry_event: MessageEvent, *, failed: bool) -> None:
            now = time.monotonic()
            log, emit = _rate_limited_log(last_warning_at, retry_event, now)
            queued_at = getattr(retry_event, "_hermes_startup_restore_queued_at", now)
            retry_source = getattr(retry_event, "source", None)
            log(
                "Startup-restore replay deferred: reason=%s platform=%s chat=%s queue_depth=%d age=%.1fs "
                "retry_in=%.1fs", reason,
                getattr(getattr(retry_source, "platform", None), "value", "unknown"),
                getattr(retry_source, "chat_id", "unknown"), len(queue), max(0.0, now - queued_at),
                retry_delay, exc_info=failed and emit,
            )

        while queue:
            event = queue[0]
            source = getattr(event, "source", None)
            # Fork: the queue also carries spooled restart follow-ups, restored rows with no live
            # transport provenance. ``_intake_adapter_for`` fails closed on those under multiplexing
            # (they would retry as "adapter unavailable" forever); ``_adapter_for_source`` tries the
            # receiving bot first and falls back to the unique (platform, profile) owner.
            adapter = self._adapter_for_source(source)
            if adapter is None:
                _log_retry("adapter unavailable", event, failed=False)
                _promote_other_session(event)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 5.0)
                continue
            # Mark the replay so _handle_message does not re-queue it (the gate is already open).
            with suppress(Exception):
                event._hermes_startup_restore_replay = True
            replay_started = time.monotonic()
            phase_log, _ = _rate_limited_log(last_phase_warning_at, event, replay_started)
            plat = getattr(getattr(source, "platform", None), "value", "unknown")
            chat = getattr(source, "chat_id", "unknown")
            phase_log("PHASE=startup_restore_replay_enter platform=%s chat=%s queue_remaining=%d", plat, chat, len(queue))
            try:
                await hand_over(self, adapter, event)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log_retry("dispatch raised before acceptance", event, failed=True)
                _promote_other_session(event)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 5.0)
                continue
            queue.pop(0)
            spool_path = getattr(event, "_hermes_restart_followup_path", None)
            if spool_path and not stays_until_answered(self, event):  # else it stays until it is answered
                from gateway.fork_ext.restart_followups import acknowledge_followup
                await asyncio.to_thread(acknowledge_followup, spool_path)
            last_warning_at.pop(id(event), None)
            last_phase_warning_at.pop(id(event), None)
            logger.warning(
                "PHASE=startup_restore_replay_exit platform=%s chat=%s elapsed=%.3fs",
                plat, chat, time.monotonic() - replay_started,
            )
            drained += 1
            retry_delay = 0.1
        return drained

    def _start_startup_warmup(self) -> None:
        """Kick off the boot turn-machinery warm-up so it overlaps the network-bound platform
        connects; ``_finish_startup_restore`` awaits it (bounded)."""
        from gateway.run import _startup_warmup_timeout_secs
        from gateway.platforms.resolved_path_cache import warm_media_denylist
        self._media_denylist_warmup_task = asyncio.ensure_future(warm_media_denylist())  # retained, never awaited
        self._startup_warmup_task = (
            asyncio.ensure_future(self._warm_turn_prerequisites()) if _startup_warmup_timeout_secs() > 0 else None)

    async def _run_boot_probe_in_launch_scope(self, fn):
        """Run a boot probe on the default executor, under the LAUNCH profile's scope when multiplexing (the
        ``_discover_gateway_mcp_tools`` shape): probes read profile-scoped secrets, which fail closed unscoped.
        ``copy_context`` carries the contextvars across the hop. A SystemExit (remote config) skips the probe."""
        loop = asyncio.get_running_loop()
        try:
            if getattr(self.config, "multiplex_profiles", False):
                from gateway.run import _async_profile_runtime_scope
                from hermes_constants import get_hermes_home
                try:
                    async with _async_profile_runtime_scope(get_hermes_home()):
                        return await loop.run_in_executor(None, copy_context().run, fn)
                except Exception:  # as load_gateway_config_for_runner: no scope, so the probe runs unscoped
                    logger.debug("multiplex launch-scope entry failed for boot probe %s; running unscoped",
                                 getattr(fn, "__name__", fn), exc_info=True)
            return await loop.run_in_executor(None, copy_context().run, fn)
        except SystemExit as exc:  # a warm-up must never end the event loop
            logger.warning("Boot probe %s skipped: config read exited (%s)", getattr(fn, "__name__", fn), exc)

    async def _warm_turn_prerequisites(self) -> None:
        """Initialize turn machinery on an executor thread before the gate opens. Never raises: a
        failed warm-up degrades to lazy init and must not block startup."""
        from gateway.run import _warm_turn_machinery_sync
        with _log_suppressed(
            logging.WARNING, "Turn-machinery warm-up failed; first inbound turn will initialize lazily",
            exc_info=True,
        ):
            t0 = time.monotonic()
            tool_count = await self._run_boot_probe_in_launch_scope(_warm_turn_machinery_sync)
            logger.info(
                "Turn machinery warmed in %.1fs (%d tool schema(s) materialized)",
                time.monotonic() - t0, tool_count or 0,
            )
        # Best effort, after the required probes and outside the inbound gate (nothing awaits it): the
        # OpenAI SDK import + platform headers the first chat's request would otherwise pay (~2 s cold).
        from agent.turn_preload import finish_boot_warmup
        self._sdk_warmup_task = asyncio.ensure_future(self._run_boot_probe_in_launch_scope(finish_boot_warmup))

    async def _await_startup_warmup(self) -> None:
        """Bounded wait for the boot warm-up. On timeout the gate opens anyway (availability outranks
        prompt completeness for a WEDGED init); the warm-up continues and a late failure is logged."""
        from gateway.run import _startup_warmup_timeout_secs
        task = getattr(self, "_startup_warmup_task", None)
        if task is None or task.done():
            return
        timeout = _startup_warmup_timeout_secs()
        if timeout <= 0:
            return
        await self._wait_bounded_or_release(
            {task}, timeout,
            "Turn-machinery warm-up still running after %.0fs; opening inbound gate anyway — the "
            "first turn may see lazily initialized machinery (#99373). Warm-up continues in the background.",
            "boot turn-machinery warm-up failed after gate release", level=logging.DEBUG,
        )

    async def _wait_bounded_or_release(
        self, tasks: set, timeout: float, warn_fmt: str, late_msg: str, *,
        level: int = logging.WARNING, track: bool = False,
    ) -> set:
        """``asyncio.wait`` (which, unlike wait_for/gather+timeout, does NOT cancel on timeout) with
        the gate-release warning + late-failure callback every boot gate uses. Returns ``done``.
        ``warn_fmt`` takes ``%.0fs`` (timeout) and optionally ``%d`` (pending count). A non-positive
        ``timeout`` opts out of the bound ("wait forever")."""
        if timeout <= 0:
            await asyncio.gather(*tasks, return_exceptions=True)
            return set(tasks)
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            args = (timeout, len(pending)) if warn_fmt.count("%") > 1 else (timeout,)
            await asyncio.to_thread(logger.warning, warn_fmt, *args)
            late = self._late_failure_callback(late_msg, level=level)
            for task in pending:
                task.add_done_callback(late)
                if track:
                    self._retain_background_task(task)
        return done

    async def _finish_startup_restore(self) -> None:
        """Wait (BOUNDED by ``_startup_restore_drain_timeout_secs``) for startup auto-resume, then
        release the gate and schedule the queued replay. On timeout the gate opens and resume turns
        finish in the background (NOT cancelled) — safe because ``_schedule_resume_pending_sessions``
        claims each ``_running_agents`` slot SYNCHRONOUSLY first, so drained inbound queues behind.
        The gate is released in ``finally`` and BEFORE queued replay (adapter hooks may block, and
        queued replay must never extend the fleet-wide outage); the replay itself runs on its own
        owner task so a blocked platform cannot pin startup. If the absolute watchdog already released
        the gate, it owns the replay — never race it."""
        from gateway.run import _startup_restore_drain_timeout_secs
        if not getattr(self, "_startup_restore_in_progress", False):
            self._startup_restore_tasks = []
            return
        timeout = _startup_restore_drain_timeout_secs()
        tasks = list(getattr(self, "_startup_restore_tasks", []) or [])
        logger.warning(
            "PHASE=startup_restore_finish_enter tasks=%d queued=%d timeout=%.3fs",
            len(tasks), len(getattr(self, "_startup_restore_queue", []) or []), timeout,
        )
        owns_gate = False
        try:
            if tasks:
                wait_started = time.monotonic()
                # Tasks outliving the gate get a late-failure callback (their done-callback only discards them).
                done = await self._wait_bounded_or_release(
                    set(tasks), timeout,
                    "Startup-restore gate released after %.0fs with %d boot auto-resume turn(s) "
                    "still running; draining inbound queue now (resume slots already claimed, so no "
                    "duplicate agents). Slow turn(s) continue in the background.",
                    "background startup auto-resume task failed after gate release", level=logging.DEBUG,
                )
                logger.warning(
                    "PHASE=startup_restore_wait_exit done=%d pending=%d elapsed=%.3fs",
                    len(done), len(tasks) - len(done), time.monotonic() - wait_started,
                )
                report = self._late_failure_callback("startup auto-resume task failed", level=logging.DEBUG)
                for task in done:
                    report(task)
            # Warm the turn machinery BEFORE the queue drains: inbound turns must not build skeleton prompts.
            await self._await_startup_warmup()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Startup-restore wait failed; releasing inbound gate", exc_info=True)
        finally:
            # The inbound gate must open no matter what raised above it: a stuck
            # _startup_restore_in_progress would queue every non-internal inbound forever
            # (run_inbound.py reads this flag first). See #116514.
            owns_gate = bool(getattr(self, "_startup_restore_in_progress", False))
            self._startup_restore_tasks = []
            if owns_gate:
                self._startup_restore_in_progress = False
                logger.warning(
                    "PHASE=startup_restore_gate_flip state=released caller=finish queued=%d",
                    len(getattr(self, "_startup_restore_queue", []) or []),
                )
                watchdog = getattr(self, "_startup_restore_watchdog_task", None)
                if watchdog is not None and watchdog is not asyncio.current_task():
                    watchdog.cancel()
        if owns_gate:
            self._schedule_startup_restore_queue_drain()

    @staticmethod
    def _log_background_resume_result(task: asyncio.Task) -> None:
        """Done-callback for a boot-resume turn that outlived the startup-restore gate: a late failure
        is logged instead of being swallowed once the task leaves ``_background_tasks``; cancellation
        (shutdown) is expected and not an error."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            from gateway import run as _run  # the facade logger is the seam fork tests patch
            _run.logger.log(
                logging.DEBUG, "background startup auto-resume task failed after gate release",
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    @staticmethod
    def _late_failure_callback(message: str, *, level: int = logging.WARNING):
        """Done-callback for boot-path tasks that outlive the startup-restore gate: surface a late
        failure otherwise swallowed once the task leaves ``_background_tasks``. Cancellation is
        expected (shutdown), not an error."""
        def _report(task: asyncio.Task) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.log(level, message, exc_info=(type(exc), exc, exc.__traceback__))
        return _report

    async def _await_startup_boot_sends(self, *, planned_restart_notification_pending: bool) -> None:
        """Run boot-path sends without letting them pin the inbound restore gate (one Telegram
        flood-control sleep must not freeze inbound on every platform): same bounded wait as the
        resume gate, sends finish in the background on timeout. The ledger claim + ``resume_pending``
        clear run INLINE before the send task exists — deferring it let a hung notification expire the
        gate with zero rows claimed, so answered turns were replayed AND redelivered.

        ``_send_restart_notification`` and ``_redeliver_pending_obligations`` used to be awaited inline
        *before* ``_finish_startup_restore`` released the gate. See #91969.
        """
        from gateway.run import _startup_restore_drain_timeout_secs
        claimed = await self._claim_pending_obligations()
        # Before the inbound gate can open, so that a new reply waits for its chat's older ones.
        self._queue_claimed_obligations(claimed)

        async def _boot_sends() -> None:
            await self._send_restart_notification()
            if planned_restart_notification_pending:
                await self._replay_pending_planned_restart_notification()
            await self._redeliver_claimed_obligations(claimed)

        boot_task = asyncio.create_task(_boot_sends())
        timeout = _startup_restore_drain_timeout_secs()
        if timeout <= 0:
            await boot_task  # unbounded: a failing send surfaces here (unlike the gate path)
            return
        await self._wait_bounded_or_release(
            {boot_task}, timeout,
            "Boot-path sends still running after %.0fs; releasing inbound gate so other platforms are not "
            "frozen. Restart notification / obligation redelivery continue in the background.",
            "background boot-path send failed after gate release: see traceback", track=True,
        )

    async def _clear_resume_pending_for_claimed_obligations(
        self, claimed: list, *, require_success: bool = False
    ) -> list:
        """Clear the resume flags of turns these replies answer (an earlier turn's reply leaves the cut
        turn to resume) and return rows safe to redeliver. Startup recovery is best-effort;
        runtime reconnect recovery (``require_success``) is stricter: if the session-store write
        fails the response must not be sent, or the turn could be resumed too."""
        from gateway.delivery_ledger import NOTICE_ID
        sendable = []
        for row in claimed:
            session_key = row.get("session_key") or ""
            if not session_key or str(row.get("obligation_id")).startswith(NOTICE_ID):
                sendable.append(row)
                continue
            try:
                await self.async_session_store.clear_resume_pending(
                    session_key, reply_created_at=row["created_at"])
            except Exception:
                logger.debug("clear_resume_pending failed for %s", session_key, exc_info=True)
                if require_success:
                    continue
            sendable.append(row)
        return sendable

    async def _claim_pending_obligations(self) -> list:
        """Claim recoverable delivery-ledger rows and clear their ``resume_pending`` flags (pure DB
        work, no sends). Must run INLINE BEFORE ``_schedule_resume_pending_sessions`` and the
        abandonable boot-send task: a turn whose answer is in the ledger must not re-run (re-pay)
        however long the sends take (#91969). A row an EARLIER turn of the session left keeps the
        flag: the turn the restart cut has no answer yet. Mid-send / rejected rows carry a visible
        recovered-reply marker (gateway/delivery_ledger.py). Flood-refused rows adopted inside their
        wait come back flagged ``adopted``: their flags are settled here too, and
        ``_redeliver_claimed_obligations`` leaves them to the timer. Returns the rows.
        """
        try:
            from gateway.delivery_ledger import ledger_enabled, sweep_recoverable
            if not await asyncio.to_thread(ledger_enabled):
                return []
            _deliverable_targets = deliverable_targets(self)
            claimed = await asyncio.to_thread(
                sweep_recoverable, None, spend=False,
                deliverable_platforms={platform for platform, _ in _deliverable_targets},
                deliverable_targets=_deliverable_targets,
            )
        except Exception:
            logger.debug("delivery ledger sweep failed", exc_info=True)
            return []
        if not claimed:
            return []
        # Before any send: the resume path must never re-run a turn whose answer is in the ledger (#91969).
        await self._clear_resume_pending_for_claimed_obligations(claimed)
        return claimed

    @staticmethod
    async def _release_runtime_claim_quiet(obligation_id, log_fmt: str, error: str = "send_path_degraded") -> None:
        """Release an unsent runtime delivery-ledger claim; log-only on failure. ``error`` is what the row
        goes back to ``failed`` with: the claim's own pre-claim error when the caller knows it, so a
        flood-refused row keeps its ``flood_control:<seconds>`` and stays on the flood timer's list (the
        release re-stamps ``updated_at``, so it waits the platform's figure once more); else
        ``send_path_degraded``."""
        from gateway.delivery_ledger import release_runtime_claim
        try:
            await asyncio.to_thread(release_runtime_claim, obligation_id, error)
        except Exception:
            logger.debug(log_fmt, obligation_id, exc_info=True)

    def _schedule_flood_redelivery(self, platform, *, profile: Optional[str] = None) -> None:
        """Wake one deadline-driven ledger worker per bot identity, never sleep in a send."""
        from gateway.delivery_ledger import flood_retry_delay, pending_retries
        target = platform if isinstance(platform, Platform) else Platform(str(platform))
        key = (target.value, profile or "default")
        pending = getattr(self, "_flood_redelivery_tasks", None)
        if pending is None:
            pending = self._flood_redelivery_tasks = {}
            self._flood_redelivery_wakes = {}
        wakes = self._flood_redelivery_wakes
        if key in pending:
            # Remember refusals arriving during a threaded SELECT or a send. An empty stale
            # snapshot cannot retire this worker until it has observed the wake.
            wakes[key].set()
            return
        wake = wakes[key] = asyncio.Event()

        async def _redeliver_after_wait():
            try:
                while getattr(self, "_running", False):
                    wake.clear()
                    waiting = await asyncio.to_thread(pending_retries)
                    deadlines = [r["not_before"] for r in waiting
                                 if (r["platform"], r["profile"]) == key]
                    if not deadlines:
                        if wake.is_set():
                            continue
                        return
                    delay = flood_retry_delay(min(deadlines) - time.time())
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=delay)
                        continue  # A shorter sibling may now be due first.
                    except TimeoutError:
                        pass
                    if getattr(self, "_running", False):
                        await self._redeliver_failed_obligations_for_platform(target, profile=profile)
            finally:
                pending.pop(key, None)
                wakes.pop(key, None)

        task = asyncio.create_task(_redeliver_after_wait(), name="flood-redelivery:{}:{}".format(*key))
        pending[key] = task
        # The gateway's ordinary shutdown drain must cancel sleeping timers too.
        background = getattr(self, "_background_tasks", None)
        if background is not None:
            self._track_task_in(background, task)

    async def _arm_flood_timers_for_waiting_rows(self) -> None:
        """Recover adopted, newly refused/rejected and unsent released rows without blocking the loop."""
        from gateway.delivery_ledger import pending_retries
        for row in await asyncio.to_thread(pending_retries):
            self._schedule_flood_redelivery(row["platform"], profile=row["profile"])

    async def _arm_flood_timers_quiet(self) -> None:
        with _log_suppressed(logging.DEBUG, "arming flood redelivery timers failed", exc_info=True):
            await self._arm_flood_timers_for_waiting_rows()

    def _queue_claimed_obligations(self, claimed: list) -> list:
        """Queue claimed rows in their chats (idempotent). An adopted row is not due: its timer sends it."""
        return chat_resends(self).add([row for row in claimed if not row.get("adopted")])

    async def _redeliver_claimed_obligations(self, claimed: list) -> int:
        """Redeliver final responses for claimed rows (network half of the split): runs inside the
        bounded boot-send task, so a flood-limited send can be abandoned by the restore gate without
        reopening the turn-replay window. Returns the redelivered count."""
        queued = self._queue_claimed_obligations(claimed)
        # Armed for an empty queue too: the boot sweep may have ADOPTED flood-refused rows that are not due yet.
        await self._arm_flood_timers_quiet()
        for bot in {owed.key[:2] for owed in queued}:
            chat_resends(self).fill(bot)
        return sum([await owed.settled for owed in queued])

    async def _redeliver_pending_obligations(self) -> int:
        """Claim + redeliver in one call. Stable shape for tests/external callers; the startup path
        calls the halves separately so the DB half runs inline before the abandonable send task."""
        return await self._redeliver_claimed_obligations(await self._claim_pending_obligations())

    async def _send_what_boot_could_not(self) -> None:
        """An adapter came up after boot's claim, which leaves the rows of an absent one alone: claim what earlier
        processes owe (and this start's notices) again. Queues the sends, does not wait for them."""
        bots = {owed.key[:2] for owed in self._queue_claimed_obligations(await self._claim_pending_obligations())}
        await self._arm_flood_timers_quiet()  # a row still inside its platform's wait was adopted: the timer sends it
        for bot in bots:
            chat_resends(self).fill(bot)

    async def _redeliver_failed_obligations_for_platform(
        self, platform: Platform, *, profile: Optional[str] = None, relay_adapter=None,
    ) -> int:
        """Replay what one adapter identity owes after reconnect: this process's transient failures, which the
        startup sweep cannot claim, and the replies a dead gateway left, which it skipped when this adapter was
        down at boot. Either would otherwise wait for the next restart. Best-effort. Returns how many replies it
        queued; it does not wait for their sends."""
        return await chat_resends(self).run_pass((platform.value, profile or "default"), lambda: (
            self._queue_failed_obligations(platform, profile, relay_adapter)))

    async def _queue_failed_obligations(self, platform: Platform, profile: Optional[str], relay_adapter) -> int:
        claim, owned = None, []
        try:
            try:
                from gateway.delivery_ledger import ledger_enabled, sweep_failed_for_runtime, sweep_recoverable
                if not await asyncio.to_thread(ledger_enabled):
                    return 0
                bot = platform.value, profile or "default"
                connected = {(p, owner) for p, owner in deliverable_targets(self) if (p, owner or "default") == bot}

                def sweep() -> list:
                    rows = sweep_failed_for_runtime(platform.value, profile=profile, spend=False,
                                                    relay_reconnected=relay_adapter is not None)
                    if connected:
                        try:
                            rows += sweep_recoverable(spend=False, deliverable_targets=connected)
                        except Exception:  # the rows above are claimed: they must still go out
                            logger.warning("the dead gateway's %s replies were not claimed", platform.value, exc_info=True)
                    return rows
                # Cancelling this task cannot stop the worker thread committing the claim: shield it so
                # a stop landing mid-claim still learns which rows it now owns.
                claim = asyncio.ensure_future(asyncio.to_thread(sweep))
                claimed = await asyncio.shield(claim)
            except Exception:
                logger.debug("runtime delivery ledger sweep failed after %s reconnect", platform.value, exc_info=True)
                return 0
            if not claimed:
                return 0
            # An adopted row (a dead gateway's, inside its flood wait) is not sent here: the timer armed below sends it.
            # Clear before any send so the reconnect path cannot both redeliver AND resume the same turn.
            sendable = await self._clear_resume_pending_for_claimed_obligations(claimed, require_success=True)
            sendable_ids = {row["obligation_id"] for row in sendable}
            for row in claimed:
                if row["obligation_id"] not in sendable_ids:
                    await self._release_runtime_claim_quiet(
                        row["obligation_id"], "failed to release runtime delivery claim %s",
                        error=row.get("last_error") or "send_path_degraded",
                    )
        except asyncio.CancelledError:
            # The gateway stops while this pass owns claims: later sweeps only claim 'failed', so release
            # every claim still 'attempting' (the guard skips released rows) in one thread hop that a
            # second cancel cannot cut short.
            from gateway.delivery_ledger import release_runtime_claim
            with suppress(Exception):
                owned = await claim if claim is not None else []
            await asyncio.to_thread(lambda: [release_runtime_claim(
                row["obligation_id"], row.get("last_error") or "send_path_degraded") for row in owned])
            raise
        queued = self._queue_claimed_obligations(sendable)
        chat_resends(self).fill(bot)
        await self._arm_flood_timers_quiet()  # rows this pass skipped as not yet due
        return len(queued)

    def _resume_pending_candidates(self, platform=None) -> Optional[list]:
        from gateway.run_restored_delivery import resume_pending_candidates
        return resume_pending_candidates(self, platform)

    def _resume_owner_authorized(self, session_key: str, source) -> bool:
        """Validate the session owner against the CURRENT allowlist: a session created before the
        allowlist existed (or whose owner was since removed) must not silently receive a full agent
        response just because it carries a resume marker."""
        try:
            if self._is_user_authorized_for_source(source):
                return True
            logger.warning(
                "Skipping auto-resume for %s: session owner is no "
                "longer authorized under the current allowlist", session_key,
            )
        except Exception as exc:
            logger.warning("Skipping auto-resume for %s: authorization check failed: %s", session_key, exc)
        return False

    def _boot_resume_skip_cause(self, entry, source) -> Optional[str]:
        """Why ``entry`` must NOT get an unprompted boot resume, or None to proceed.

        ``no_unfinished_work`` / ``user_stopped``: the persisted tail proves the previous turn already
        completed (the pre-drain ``resume_pending`` HEDGE survives a SIGKILL mid-drain), so the marker is
        CLEARED — a finished turn has nothing to preserve and the next real message continues the same
        transcript. Fails OPEN: an unread tail is absent from ``_boot_resume_has_work`` and resumes.

        ``attempt_cap`` / ``cap_unaccountable``: the per-SESSION budget that survives boots (a session
        re-amputated every boot shows a fresh tail and rowid to every per-turn gate; one dead Discord
        session replayed ~450k chars ten times on 2026-09-20). The marker is LEFT SET: by construction
        the session still has unfinished work, and ``resume_pending`` is the ONLY carrier of the user's
        recovery context (reason/kind/handoff + the reason-aware prompt on the next real message).
        An unaccountable store (unwritable) denies too, so the denial evaporates once the disk is fixed."""
        from gateway.run import _auto_resume_max_attempts
        if getattr(self, "_boot_resume_has_work", {}).get(entry.session_key, True) is False:
            cause = "user_stopped" if getattr(entry, "user_stopped_at", None) is not None else "no_unfinished_work"
            logger.warning(
                "PHASE=boot_resume_skipped key=%s reason=%s platform=%s kind=%s cause=%s",
                entry.session_key, getattr(entry, "resume_reason", None),
                getattr(getattr(source, "platform", None), "value", None), getattr(entry, "resume_kind", None), cause,
            )
            try:
                self.session_store.clear_resume_pending(entry.session_key)
            except Exception as exc:
                logger.debug("clear_resume_pending after boot-resume skip failed for %s: %s", entry.session_key, exc)
            return cause
        max_attempts = _auto_resume_max_attempts()
        if max_attempts <= 0:
            return None
        attempt_count: Optional[int] = 0
        try:
            allowed, attempt_count = self._get_auto_resume_attempt_store().session_resume_verdict(
                entry.session_key, max_attempts)
        except Exception as exc:
            logger.debug("Auto-resume attempt cap check failed for %s: %s", entry.session_key, exc)
            allowed, attempt_count = False, None
        if allowed:
            return None
        cause = "attempt_cap" if attempt_count is not None else "cap_unaccountable"
        logger.warning(
            "PHASE=boot_resume_skipped key=%s reason=%s platform=%s kind=%s cause=%s attempts=%s max=%s",
            entry.session_key, getattr(entry, "resume_reason", None),
            getattr(getattr(source, "platform", None), "value", None), getattr(entry, "resume_kind", None),
            cause, attempt_count if attempt_count is not None else "unknown", max_attempts,
        )
        return cause

    def _boot_resume_disposition(self, entry, requested_mode: str) -> tuple:
        """Schedule-time disposition of one synthetic resume: ``(mode, fallback_reason, pending_attempt,
        tail_override_reason, always_credit_spent)``. SELF auto-resumes without the SIBLING checkpoint credit; a SIBLING
        turn auto-continues only when its persisted tail was classified eligible (``always`` overrides a tail veto) and
        its assistant rowid has credit left (``turn_resume_limit``), consumed by the caller AFTER scheduling succeeds."""
        from gateway.auto_resume import turn_credit_spent_reason, turn_resume_limit
        from gateway.run import _RESUME_UNATTENDED_MODES
        mode, fallback, pending, tail_override = "prompt", None, None, None
        if requested_mode not in _RESUME_UNATTENDED_MODES:
            return mode, fallback, pending, tail_override, False
        if getattr(entry, "resume_kind", None) == "self":
            return "auto", None, None, None, False
        assessment = getattr(self, "_auto_resume_decisions", {}).get(entry.session_key)
        if assessment is None:
            return mode, "the persisted tail was not classified at schedule time", None, None, False
        if not assessment.auto_eligible and not (requested_mode == "always" and assessment.turn_rowid is not None):
            return mode, assessment.reason or "the persisted tail was ambiguous", None, None, False
        if not assessment.auto_eligible:
            tail_override = assessment.reason or "the persisted tail was ambiguous"
        elif assessment.turn_rowid is None:
            return mode, "the interrupted turn had no stable assistant rowid", None, None, False
        attempts = self._get_auto_resume_attempt_store()
        credit = (entry.session_key, assessment.turn_rowid, turn_resume_limit(requested_mode))
        if attempts.has_attempt(*credit):
            spent = requested_mode == "always" and attempts.credit_spent(*credit)
            return mode, turn_credit_spent_reason(credit[-1]), None, None, spent
        return "auto", None, (attempts, credit), tail_override, False

    def _get_startup_resume_pool(self):
        """Lazily built pool pacing boot resumes. Default UNBOUNDED (Ace ruling 2026-09-23): every
        restart-interrupted session resumes at once; a positive ``gateway.startup_resume_concurrency``
        is an explicit operator throttle."""
        pool = getattr(self, "_startup_resume_pool", None)
        if pool is None:
            from gateway.turn_admission import StartupResumePool
            concurrency = getattr(self.config, "startup_resume_concurrency", None)
            if concurrency is not None and (type(concurrency) is not int or concurrency <= 0):
                logger.warning("Invalid gateway.startup_resume_concurrency value %r; using unbounded", concurrency)
                concurrency = None
            pool = self._startup_resume_pool = StartupResumePool(concurrency)
        return pool

    def _schedule_resume_pending_sessions(self, platform=None, *, candidates=None, started=None) -> int:
        """Auto-continue fresh restart-interrupted sessions: synthesize an empty-text turn (the
        ``_is_resume_pending`` injection path owns the wording). Sessions whose adapter is offline stay
        ``resume_pending`` for the reconnect watcher, which re-calls this scoped to that ``platform``;
        sessions with a running agent are skipped so none is resumed twice. *candidates* / *started*: the
        deferred pass over an already-selected list, collecting the resume tasks it starts."""
        if candidates is None and (candidates := self._resume_pending_candidates(platform)) is None:
            return 0
        from gateway.run import (
            _AGENT_PENDING_SENTINEL, _RESUME_UNATTENDED_MODES, _auto_continue_freshness_window,
            _resume_interrupted_turns_mode,
        )
        from gateway.run_restored_delivery import resumable, resume_interruption_token
        window = _auto_continue_freshness_window()
        # One claim per interruption per process: resume_pending outlives a failed resume, so each
        # adapter reconnect would otherwise replay it. A new interruption moves the marker.
        claims = self.__dict__.setdefault("_resume_interruption_claims", {})
        ready = [
            (e, r) for e in candidates
            if claims.get(e.session_key) != resume_interruption_token(e)
            and (r := resumable(self, e, window, recheck=started is not None))
        ]
        # Cold/reloading owner allowlists of resumable entries: those wait off the loop, the rest go now (#152902).
        if started is None and (homes := self._unready_authorization_homes(r[0] for _, r in ready)):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            cold = [e for e, r in ready if self._authorization_home_for_source(r[0]) in homes]  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            ready = [(e, r) for e, r in ready if self._authorization_home_for_source(r[0]) not in homes]  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            task = self._retain_background_task(asyncio.create_task(self._resume_candidates_when_prepared(homes, cold)))  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            if getattr(self, "_startup_restore_in_progress", False):  # the restore gate waits for it and its turns
                self._startup_restore_tasks = [*(getattr(self, "_startup_restore_tasks", None) or []), task]
        scheduled = skipped = 0
        requested_mode = _resume_interrupted_turns_mode()
        startup_modes = getattr(self, "_startup_resume_modes", None)
        if startup_modes is None:
            startup_modes = self._startup_resume_modes = {}
        for entry, (source, adapter) in ready:
            if not self._resume_owner_authorized(entry.session_key, source):
                continue
            if self._boot_resume_skip_cause(entry, source) is not None:
                skipped += 1
                continue
            resume_mode, fallback_reason, pending_attempt, tail_override, credit_spent = (
                self._boot_resume_disposition(entry, requested_mode))
            startup_modes[entry.session_key] = {
                "mode": resume_mode, "reason": fallback_reason, "always_credit_spent": credit_spent}
            # Claim the slot *before* spawning so an inbound message arriving before the task's first
            # await queues instead of building a duplicate AIAgent.
            token = resume_interruption_token(entry)
            claim_ts = time.time()
            _resume_state = self._session_state(entry.session_key)
            claims[entry.session_key] = token
            _resume_state.turn.agent = _AGENT_PENDING_SENTINEL
            _resume_state.turn.started_ts = claim_ts
            self._resumed_this_boot.add(entry.session_key)
            note_running_chat_owner(self, entry.session_key, source)  # this loop runs in the launch scope
            self._persist_active_agents()
            # Empty-text internal event: the _is_resume_pending branch prepends the reason-aware note.
            event = MessageEvent(
                text="", message_type=MessageType.TEXT, source=source, internal=True, wake_kind="restart", metadata={
                    "resume_interruption": token, "resume_session_id": entry.session_id, "resume_claim_ts": claim_ts})
            resume_reason = getattr(entry, "resume_reason", None)
            task = self._get_startup_resume_pool().submit(
                self._run_startup_resume_event, adapter, event, entry.session_key, resume_reason,
            )
            # Shutdown must tell a resume whose turn NEVER STARTED (cancel + re-mark) from one that is
            # running (drain normally): the create_task -> turn-body gap reached ~590s on 2026-09-20.
            self._register_pending_boot_resume(entry.session_key, resume_reason, task)
            if pending_attempt is not None and not pending_attempt[0].consume(*pending_attempt[1]):
                resume_mode, fallback_reason = "prompt", "the durable auto-resume attempt could not be recorded"
                startup_modes[entry.session_key] = {"mode": resume_mode, "reason": fallback_reason}
            # Restart-continuity audit breadcrumb (WARNING so it survives a raised log threshold);
            # fail-open: a broken log sink must not abort the resume.
            try:
                from gateway.auto_resume import resume_kind_for_reason
                kind = getattr(entry, "resume_kind", None) or resume_kind_for_reason(resume_reason)
                plat = getattr(getattr(source, "platform", None), "value", None)
                if resume_mode == "auto":
                    logger.warning(
                        "PHASE=boot_resume_scheduled key=%s reason=%s platform=%s kind=%s mode=auto%s",
                        entry.session_key, resume_reason, plat, kind,
                        f" tail_override={tail_override}" if tail_override else "",
                    )
                elif requested_mode in _RESUME_UNATTENDED_MODES:
                    logger.warning(
                        "PHASE=boot_resume_scheduled key=%s reason=%s platform=%s kind=%s mode=prompt "
                        "fallback_reason=%s", entry.session_key, resume_reason, plat, kind,
                        fallback_reason or "unspecified",
                    )
                else:
                    logger.warning(
                        "PHASE=boot_resume_scheduled key=%s reason=%s platform=%s kind=%s",
                        entry.session_key, resume_reason, plat, kind,
                    )
            except Exception:
                pass
            self._retain_background_task(task)
            if getattr(self, "_startup_restore_in_progress", False):
                tasks = getattr(self, "_startup_restore_tasks", None)
                if tasks is None:
                    tasks = self._startup_restore_tasks = []
                tasks.append(task)
            if started is not None:
                started.append(task)
            scheduled += 1
        pool = getattr(self, "_startup_resume_pool", None)
        if scheduled and pool is not None and pool.pending:
            logger.warning("PHASE=boot_resume_throttled pending=%s concurrency=%s", len(pool.pending), pool.concurrency)
        if skipped:
            logger.info("Skipped auto-resume for %d session(s) with no unfinished work or over the per-session cap", skipped)
        if scheduled:
            logger.info("Scheduled auto-resume for %d restart-interrupted session(s)", scheduled)
        return scheduled

    def _startup_should_abort(self) -> bool:
        from gateway.run_common import startup_should_abort
        return startup_should_abort(self)

    async def _startup_teardown_adapter(self, adapter, platform) -> None:
        """Cancel an adapter's background tasks (best-effort) then disconnect it."""
        with _log_suppressed(logging.DEBUG, "✗ %s background-task cancel error: %s", platform.value):
            await adapter.cancel_background_tasks()
        await self._safe_adapter_disconnect(adapter, platform)

    def _startup_retry_entry(self, platform, adapter, platform_config, *, queued: bool = True) -> dict:
        """``_failed_platforms`` entry for a platform that failed at startup (first retry in 30s)."""
        return self._reconnect_queue_entry(platform, adapter, platform_config, attempts=1, delay=30, queued=queued)

    async def _abort_startup_if_shutdown_requested(
        self, adapter: Optional[BasePlatformAdapter] = None, platform: Optional[Platform] = None
    ) -> bool:
        """Clean up and exit startup when restart/shutdown begins mid-startup."""
        if not self._startup_should_abort():
            return False
        if adapter is not None and platform is not None:
            await self._startup_teardown_adapter(adapter, platform)
        from gateway.run_common import abort_startup_if_shutdown_requested
        return await abort_startup_if_shutdown_requested(self, check=False)

    def _start_loop_liveness_guards(self, loop: asyncio.AbstractEventLoop) -> None:
        from gateway.run_startup_liveness import start_loop_liveness_guards
        start_loop_liveness_guards(self, loop)

    def _stop_loop_liveness_guards(self) -> None:
        from gateway.run_startup_liveness import stop_loop_liveness_guards
        stop_loop_liveness_guards(self)

    async def _consume_clean_shutdown_marker(self, marker_path, keep: Iterable[str] = ()) -> int:
        """Discard orphan turn markers before consuming a clean-exit receipt. Raises (fail closed):
        continuing with the old receipt would let a later unclean exit masquerade as clean."""
        discarded = await self.async_session_store.discard_active_turn_markers(keep)
        marker_path.unlink()
        return discarded

    async def _recover_unclean_sessions(self) -> tuple[int, int]:
        """Recover only the turns the dead process left marked: one whose reply is already in the
        transcript is owed delivery, not a new answer; any other resumes once. An unmarked session
        finished its turn (the marker is held until the reply is ledgered), so nothing re-runs it —
        the old 120 s recency sweep re-answered every recently active chat. Returns (resumed,
        ledgered)."""
        from gateway.session_lifecycle import crash_turn_max_age
        resumed = ledgered = 0
        max_age = crash_turn_max_age()
        with _log_suppressed(logging.WARNING, "Crash-left reply recovery on startup failed: %s"):
            ledgered = await self._ledger_crash_left_replies(max_age)
        with _log_suppressed(logging.WARNING, "Crash-left strike counting on startup failed: %s"):
            from gateway.stuck_loop_counts import count_crash_left_turns
            await count_crash_left_turns(self, max_age)
        with _log_suppressed(logging.WARNING, "Exact active-turn recovery on startup failed: %s"):
            resumed = await self.async_session_store.recover_interrupted_turns(max_age_seconds=max_age)
        with _log_suppressed(logging.WARNING, "Interrupted progress accounting failed: %s"):
            from gateway.stuck_loop_counts import credit_interrupted_progress
            await credit_interrupted_progress(self)
        return resumed, ledgered

    async def _ledger_crash_left_replies(self, max_age_seconds: int, failed: Optional[set[str]] = None) -> int:
        """Settle every marked turn whose final reply was persisted and clear its marker, so
        auto-resume does not regenerate it: a reply live delivery would have suppressed is owed
        nothing, any other goes to the delivery ledger for the boot sweep. Without the ledger a
        presentable reply stays marked and resumes. *failed* takes the token of each turn this raised on, and the
        others go on; without it the first one ends it."""
        from gateway.delivery_ledger import ledger_enabled
        ledger_on = await asyncio.to_thread(ledger_enabled)
        cutoff = time.time() - max_age_seconds  # older markers are cleared, never acted on
        store = self.session_store
        if store is None:
            return 0
        await asyncio.to_thread(store._ensure_loaded)
        with store._lock:
            marked = [
                (e.session_key, e.session_id, e.active_turn_token, e.active_turn_started_at, e.origin,
                 e.transport_profile)
                for e in store._entries.values()
                if e.active_turn_token and e.active_turn_started_at and e.origin
                # The person's /stop owes nothing for the turn it ended; a turn begun after it is owed its reply, and
                # a breaker's suspension drops no stored reply.
                and not (e.user_stopped_at and e.user_stopped_at.timestamp() >= e.active_turn_started_at.timestamp())
            ]
        ledgered = 0
        for key, session_id, token, started_at, origin, profile in marked:
            started = started_at.timestamp()  # aware UTC marker; a pre-upgrade naive one reads as local
            if started < cutoff:
                continue
            try:
                ledgered += await self._ledger_crash_left_reply(
                    key, session_id, token, started, origin, profile, ledger_on=ledger_on)
            except Exception:
                if failed is None:
                    raise
                failed.add(token)
                logger.warning("Stored reply of %s is not owed yet; the next start tries again", key, exc_info=True)
        return ledgered

    async def _ledger_crash_left_reply(self, key, session_id, token, started, origin, profile, *, ledger_on: bool) -> bool:
        """One marked turn of ``_ledger_crash_left_replies``. True: its reply is owed now."""
        from gateway.delivery_ledger import compute_obligation_id, record_crash_left_reply
        decision = await self.async_session_store.get_session_metadata(key, "room_silence_decision", {})
        # Raw rows, not the replay-repaired transcript: the repair prunes a tool call left
        # unanswered by the kill, so narration written just before it would read as a final
        # reply, get ledgered, and the boot claim would clear the resume the turn needs.
        text = await asyncio.to_thread(self._crash_left_reply, await self.async_session_store.load_transcript_rows(session_id),
                                       started, origin, silence_decision=decision, active_token=token)
        if text is None or (text and not ledger_on):
            return False  # no final reply to deliver: the turn resumes
        if text:
            await asyncio.to_thread(
                record_crash_left_reply, obligation_id=compute_obligation_id(key, f"crash:{token}", text),
                session_key=key, platform=str(getattr(origin.platform, "value", origin.platform)),
                chat_id=origin.chat_id, thread_id=origin.thread_id, content=text, since=started, adapter_profile=profile,
                routing_metadata={k: getattr(origin, k) for k in ("scope_id", "user_id", "profile")})  # a relay needs them
        return bool(await self.async_session_store.clear_turn_active(key, token) and text)

    def _crash_left_reply(
        self, history: list, started: float, origin, *, silence_decision=None, active_token=None,
    ) -> Optional[str]:
        """What a crash-left turn owes, judged as live delivery would have: ``None`` when it never
        persisted a final reply after *started*; ``""`` when nothing would have been presented (a
        silence marker on a machinery turn or on a turn the adapter reported as not addressed to the
        bot, a muted diagnostic wake); else the text to send, with any other bare silence marker
        replaced by the same notice the live path sends."""
        from gateway.platforms.base import _strip_media_directives
        from gateway.response_filters import (
            is_intentional_silence_response, is_machinery_display_kind, silence_allowed,
            strip_trailing_silence_marker,
        )
        from gateway.run import _is_interrupt_close_tail, _sanitize_gateway_final_response
        from gateway.run_turn import _unexpected_silence_reply
        from gateway.warning_notifications import diagnostic_turn_muted
        from hermes_cli.timefmt import coerce_epoch
        from session_rules.turns import is_interim_draft, is_interrupted_fragment as _interrupted_fragment
        visible = [m for m in history if m.get("role") not in ("session_meta", "system")]
        last = visible[-1] if visible else {}
        if (last.get("role") != "assistant" or last.get("tool_calls") or not isinstance(last.get("content"), str)
                or is_interim_draft(last) or _interrupted_fragment(last) or (coerce_epoch(last.get("timestamp")) or 0) < started):
            return None  # an interrupted fragment (handle_api_interrupt) or a draft is never delivered as the answer
        # The interrupt-close row ("Operation interrupted.", or the partial text the kill caught) is
        # the placeholder the shutdown wrote to keep the transcript valid, not a reply the turn
        # produced: the live path discards it as noise (run_turn: "Operation interrupted." is noise).
        # Ledgering it would mail the placeholder as a recovered reply AND settle the marker, so the
        # interrupted turn never resumes.
        if _is_interrupt_close_tail(visible):
            return None
        prompt = next((m for m in reversed(visible) if m.get("role") == "user"), {})
        if is_machinery_display_kind(prompt.get("display_kind")):
            try:  # the owning profile's display policy, as the adapter reads it at delivery
                scope = self._media_delivery_scope_for_source(origin)
            except Exception:
                logger.debug("Crash-left reply: no routed scope for %s", origin.chat_id, exc_info=True)
                scope = nullcontext()
            with scope:
                if diagnostic_turn_muted(prompt.get("display_metadata"), origin.platform, source=origin):
                    return ""
        if is_intentional_silence_response(last["content"]):
            decision = silence_decision or {}
            proven_silent = (active_token is not None and decision.get("token") == active_token
                             and decision.get("timestamp") == last.get("timestamp")
                             and decision.get("silent") is True)
            silent_ok = silence_allowed(
                prompt.get("display_kind"), (prompt.get("display_metadata") or {}).get("reply_expected"),
                allow_silence=proven_silent, agent_result={})
            return "" if silent_ok else _unexpected_silence_reply()
        reply = strip_trailing_silence_marker(last["content"])
        return _strip_media_directives(_sanitize_gateway_final_response(origin.platform, reply)).strip() or None

    @staticmethod
    def _start_hosted_room_worker_sync():
        """Start the local Group Chat worker without importing the dashboard."""
        import tui_gateway.server
        from tui_gateway import methods_groups
        service = methods_groups.get_hosted_room_service()
        if service is None:
            service = methods_groups.start_hosted_room_service()
        if service is None:
            raise RuntimeError("Group Chat worker has no bound session backend")
        status = service.runtime.status()
        if not status.get("running") or status.get("stopping"):
            raise RuntimeError("Group Chat worker did not start")
        return service

    async def _ensure_hosted_room_worker(self):
        if getattr(self, 'session_authority', None) is not None:
            from gateway.session_hosted_service import ensure_hosted_service
            return await ensure_hosted_service(self)
        return await asyncio.to_thread(self._start_hosted_room_worker_sync)

    async def _hosted_room_worker_watcher(self, interval: float = 1.0) -> None:
        """Keep the room worker alive for the messaging gateway lifetime."""
        while self._running:
            await self._ensure_hosted_room_worker()
            await asyncio.sleep(interval)

    async def _stop_hosted_room_worker(self, timeout: float = 5.0) -> bool:
        """Pause room execution durably without interrupting accepted turns."""
        if getattr(self, 'session_authority', None) is not None:
            from gateway.session_hosted_service import stop_hosted_service
            return await stop_hosted_service(self, timeout=timeout)
        from tui_gateway import methods_groups
        return await asyncio.to_thread(methods_groups.stop_hosted_room_service, timeout=timeout)

    def _start_loop_heartbeat_task(self) -> None:
        """Start the loop-liveness heartbeat task (idempotent, best-effort). An asyncio task so a
        frozen loop stops refreshing ``state/gateway.heartbeat``; cancelled with the others in stop().

        See #66892.
        """
        with _log_suppressed(logging.DEBUG, "Failed to start gateway loop heartbeat", exc_info=True):
            _existing_hb = getattr(self, "_loop_heartbeat_task", None)
            if _existing_hb is not None and not _existing_hb.done():
                return
            task = self._loop_heartbeat_task = asyncio.create_task(
                loop_heartbeat_forever(
                    interval_s=DEFAULT_HEARTBEAT_INTERVAL_S,
                    start_time=getattr(self, "_gateway_started_at", 0.0),
                )
            )
            # PERMANENT watcher tag so the scale-to-zero idle check doesn't count it as busy forever.
            task._hermes_supervised_watcher = True  # type: ignore[attr-defined]
            _bg = getattr(self, "_background_tasks", None)
            if _bg is not None:
                self._track_task_in(_bg, task)

    def _start_running_agents_reaper(self) -> None:
        task = asyncio.create_task(self._reap_dead_running_agents_loop())
        # PERMANENT watcher tag: untagged, it reads as live work and an auto-started gateway never idles out.
        task._hermes_supervised_watcher = True  # type: ignore[attr-defined]
        self._retain_background_task(task)

    def _open_faulthandler_log(self):
        """Open (append) ``<log_dir>/gateway_faulthandler.log``, creating the directory."""
        from gateway.run import get_hermes_home
        log_dir = getattr(self.config, "log_dir", None) or os.path.join(str(get_hermes_home()), "logs")
        os.makedirs(log_dir, exist_ok=True)
        return open(os.path.join(log_dir, "gateway_faulthandler.log"), "a", encoding="utf-8")  # windows-footgun: ok (append log writer, not a read)

    def _start_install_faulthandler(self) -> None:
        """Enable faulthandler (stderr or a log file) plus the SIGUSR2 stack-dump hook."""
        # sys.stderr may be None (Windows VBS / pythonw / detached service): fall back to a log file.
        try:
            # Enable faulthandler for stack dumps on freezes/crashes (#70344). Falls back to a log file when
            # sys.stderr is None (Windows VBS / pythonw / detached service) — otherwise the gateway would
            # die here and take every adapter offline. See #71671.
            faulthandler.enable()
        except (RuntimeError, ValueError, OSError):
            with _log_suppressed(logging.DEBUG, "faulthandler.enable() unavailable", exc_info=True):
                faulthandler.enable(file=self._open_faulthandler_log(), all_threads=True)
        # SIGUSR2 stack dump to file for service managers that drop stderr; POSIX-only.
        # chain=False: SIGUSR2's default disposition is "terminate", so chaining to it
        # dumps the stacks and then kills the gateway the operator was trying to inspect.
        # all_threads=False: an all-threads dump reads frames that running threads free, and can segfault the
        # gateway (python/cpython#116008). The thread that takes the signal is normally the loop's, and is stopped.
        _sigusr2 = getattr(signal, "SIGUSR2", None)
        if _sigusr2 is not None and hasattr(faulthandler, "register"):
            with _log_suppressed(logging.DEBUG, "Could not set up faulthandler file logging", exc_info=True):
                faulthandler.register(_sigusr2, file=self._open_faulthandler_log(), all_threads=False, chain=False)

    async def _start_log_startup_environment(self) -> None:
        """Bind the gateway loop, disarm the startup watchdog, and log the startup environment."""
        try:
            self._gateway_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._gateway_loop = None
        if self._gateway_loop is not None:
            self._start_loop_liveness_guards(self._gateway_loop)
            # Loop live: the loop-liveness watchdog takes over from the startup watchdog. Disarm even
            # when loop guards are config-disabled; only inside this branch (no live loop = stay armed).
            with _log_suppressed(logging.DEBUG, "Startup watchdog disarm failed", exc_info=True):
                from hermes_startup_watchdog import disarm_startup_watchdog
                disarm_startup_watchdog()
        logger.info("Session storage: %s", self.config.sessions_dir)
        self._start_log_systemd_timing_alignment()
        self._start_log_retired_session_reset()
        self._log_agent_budget()
        # Warn prominently when redaction is opted out; the redactor snapshots its state at import time,
        # so this line is the source of truth for the process lifetime.
        with suppress(Exception):
            # Redaction status: ON by default (#17691).
            _redact_raw = os.getenv("HERMES_REDACT_SECRETS", "true")
            if _redact_raw.lower() in {"1", "true", "yes", "on"}:
                logger.info(
                    "Secret redaction: ENABLED (tool output, logs, and chat "
                    "responses are scrubbed before delivery)"
                )
            else:
                logger.warning(
                    "Secret redaction: DISABLED (HERMES_REDACT_SECRETS=%s). API keys and tokens may appear "
                    "verbatim in chat output, session JSONs, and logs. Set security.redact_secrets: true "
                    "in config.yaml to re-enable.", _redact_raw,
                )
        with suppress(Exception):
            from hermes_cli.profiles import get_active_profile_name
            _profile = get_active_profile_name()  # launch profile, pre-identity (boot log)
            if _profile and _profile != "default":
                logger.info("Active profile: %s", _profile)
        try:
            from gateway.status import write_runtime_status
            persisted = await asyncio.to_thread(
                write_runtime_status,
                gateway_state="starting",
                exit_reason=None,
                clear_profile_platforms=True,
                drop_stale_platforms=True,
                reload_existing=True,
                wait_timeout=2.0,
            )
            if not persisted:
                logger.warning("Timed out persisting initial gateway runtime status")
        except Exception:
            logger.debug("Initial gateway runtime-status write failed", exc_info=True)
        with _log_suppressed(logging.DEBUG, "gateway health OTLP export startup failed", exc_info=True):
            from hermes_cli.config import load_config
            from agent.monitoring.gateway_health_export import start_gateway_health_export
            self._gateway_health_export_runtime = start_gateway_health_export(load_config())
            if getattr(self._gateway_health_export_runtime, "enabled", False):
                logger.info("Gateway health OTLP export: enabled")
        # Supply-chain advisories: log only (never block startup or surface to users; only the operator can act).
        with _log_suppressed(logging.DEBUG, "security advisory check failed at gateway startup", exc_info=True):
            from hermes_cli.security_advisories import detect_compromised, gateway_log_message
            _adv_msg = gateway_log_message(detect_compromised())
            if _adv_msg:
                logger.warning("%s", _adv_msg)
                logger.warning("Run `hermes doctor` on the gateway host for full remediation steps.")

    def _start_log_retired_session_reset(self) -> None:
        """Warn per served profile whose config still declares an idle/daily ``session_reset``,
        unless the plugin that honours it is enabled. Never raises."""
        with _log_suppressed(logging.DEBUG, "retired session_reset check failed", exc_info=True):
            from gateway.config_loader import read_yaml_layers
            from hermes_cli.profiles import profiles_to_serve
            from hermes_cli.session_reset_retirement import format_notice, reset_plugin_enabled, retired_reset_policy
            hits = [(name, found) for name, home in profiles_to_serve(bool(self.config.multiplex_profiles))
                    if (found := retired_reset_policy(read_yaml_layers(home)))]
            if hits and not reset_plugin_enabled():
                for name, (path, mode) in hits:
                    logger.warning("Profile %s: %s", name, format_notice(path, mode))

    def _start_log_systemd_timing_alignment(self) -> None:
        """Warn when systemd's TimeoutStopSec does not cover the drain window (a unit file from before
        an upgrade may encode the old default, so SIGKILL hits mid-drain). Never raises."""
        with _log_suppressed(logging.DEBUG, "check_systemd_timing_alignment failed: %s"):
            from gateway.shutdown_forensics import check_systemd_timing_alignment
            _alignment = check_systemd_timing_alignment(
                self._restart_drain_timeout,
                getattr(self, "_cron_drain_timeout", DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT),
            )
            if _alignment is not None and _alignment.get("mismatch"):
                logger.warning(
                    "Stale systemd unit detected: %s has TimeoutStopSec=%.0fs but drain_timeout=%.0fs "
                    "cron_drain_timeout=%.0fs (expected >=%.0fs). systemd may SIGKILL the gateway "
                    "mid-drain. Run `hermes gateway install --force` to regenerate the unit, or shorten "
                    "agent.restart_drain_timeout / agent.cron_drain_timeout.",
                    _alignment.get("unit", "(unknown)"), _alignment["timeout_stop_sec"],
                    _alignment["drain_timeout"],
                    _alignment.get("cron_drain_timeout", DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT),
                    _alignment["expected_min"],
                )

    # Builtin platforms whose ``<P>_ALLOWED_USERS`` / ``<P>_ALLOW_ALL_USERS`` env vars count as an
    # allowlist / open-access opt-in; plugin platforms are appended at check time.
    _ALLOWLIST_ENV_PLATFORMS = (
        "TELEGRAM", "DISCORD", "WHATSAPP", "WHATSAPP_CLOUD", "SLACK", "SIGNAL", "EMAIL", "SMS",
        "MATTERMOST", "MATRIX",
        "BLUEBUBBLES",
    )
    _BUILTIN_ALLOWED_USERS_VARS = tuple(f"{p}_ALLOWED_USERS" for p in _ALLOWLIST_ENV_PLATFORMS) + (
        "SIGNAL_GROUP_ALLOWED_USERS", "TELEGRAM_GROUP_ALLOWED_USERS",
        "TELEGRAM_GROUP_ALLOWED_CHATS", "GATEWAY_ALLOWED_USERS",
    )
    _BUILTIN_ALLOW_ALL_VARS = tuple(f"{p}_ALLOW_ALL_USERS" for p in _ALLOWLIST_ENV_PLATFORMS)

    def _start_check_access_policy(self) -> bool:
        """Warn about missing allowlists; return True when startup must be refused."""
        from gateway.run import (
            _own_policy_open_startup_violation, _write_runtime_status_quiet
        )
        # Plugin platforms declare their own allowed_users_env / allow_all_env.
        allowed_vars = list(self._BUILTIN_ALLOWED_USERS_VARS)
        allow_all_vars = ["GATEWAY_ALLOW_ALL_USERS", *self._BUILTIN_ALLOW_ALL_VARS]
        with suppress(Exception):
            from gateway.platform_registry import platform_registry
            # Enabled plugin platforms were materialized by the config passes; an unconfigured
            # adapter's allowlist var cannot gate anything, so never import one just to read it.
            entries = [e for e in (*platform_registry.loaded_entries(), *filter(None, (
                platform_registry.get(p.value) for p, cfg in self.config.platforms.items() if cfg.enabled)))
                if e.source == "plugin"]
            allowed_vars += [e.allowed_users_env for e in entries if e.allowed_users_env]
            allow_all_vars += [e.allow_all_env for e in entries if e.allow_all_env]
        # An API-server/webhook/local-only gateway has no messaging sender to gate, so the
        # reminder would be unactionable monitoring noise (#115439).
        non_messaging = {Platform.LOCAL, Platform.API_SERVER, Platform.WEBHOOK}
        has_messaging = any(
            cfg.enabled and platform not in non_messaging for platform, cfg in self.config.platforms.items()
        )
        if has_messaging and not any(os.getenv(v) for v in allowed_vars) and not any(
            os.getenv(v, "").lower() in {"true", "1", "yes"} for v in allow_all_vars
        ):
            logger.warning(
                "No env user allowlists configured. Messaging platforms default to pairing/allowlist "
                "policies and will deny unknown senders unless you configure platform allowlists (e.g., "
                "TELEGRAM_ALLOWED_USERS=your_id) or explicitly opt in with GATEWAY_ALLOW_ALL_USERS=true "
                "plus dm_policy/group_policy: open on the platform."
            )
        reason = _own_policy_open_startup_violation(self.config)
        if reason:
            platform_value = reason.split(":", 1)[0]
            allow_all_env = (_own_policy_envs(Platform(platform_value)) or (None, None, None))[2]
            logger.error(
                "Refusing to start: %s has dm_policy/group_policy set to 'open' "
                "but neither GATEWAY_ALLOW_ALL_USERS nor %s is enabled.", platform_value,
                allow_all_env or "a platform allow-all flag",
            )
            _write_runtime_status_quiet(gateway_state="startup_failed", exit_reason=reason)
            self._request_clean_exit(reason)
            return True
        return False

    @staticmethod
    def _start_register_plugins_relay_hooks() -> None:
        """Plugin discovery, relay registration and shell-hook/webhook registration. Never raises."""
        # Discover plugins before shell hooks (plugin block decisions win ties). Explicit: the gateway
        # lazily imports run_agent, so model_tools' discover_plugins() side-effect may not have run.
        with _log_suppressed(logging.WARNING, "plugin discovery failed at gateway startup", exc_info=True):
            from hermes_cli.plugins import discover_plugins
            from hermes_cli.plugins_cmd_remove import sweep_pending_plugin_deletes
            sweep_pending_plugin_deletes()  # trees a previous life still held when they were uninstalled
            discover_plugins()
        # Relay entrypoints share the effective profile opt-out, including when a
        # deployment injects a URL. No URL or explicitly disabled -> no side effects.
        try:
            from gateway.relay import (
                register_relay_adapter, relay_url, self_provision_relay, send_relay_policy
            )
            # Relay self-provision sets GATEWAY_RELAY_* in os.environ BEFORE registration reads them.
            self_provision_relay()
            if register_relay_adapter():
                logger.info("relay adapter registered (connector at %s)", relay_url())
                # Declare the relevance policy to the connector so the SAME behavior governs relay delivery.
                send_relay_policy()
        except Exception:
            logger.warning("relay adapter registration failed at gateway startup", exc_info=True)
        GatewayStartupMixin._register_launch_profile_config_hooks()

    def _start_relay_provision_retry(self) -> None:
        """Keep provisioning in the background when the boot attempt left the relay without
        credentials; cancelled with ``_background_tasks`` at shutdown. Never raises."""
        try:
            from gateway.relay import relay_provision_pending, retry_self_provision
            if relay_provision_pending():
                self._retain_background_task(asyncio.create_task(
                    retry_self_provision(self._on_relay_provisioned), name="relay-provision-retry"))
        except Exception:
            logger.warning("relay self-provision retry could not start", exc_info=True)

    def _on_relay_provisioned(self) -> None:
        """Credentials arrived after boot: the reconnect watcher builds every relay adapter from
        the live env, so pull its queued retry forward instead of waiting out the backoff.
        ``retry_now`` keeps it forward if a pass that began without them is still dialing."""
        info = getattr(self, "_failed_platforms", {}).get(Platform.RELAY)
        if info is not None:
            info["next_retry"] = 0.0
            info["retry_now"] = True

    @staticmethod
    def _register_launch_profile_config_hooks() -> None:
        """The launch profile's ``hooks:`` block, registered under ITS runtime scope when multiplexing.

        Startup runs before any turn scope exists and ``get_secret`` fails closed outside a scope
        while multiplexing is on, so the launch profile needs the scope secondaries already get
        (``_start_secondary_profile_adapters``) or its ``secret_env`` targets cannot resolve.
        """
        from agent.secret_scope import is_multiplex_active
        if not is_multiplex_active():
            GatewayStartupMixin._register_config_hooks(
                "shell-hook/webhook registration failed at gateway startup", level=logging.WARNING)
            return
        from gateway.run import _profile_runtime_scope
        from hermes_constants import get_process_hermes_home
        with _profile_runtime_scope(get_process_hermes_home()):
            GatewayStartupMixin._register_config_hooks(
                "shell-hook/webhook registration failed at gateway startup", level=logging.WARNING)

    @staticmethod
    def _register_config_hooks(fail_fmt: str, *fail_args, level: int = logging.DEBUG) -> None:
        """Register declarative shell hooks + outbound webhooks from the CURRENT scope's config.

        The gateway never prompts (register_from_config defaults to ``interactive=False``), even
        when a hidden console makes stdin look like a TTY, so consent must come from the allowlist,
        --accept-hooks, HERMES_ACCEPT_HOOKS, or hooks_auto_accept: true; ``accept_hooks=False`` lets
        register_from_config resolve env + config.
        Never raises (logged at ``level``).
        """
        try:
            from hermes_cli.config import load_config
            from agent.shell_hooks import register_from_config
            from agent.outbound_webhooks import register_from_config as register_outbound_webhooks
            _hooks_cfg = load_config()
            register_from_config(_hooks_cfg, accept_hooks=False)
            register_outbound_webhooks(_hooks_cfg)
        except Exception:
            logger.log(level, fail_fmt, *fail_args, exc_info=True)

    def _recover_process_checkpoints(self, process_registry) -> int:
        return process_registry.recover_from_checkpoint() + self._recover_secondary_process_checkpoints(
            process_registry)

    def _recover_secondary_process_checkpoints(self, process_registry) -> int:
        """Replay every SERVED secondary profile's ``processes.json`` under its own scope.
        The launch profile's file was already read by ``recover_from_checkpoint`` above."""
        if not getattr(self.config, "multiplex_profiles", False):
            return 0
        from gateway.run import _multiplex_profile_homes, _profile_runtime_scope
        from hermes_constants import get_hermes_home
        launch_home = get_hermes_home().resolve()
        recovered = 0
        for profile_name, profile_home in _multiplex_profile_homes(self.config):
            if Path(profile_home).resolve() == launch_home:
                continue
            try:
                with _profile_runtime_scope(Path(profile_home)):
                    recovered += process_registry.recover_from_checkpoint()
            except Exception:
                logger.warning("Process checkpoint recovery for profile %r failed", profile_name, exc_info=True)
        return recovered

    async def _start_recover_previous_run(self) -> None:
        """Plugins, relay, hooks, then crash/clean-exit recovery of processes and sessions."""
        from gateway.run import _hermes_home
        self._start_register_plugins_relay_hooks()
        self._start_relay_provision_retry()
        # Plugins that load later (force re-discovery, install/enable nudge) re-wire live adapters (#87770).
        with _log_suppressed(logging.WARNING, "plugin re-wire subscription failed", exc_info=True):
            from hermes_cli.plugins import get_plugin_manager
            self._subscribe_plugin_rewire(get_plugin_manager())
        self.hooks.discover_and_load()
        # Recover background processes from checkpoint (crash recovery). ``_checkpoint_path`` is
        # scope-relative, so a served secondary's turn wrote ITS home's processes.json; recover each
        # served profile's file under its scope or those processes are never re-adopted. The pass
        # reads every profile's checkpoint and probes each PID, so it runs in a worker thread: on
        # the loop a slow disk held it past the liveness watchdog (#153063).
        with _log_suppressed(logging.WARNING, "Process checkpoint recovery: %s"):
            from terminal_backends.process_registry import process_registry
            recovered = await asyncio.to_thread(self._recover_process_checkpoints, process_registry)
            if recovered:
                logger.info("Recovered %s background process(es) from previous run", recovered)
        # The gateway owns delegation state: replay durable completions the previous
        # process never delivered. Explicit here, never at tools import (clients).
        with _log_suppressed(logging.WARNING, "Could not restore async delegation completions: %s"):
            from agent.subagents.background import relaunch_claim_pending, restore_undelivered_completions
            relaunch_claim_pending.set()   # cleared once the recovery below claimed them
            restore_undelivered_completions(process_registry.completion_queue)
        # Recover the turns the last process left marked (in flight, or reply not yet ledgered).
        # SKIP after a clean exit — the previous process already drained.
        _clean_marker = _hermes_home / ".clean_shutdown"
        if _clean_marker.exists():
            logger.info("Previous gateway exited cleanly — skipping session suspension")
            # A turn the stop cancelled can have stored its reply after the last adapter closed (rig: m019, t_fc476a64).
            failed: set[str] = set()
            swept = False
            with _log_suppressed(logging.WARNING, "Reply recovery after a clean stop failed: %s"):
                from gateway.session_lifecycle import crash_turn_max_age
                if owed := await self._ledger_crash_left_replies(crash_turn_max_age(), failed):
                    logger.info("The last stop left %d stored reply(ies) unsent; they are owed delivery", owed)
                swept = True
            try:
                if not swept:  # nobody looked: every marker stays for the next start
                    failed = {e.active_turn_token for e in await self.async_session_store.snapshot_entries()} - {None}
                discarded = await self._consume_clean_shutdown_marker(_clean_marker, failed)
            except Exception as exc:
                logger.error(
                    "Clean-start marker cleanup failed; refusing startup so the "
                    "clean-exit receipt cannot mask a later unclean exit: %s", exc,
                )
                raise RuntimeError("clean-start recovery cleanup failed") from exc
            if discarded:
                logger.info("Discarded %d orphan active-turn marker(s) after clean shutdown", discarded)
        else:
            resumed, ledgered = await self._recover_unclean_sessions()
            if resumed + ledgered:
                logger.info(
                    "Recovered %d interrupted turn(s) from previous run (%d to resume, %d reply(ies) "
                    "owed delivery)", resumed + ledgered, resumed, ledgered,
                )
        # Stuck-loop detection: a session active across 3+ consecutive restarts is auto-suspended.
        with _log_suppressed(logging.DEBUG, "Stuck-loop detection failed: %s"):
            # Auto-suspend it so the user gets a clean slate on the next message. See #7536.
            stuck = await asyncio.to_thread(self._suspend_stuck_loop_sessions)
            if stuck:
                logger.warning("Auto-suspended %d stuck-loop session(s)", stuck)
        with _log_suppressed(logging.WARNING, "Unanswered-message notices failed: %s"):
            from gateway.stuck_loop_counts import keep_telling_unanswered, tell_unanswered
            if await tell_unanswered(self):
                self._retain_background_task(asyncio.create_task(keep_telling_unanswered(self)))  # ty: ignore[missing-attribute]  # GatewayRunner mixin
        # Reap F2 restart-initiator breadcrumbs from a prior boot or past the TTL: a crumb whose boot_id
        # != current is from a restart that already happened, and a turn whose gate never ran would
        # otherwise leave its crumb on disk.
        with _log_suppressed(logging.DEBUG, "Restart-initiator breadcrumb sweep failed: %s"):
            swept = self._sweep_restart_initiated_breadcrumbs()
            if swept:
                logger.info("Swept %d stale restart-initiator breadcrumb(s)", swept)

    async def _start_prefilter_platforms(self) -> tuple[bool, int, list, list]:
        """Create + wire an adapter per enabled platform (no connects). Returns
        (aborted, enabled_platform_count, multiplex_skipped_platforms, pending_connects)."""
        enabled_platform_count = 0
        _multiplex_skipped_platforms: list[Platform] = []
        _pending_connects = []  # (platform, platform_config, adapter); connected concurrently later
        from gateway.run_sessions_only import runner_sessions_only
        if runner_sessions_only(self):  # gateway run --sessions-only: no messaging bot wakes
            return False, enabled_platform_count, _multiplex_skipped_platforms, _pending_connects
        for platform, platform_config in self.config.platforms.items():
            if await self._abort_startup_if_shutdown_requested():
                return True, enabled_platform_count, _multiplex_skipped_platforms, _pending_connects
            if not platform_config.enabled:
                continue
            # Multiplex: a platform enabled in the shared config.yaml may hold its token only in a
            # secondary profile's .env; an empty primary would queue a reconnect loop that never heals
            # (#64674). Secondary profiles still start their own adapters under _profile_runtime_scope
            # with the real token -- skip the empty primary instead of failing loudly.
            if not self._primary_platform_wanted(platform, platform_config):
                logger.info(
                    "Skipping %s on default profile: no bot credential in this "
                    "profile's secrets. Secondary multiplexed profiles that "
                    "provide the token will still connect.", platform.value,
                )
                _multiplex_skipped_platforms.append(platform)
                continue
            enabled_platform_count += 1
            build_print = await asyncio.to_thread(self._primary_build_print, platform, platform_config)
            adapter = await self._prepare_primary_adapter(platform, platform_config, build_print, defer_install=True)
            if adapter:
                _pending_connects.append((platform, platform_config, adapter))
        return False, enabled_platform_count, _multiplex_skipped_platforms, _pending_connects

    async def _start_connect_pending(self, _pending_connects: list) -> Optional[list]:
        """Connect the pre-filtered adapters concurrently. Returns the raw per-platform results, or
        None when a restart/shutdown aborted startup mid-connect (adapters already torn down)."""
        async def _connect_one_startup(p, p_cfg, adp):
            """Connect a single platform; never let one block the others (#83791)."""
            if await self._abort_startup_if_shutdown_requested(adp, p):
                return (p, adp, p_cfg, "aborted", None)
            logger.info("Connecting to %s...", p.value)
            self._update_platform_runtime_status(
                p.value, platform_state="connecting", error_code=None, error_message=None,
            )
            try:
                ok = await self._connect_initial_adapter_with_timeout(adp, p)
            except Exception as _exc:
                return (p, adp, p_cfg, "exception", _exc)
            return (p, adp, p_cfg, "ok" if ok else "failed", None)

        if not _pending_connects:
            return []
        # Abort-aware concurrent wait: a restart/shutdown mid-connect cancels pending connects, tears down
        # completed ones, and aborts startup.
        _task_map = {
            asyncio.ensure_future(_connect_one_startup(p, c, a)): (p, c, a) for (p, c, a) in _pending_connects
        }
        _pending_tasks = set(_task_map)
        while _pending_tasks:
            _done, _pending_tasks = await asyncio.wait(_pending_tasks, timeout=0.05)
            if _pending_tasks and self._startup_should_abort():
                break
        else:
            return [_t.exception() or _t.result() for _t in _task_map]
        # Settle in-flight connects FIRST so a completed adapter's disconnect cannot unblock a sibling.
        for _t in _pending_tasks:
            _t.cancel()
        await asyncio.gather(*_pending_tasks, return_exceptions=True)
        # Then tear down adapters whose connect succeeded — never registered, so stop() won't reach them.
        _connected_ok = [
            _t for _t in _task_map
            if _t not in _pending_tasks and not _t.cancelled() and _t.exception() is None and _t.result()[3] == "ok"
        ]
        for _t in [*_pending_tasks, *_connected_ok]:
            await self._startup_teardown_adapter(_task_map[_t][2], _task_map[_t][0])
        await self._abort_startup_if_shutdown_requested()
        return None

    def _startup_queue_transient_failure(
        self, platform, adapter, platform_config, message: str, startup_retryable_errors: list
    ) -> None:
        """Mark a platform ``retrying`` with ``message`` and queue it in ``_failed_platforms``."""
        self._update_platform_runtime_status(
            platform.value, platform_state="retrying", error_code=None, error_message=message,
        )
        startup_retryable_errors.append(f"{platform.value}: {message}")
        self._failed_platforms[platform] = self._startup_retry_entry(platform, adapter, platform_config)

    async def _start_aggregate_connect_results(
        self, _raw: list, startup_retryable_errors: list, startup_nonretryable_errors: list
    ) -> int:
        """Apply connect outcomes to shared state single-threaded (exactly as the original serial
        loop did); returns the connected adapter count."""
        connected_count = 0
        for _item in _raw:
            if isinstance(_item, Exception):
                # Unexpected escape from _connect_one_startup (shouldn't happen); log and skip.
                logger.error("Unexpected startup connect error: %s", _item)
                continue
            platform, adapter, platform_config, outcome, exc = _item
            if outcome == "aborted":
                continue
            if outcome == "exception":
                logger.error("\u2717 %s error: %s", platform.value, exc)
                # An adapter that raised mid-connect may still hold a ClientSession/subprocess; treat
                # unexpected exceptions as transient and queue for retry.
                await self._safe_adapter_disconnect(adapter, platform)
                self._startup_queue_transient_failure(
                    platform, adapter, platform_config, str(exc), startup_retryable_errors
                )
                continue
            if outcome == "ok":
                self._publish_primary_adapter(platform, adapter)
                connected_count += 1
                # connect() may return True on a degraded (unconfirmed) receive path; don't stamp "connected".
                _degraded = adapter.send_path_degraded
                self._update_platform_runtime_status(
                    platform.value, platform_state="retrying" if _degraded else "connected",
                    error_code=adapter.DEGRADED_STATUS_CODE if _degraded else None,
                    error_message=adapter.DEGRADED_STATUS_MESSAGE if _degraded else None,
                )
                logger.info("\u2713 %s connected%s", platform.value, " (degraded)" if _degraded else "")
                continue
            # outcome == "failed"
            logger.warning("\u2717 %s failed to connect", platform.value)
            # A failed connect() may have allocated ClientSessions / poll tasks / subprocesses.
            await self._safe_adapter_disconnect(adapter, platform)
            if not adapter.has_fatal_error:
                # No fatal error info means likely a transient issue -- queue for retry
                self._startup_queue_transient_failure(
                    platform, adapter, platform_config, "failed to connect", startup_retryable_errors
                )
                continue
            # A live foreign token holder is an ownership conflict, not a blip: retryable only for
            # MID-RUN reconnects; at startup route it non-retryable so the gateway exits 78, not deaf.
            # A holder on our OWN home (restart race) is the exception: the adapter keeps its
            # retry and the reconnect watcher takes the lock once it is released (#131875).
            _conflict = is_foreign_startup_conflict(adapter)
            if _conflict:
                self._startup_ownership_conflict = True
            _retryable = adapter.fatal_error_retryable and not _conflict
            self._update_platform_runtime_status(
                platform.value, platform_state="retrying" if _retryable else "fatal",
                error_code=adapter.fatal_error_code, error_message=adapter.fatal_error_message,
            )
            target = startup_retryable_errors if _retryable else startup_nonretryable_errors
            target.append(f"{platform.value}: {adapter.fatal_error_message}")
            if _retryable:
                self._failed_platforms[platform] = self._startup_retry_entry(
                    platform, adapter, platform_config, queued=False
                )
        return connected_count

    def _startup_fail_fatal_config(self, reason: str) -> None:
        """Record a fatal-config startup failure (exit 78) and request a clean exit."""
        from gateway.run import _write_runtime_status_quiet
        _write_runtime_status_quiet(gateway_state="startup_failed", exit_reason=reason)
        self._exit_code = GATEWAY_FATAL_CONFIG_EXIT_CODE
        self._request_clean_exit(reason)
        self._startup_restore_in_progress = False

    async def _start_secondary_profiles(
        self, connected_count: int, _multiplex_skipped_platforms: list
    ) -> tuple[bool, int]:
        """Bring up multiplexed secondary-profile adapters. Returns (aborted, connected_count)."""
        from gateway.run import MultiplexConfigError
        from terminal_backends.process_registry import process_registry as _pr
        # The launch profile's durable completions replay here, not at import (#123265); the
        # secondaries' ledgers are replayed by _restore_secondary_completion_ledgers below.
        _pr.restore_completions()
        # Secondary-profile adapters connect under their own home + credential scope.
        try:
            connected_count += await self._start_secondary_profile_adapters()
        except MultiplexConfigError as e:
            # Invalid multiplexer config — abort cleanly rather than run a half-wired gateway.
            logger.error("Gateway multiplexer config error: %s", str(e))
            self._startup_fail_fatal_config(str(e))
            return True, connected_count
        except Exception as e:
            logger.error("Secondary-profile adapter startup failed: %s", e, exc_info=True)
        finally:
            # Startup authority is one phase: from here on every adapter retry is non-evicting.
            self._platform_lock_takeover_on_start = False
        # A platform skipped on the primary should have been picked up by a secondary owning the token;
        # if none did, the platform is enabled in config.yaml yet silently unserved — surface it loudly so
        # the operator sees a config problem instead of a quiet dead channel (#64674 follow-up).
        for _skipped in _multiplex_skipped_platforms:
            if not any(_skipped in _profile_map for _profile_map in self._profile_adapters.values()):
                logger.warning(
                    "%s is enabled but no profile (default or secondary) provided a bot credential for it — "
                    "the platform is not being served. Add its token to the profile that should "
                    "own it, or disable the platform.", _skipped.value,
                )
        # The mirror image: a SECONDARY enabled shared ingress (WhatsApp/Relay) that only the default can run.
        for _line in self._unserved_shared_ingress_warnings():
            logger.warning(_line)
        return False, connected_count

    def _start_handle_no_connections(
        self, connected_count: int, enabled_platform_count: int, startup_retryable_errors: list,
        startup_nonretryable_errors: list,
    ) -> bool:
        """Log/degrade when a configured platform failed to start; return True when startup must exit.

        The SHARED gate for every platform, not the api_server path: a configured platform that never
        came up must leave a loud, observable trace (ERROR + a ``degraded`` runtime state) even while
        sibling platforms serve normally. One WARNING next to "Gateway running with N platform(s)" let
        a gateway with no API server at all look healthy for half an hour (api_server lost the bind
        race against the gateway it was replacing, and nothing retried).
        """
        from gateway.run import _write_runtime_status_quiet
        if connected_count != 0:
            if startup_nonretryable_errors:
                # Parked fatal failures never heal on their own, so the platforms still serving must
                # not be reported as a healthy run. Retryable peers are deliberately left alone: the
                # reconnect watcher recovers them and their platform entry already says "retrying".
                self._startup_parked_platforms = True
                logger.error(
                    "%d configured platform(s) failed to start and are parked (fix the reported error, "
                    "then `hermes gateway restart`): %s. The gateway is DEGRADED — it serves the "
                    "remaining platform(s) with those unserved.",
                    len(startup_nonretryable_errors), "; ".join(startup_nonretryable_errors),
                )
            return False
        if startup_nonretryable_errors and not startup_retryable_errors:
            if self._startup_ownership_conflict and not self._startup_secondary_retry_queued:
                # Another gateway owns a token/profile: staying up would be a second, deaf owner.
                reason = "; ".join(startup_nonretryable_errors)
                logger.error("Gateway hit a non-retryable startup conflict: %s", reason)
                self._startup_fail_fatal_config(reason)
                return True
            # Every primary platform is parked, but local clients, cron and any queued secondary retry
            # still need this gateway: exiting 78 would take them all down. Stay up degraded.
            self._startup_parked_platforms = True
            logger.error(
                "%d configured platform(s) failed to start and are parked (fix the reported error, then "
                "`hermes gateway restart`): %s. The gateway is DEGRADED — it serves local clients and "
                "cron %s.", len(startup_nonretryable_errors), "; ".join(startup_nonretryable_errors),
                "while secondary-profile platforms retry" if self._startup_secondary_retry_queued
                else "with no messaging platform",
            )
            return False
        if startup_nonretryable_errors:
            # Mixed (some fatal, some transient): exiting 78 would take the gateway PERMANENTLY down
            # over a blip. Log the fatal side loudly and fall through to the degraded/retry path.
            self._startup_parked_platforms = True
            logger.error(
                # WhatsApp enabled but never paired) while others hit merely transient errors (e.g. Telegram
                # TimedOut during polling startup). Exiting with GATEWAY_FATAL_CONFIG_EXIT_CODE here is
                # wrong in both supervision worlds: under supervisors that honor the exit-78 contract
                # (systemd RestartPreventExitStatus, s6 finish→125 since #51228) the gateway goes
                # PERMANENTLY down over a network blip; under anything else it crash-loops. Either way the
                # retryable platforms never get their retry. Log the fatal side loudly, then fall through to
                # the degraded/retry path below: the reconnect watcher recovers the retryable platforms; the
                # non-retryable ones remain fatal-parked and visible in runtime status.
                "%d platform(s) fatally misconfigured and parked: %s. "
                "Staying alive so retryable platforms can recover.",
                len(startup_nonretryable_errors), "; ".join(startup_nonretryable_errors),
            )
        if enabled_platform_count <= 0:
            logger.warning("No messaging platforms enabled.")
            logger.info("Gateway will continue running for cron job execution.")
            return False
        if startup_retryable_errors:
            # All retryable: stay alive (cron runs, watcher recovers) rather than systemd restart-loop.
            logger.warning(
                "Gateway started with no connected platforms — %d platform(s) queued for retry: %s",
                len(startup_retryable_errors), "; ".join(startup_retryable_errors),
            )
            _write_runtime_status_quiet(gateway_state="degraded", exit_reason=None)
        # No adapter for any enabled platform: fleet nodes share one config.yaml but hold a subset of
        # credentials, so degrade gracefully.
        logger.warning(
            # Fall through to the normal "running" state — reconnect watcher takes it from here. In fleet
            # deployments the same config.yaml is shared across nodes that may only have credentials for a
            # subset of platforms. Rather than failing hard, degrade gracefully and allow cron jobs to run
            # (#5196).
            "No adapter could be created for any of the %d configured platform(s). "
            "Check that required dependencies are installed and credentials are set. "
            "Gateway will continue for cron job execution; platforms whose plugin may still register "
            "are queued for background retry.", enabled_platform_count,
        )
        return False

    async def _start_post_connect_services(self, connected_count: int) -> None:
        """Room worker, heartbeat, gateway:startup hook, channel directory, /update notice."""
        from gateway.run import _hermes_home
        try:
            await self._ensure_hosted_room_worker()
        except Exception:
            logger.error(
                "Group Chat worker failed to start; mutating Group Chat commands "
                "will fail closed until supervision recovers it", exc_info=True,
            )
        self._spawn_supervised(self._hosted_room_worker_watcher, "hosted_room_worker")
        self._start_loop_heartbeat_task()
        from gateway.run_heartbeat_restore import restore_heartbeat_watches
        self._start_heartbeat_poller()  # Keep retrying even when the first scan is empty.
        await restore_heartbeat_watches(self)
        hook_count = len(self.hooks.loaded_hooks)
        if hook_count:
            logger.info("%s hook(s) loaded", hook_count)
        await self.hooks.emit("gateway:startup", {"platforms": [p.value for p in self.adapters]})
        if connected_count > 0:
            logger.info("Gateway running with %s platform(s)", connected_count)
        # Initial channel directory for send_message name resolution
        with _log_suppressed(logging.WARNING, "Channel directory build failed: %s"):
            from gateway.channel_directory import build_channel_directory
            directory = await build_channel_directory(self.adapters)
            ch_count = sum(len(chs) for chs in directory.get("platforms", {}).values())
            logger.info("Channel directory built: %d target(s)", ch_count)
        # Restarting after a /update still in progress: keep watching so we notify when it finishes.
        notified = await self._send_update_notification()
        if not notified and any(
            (_hermes_home / name).exists()
            for name in (".update_pending.json", ".update_pending.claimed.json")
        ):
            self._schedule_update_notification_watch()

    async def _start_finish_wiring(self, connected_count: int) -> None:
        """Post-connect wiring: services, boot notifications, startup restore, recovered watchers."""
        from gateway.run import _planned_restart_notification_pending, _restart_notification_pending
        from gateway.shutdown_flush import recover_gateway_pending
        await self._start_post_connect_services(connected_count)
        from hermes_cli.mem_trim import freeze_boot_heap  # later idle full collections skip the boot heap (#153727)
        freeze_boot_heap(reason="gateway boot")
        # Let fresh adapters settle before lifecycle sends (helps Discord thread deliveries).
        if connected_count > 0:
            await asyncio.sleep(1.0)
        # Before _send_restart_notification() unlinks the marker: did we boot from a chat /restart?
        # One-shot signal for _is_stale_restart_redelivery.
        if _restart_notification_pending():
            self._booted_from_restart = True
        # Boot-path adapter.send() calls must not pin the inbound restore gate (a Telegram flood-
        # control sleep here once froze every platform).
        # Restart notification, home-channel startup notice, and obligation redelivery all call
        # adapter.send(). Bound them the same way _finish_startup_restore bounds resume turns. See #91969.
        await self._await_startup_boot_sends(
            planned_restart_notification_pending=_planned_restart_notification_pending(),
        )
        # Replay the previous run's pending spool before resume turns and queued inbound write live
        # rows: only this pass tells the store which sessions have spooled rows, and a live row
        # written first would get a lower row id than them for good.
        with _log_suppressed(logging.WARNING, "Pending-message recovery failed: %s"):
            recover_gateway_pending(self)
        # Auto-resume restart-interrupted sessions (ledger-answered ones were cleared above); a failed
        # auto-resume stays visible on the next user message. The binding sequence is
        # prepare (deferred-restart reconciliation + off-loop tail classification) -> schedule -> finish.
        await self._migrate_discord_session_keys()
        await self._restore_resume_pending_sessions_at_startup()
        from gateway.run_runtime import recover_gateway_native_sessions
        await recover_gateway_native_sessions(self)
        # Adapters and startup restore are complete: claim async-delegation restart recovery once and
        # queue its terminal events before the watcher starts. OFF-LOOP: a JSON registry rewrite plus a
        # heavy lazy import chain blocked the loop >20s at boot (discord.py heartbeat `latency_exceeded`).
        try:
            await asyncio.to_thread(self._recover_async_delegations_once)
        except Exception:
            logger.error("Async delegation restart recovery failed during gateway startup", exc_info=True)
        finally:
            from agent.subagents.background import relaunch_claim_pending
            relaunch_claim_pending.clear()
        # Surface state.db init failures to messaging platforms before the user loses data.
        # See #88235.
        await self._send_session_db_warning_notifications()
        from gateway.cron_store_notices import install_cron_store_notices
        install_cron_store_notices(self, asyncio.get_running_loop())
        # Resume recovered process watchers. Detach the batch atomically (fresh list, not clear(): a
        # concurrent append during the yield must not be lost); yield every 100 to keep the loop live.
        with _log_suppressed(logging.ERROR, "Recovered watcher setup error: %s"):
            from terminal_backends.process_registry import process_registry
            watchers = process_registry.pending_watchers
            process_registry.pending_watchers = []
            for i, watcher in enumerate(watchers):
                self._spawn_supervised(
                    lambda w=watcher: self._run_process_watcher(w),
                    f"process_watcher:{watcher.get('session_id')}", restart=False,
                )
                logger.info("Resumed watcher for recovered process %s", watcher.get("session_id"))
                if i % 100 == 99:
                    await asyncio.sleep(0)

    # Long-lived supervised watchers spawned at the end of start(), in order; supervised name = method
    # name minus the leading underscore.
    _PRE_RECONNECT_WATCHERS = (
        "_session_housekeeping_watcher", "_cache_edge_watcher",
        "_session_stall_watcher",
        "_kanban_notifier_watcher", "_kanban_dispatcher_watcher",
    )
    _POST_RECONNECT_WATCHERS = ("_handoff_watcher", "_async_delegation_watcher", "_loop_wakeup_watcher",
        "_goal_idle_wake_watcher", "_profile_reconcile_watcher", "_delegation_auto_resume_watcher",
        "_owner_reach_watcher", "_thread_archive_watcher", "_model_batch_watcher")

    _status_reporter: Optional[StatusReporter] = None

    def _start_spawn_background_watchers(self) -> None:
        """Spawn the long-lived supervised background watchers."""
        for method in self._PRE_RECONNECT_WATCHERS:
            self._spawn_supervised(getattr(self, method), method[1:])
        kanban_wake_window.resume(self)  # the wakes the last process held, whether or not the notifier runs
        if self._failed_platforms:
            logger.info("Starting reconnection watcher for %d failed platform(s): %s",
                        len(self._failed_platforms), ", ".join(p.value for p in self._failed_platforms))
        # Supervised: an escaping exception is restarted with backoff instead of stranding queued
        # platforms (the ensure hook only runs on a NEW fatal). ``on_spawn`` keeps the handle current.
        self._spawn_reconnect_watcher()
        for method in self._POST_RECONNECT_WATCHERS:
            self._spawn_supervised(getattr(self, method), method[1:])
        from gateway.runtime_downgrade_exit import runtime_downgrade_watcher
        self._spawn_supervised(lambda: runtime_downgrade_watcher(self), "runtime_downgrade_watcher")
        from gateway.dependency_generation_exit import arm_dependency_generation_watcher
        arm_dependency_generation_watcher(self)  # s6 slots: restart when idle off a superseded dependency generation
        from hermes_cli.pool_claim import is_pool_unclaimed
        if not is_pool_unclaimed():
            self._start_owner_watchers()
        self._spawn_supervised(self._drain_control_watcher, "drain_control_watcher")
        # Shared-checkout admission gate (checkout_admission in config.yaml): publish our serving signal.
        _checkout_gate = self._checkout_admission_gate()
        if _checkout_gate is not None:
            self._spawn_supervised(_checkout_gate.publish_forever, "checkout_admission_publisher")

    def _start_owner_watchers(self: Any) -> None:
        """Owner-only watchers belong here: a warm claim calls this without rerunning startup."""
        # Scale-to-zero watcher ONLY when opted in, messaging is relay-only/absent, and a wakeUrl exists.
        try:
            if self._scale_to_zero_should_arm():
                logger.info(
                    "scale-to-zero: armed (idle timeout %.0fs) — watching for idle",
                    self._scale_to_zero_idle_timeout_seconds(),
                )
                self._spawn_supervised(self._scale_to_zero_watcher, "scale_to_zero_watcher")
            else:
                # Say WHY an OPTED-IN instance didn't arm (non-opted stays silent).
                self._log_scale_to_zero_not_armed_reason()
        except Exception:
            logger.debug("scale-to-zero: arm check failed at startup", exc_info=True)
        self._start_status_report_watcher()

    def _start_status_report_watcher(self) -> None:
        """Only when the launch environment carries the stamp; ``reporter`` is imported only then."""
        from gateway.status_report.target import STATUS_REPORT_URL_ENV
        if not os.environ.get(STATUS_REPORT_URL_ENV, "").strip():
            return
        from gateway.status_report.reporter import INTERVAL_S, status_reporter_from_launch_env
        reporter = self._status_reporter = status_reporter_from_launch_env()
        if reporter is not None:
            logger.info("status report: on, reporting gateway status about every %.0fs", INTERVAL_S)
            self._spawn_supervised(lambda: reporter.run(lambda: self._running), "status_report_watcher")

    async def _suspend_after_status_goodbye(self, lever, *args) -> bool:
        reporter = self._status_reporter
        if reporter is not None:
            try:
                reporter.goodbye()
            except Exception:
                logger.debug("status report: goodbye not started", exc_info=True)
        accepted = await asyncio.to_thread(lever, *args)
        if reporter is not None and not accepted:
            reporter.awake()  # staying awake: the receiver hears so now, not after the quiet minute
        return accepted

    @staticmethod
    async def _start_flush_runtime_status() -> None:
        """Bound startup on the latest diagnostic snapshot, never on filesystem health."""
        try:
            from gateway.status import flush_runtime_status_async
            if not await flush_runtime_status_async(timeout=2.0):
                logger.warning("Timed out flushing final startup runtime status")
        except Exception:
            logger.debug("Final startup runtime-status flush failed", exc_info=True)

    async def start(self) -> bool:
        """Start the gateway and all configured platform adapters."""
        try:
            return await self._start_impl()
        finally:
            # Every startup path (early aborts included) ends here: bound startup on the latest
            # diagnostic snapshot once, instead of flushing at each return.
            await self._start_flush_runtime_status()

    async def _start_impl(self) -> bool:
        from gateway.run import _startup_restore_drain_timeout_secs, prime_system_proxy_cache
        logger.info("Starting Hermes Gateway...")
        await self._note_boot_platform_signature()  # before boot builds adapters from the config it read
        # Warm the macOS system-proxy cache BEFORE any adapter connects: the probe shells out to
        # `scutil --proxy`, and lazily the first caller was often a reconnect ON the event loop.
        try:
            await asyncio.to_thread(prime_system_proxy_cache)
        except Exception:
            logger.debug("system-proxy cache prime failed (non-fatal)", exc_info=True)
        # Persisted deferred restart requests can span an OS reboot, so their ordering uses the same
        # stable wall-clock epoch as request intent_ts.
        self._boot_started_at = time.time()
        self._start_install_faulthandler()
        await self._start_log_startup_environment()
        if await self._abort_startup_if_shutdown_requested():
            return True
        if self._start_check_access_policy():
            return True
        await self._start_recover_previous_run()
        # Serialize startup restore against inbound: adapters receive as soon as they connect, so inbound
        # queues until every synthetic resume turn has finished.
        self._startup_restore_in_progress = True
        with suppress(Exception):
            logger.warning("PHASE=startup_restore_gate_flip state=armed caller=start timeout=%.3fs",
                           _startup_restore_drain_timeout_secs())
        # Reset the queue BEFORE loading the spool: the loader claims (deletes) the spool files.
        self._startup_restore_queue = []
        self._startup_restore_tasks = []
        # Follow-ups the previous life could not run (spooled while draining) enter the restore queue
        # FIRST, ahead of anything newer.
        try:
            await self._load_restart_followups()
        except Exception:
            logger.debug("restart follow-up replay failed", exc_info=True)
        # Absolute watchdog bounds the whole gate lifetime from this point: adapter dispatch can rotate
        # the tracked resume wrapper before the real turn starts, so the bounded wait alone is not enough.
        self._startup_restore_watchdog_task = self._retain_background_task(
            asyncio.create_task(self._startup_restore_gate_watchdog())
        )
        # Per-restore-cycle ack dedupe: a fresh restart re-acks queued chats once each.
        self._startup_restore_acked_chats = set()
        # Fresh boot: the gate opens while the turn machinery is still cold (skeleton prompts). Warm NOW
        # to overlap the connects; _finish_startup_restore awaits it (bounded).
        self._start_startup_warmup()
        startup_nonretryable_errors: list[str] = []
        startup_retryable_errors: list[str] = []
        self._startup_parked_platforms = False  # fresh boot: no platform has failed yet
        self._startup_ownership_conflict = self._startup_secondary_retry_queued = False
        await asyncio.gather(owner_reach.listen(), owner_receipts.listen(getattr(self, "_primary_profile_name", "default")))
        (
            _aborted, enabled_platform_count, _multiplex_skipped_platforms, _pending_connects
        ) = await self._start_prefilter_platforms()
        if _aborted:
            return True
        if await self._abort_startup_if_shutdown_requested():
            return True
        _raw = await self._start_connect_pending(_pending_connects)
        if _raw is None:
            return True
        connected_count = await self._start_aggregate_connect_results(
            _raw, startup_retryable_errors, startup_nonretryable_errors
        )
        if await self._abort_startup_if_shutdown_requested():
            return True
        _aborted, connected_count = await self._start_secondary_profiles(
            connected_count, _multiplex_skipped_platforms
        )
        if _aborted:
            return True
        if self._start_handle_no_connections(
            connected_count, enabled_platform_count, startup_retryable_errors, startup_nonretryable_errors
        ):
            return True
        if await self._abort_startup_if_shutdown_requested():
            return True
        self.delivery_router.adapters = self.adapters
        self._running = True
        self._install_plugin_message_injector()
        # Busy-gateway-quiescence reaper: evicts _running_agents entries whose turn task is done().
        try:
            self._start_running_agents_reaper()
        except Exception:
            logger.warning("failed to start running-agent reaper loop", exc_info=True)
        # A boot that could not start every configured platform is not a normal run: stamp ``degraded``
        # so ``gateway status`` / /api/status / the health snapshot surface it, instead of only a log
        # line next to "Gateway running with N platform(s)".
        self._update_runtime_status(self._serving_state())
        await self._start_finish_wiring(connected_count)
        self._start_spawn_background_watchers()
        from hermes_cli.observability.shared_metrics_startup import record_process_ready
        record_process_ready("gateway_boot", background=True)
        logger.info("Press Ctrl+C to stop")
        return True

    @dataclasses.dataclass
    class _HandoffDestination:
        """Resolved destination for one handoff row."""
        platform: Platform
        platform_name: str
        transport: Any
        home: Any
        home_chat_id: str
        effective_thread_id: Optional[str]
        source: SessionSource
        handoff_config: Any

    def _handoff_resolve_scope(self, profile_name: Optional[str]):
        """Return (config, adapters) for the profile that queued the handoff. For a secondary
        profile the watcher already entered _profile_runtime_scope, so a fresh load resolves THAT
        profile's config; fail closed — self.config would deliver to the WRONG chat."""
        from gateway.run import load_gateway_config
        if not profile_name or profile_name == "default":
            return self.config, self.adapters
        secondary = (self._profile_adapters or {}).get(profile_name)
        if not secondary:
            raise RuntimeError(f"profile '{profile_name}' has no live adapters in this gateway")
        try:
            return load_gateway_config(), secondary
        except Exception as exc:
            logger.error(
                "Handoff: could not load config for profile %s; failing the handoff instead of "
                "delivering via the primary's config", profile_name, exc_info=True,
            )
            raise RuntimeError(f"could not load config for profile '{profile_name}': {exc}") from exc

    async def _handoff_resolve_destination(
        self, row: dict[str, Any], profile_name: Optional[str]
    ) -> GatewayStartupMixin._HandoffDestination:
        """Resolve platform, transport, home channel, thread and destination source for a row."""
        from gateway.delivery import resolve_delivery_transport
        cli_session_id = row["id"]
        platform_name = (row.get("handoff_platform") or "").strip().lower()
        if not platform_name:
            raise RuntimeError("handoff_platform is empty")
        try:
            platform = Platform(platform_name)
        except (ValueError, KeyError):
            raise RuntimeError(f"unknown platform '{platform_name}'")
        handoff_config, handoff_adapters = self._handoff_resolve_scope(profile_name)
        # Alias-aware transport: a relay-fronted gateway registers ONE Platform.RELAY adapter fronting
        # N logical platforms, so a literal adapters.get() would miss a deliverable one.
        transport = resolve_delivery_transport(platform, handoff_config, handoff_adapters)
        if not transport:
            raise RuntimeError(f"platform '{platform_name}' is not active in this gateway")
        home = handoff_config.get_home_channel(platform)
        if not home or not home.chat_id:
            raise RuntimeError(
                f"no home channel configured for {platform_name}; run /sethome on the desired chat first"
            )
        home_chat_id = str(home.chat_id)
        # Fresh thread for the handoff's own scrollback; None when unsupported or creation failed.
        cli_title = row.get("title") or cli_session_id[:8]
        try:
            new_thread_id = await transport.adapter.create_handoff_thread(
                home_chat_id, t("gateway.startup.handoff_thread_title", title=cli_title),
            )
        except Exception as exc:
            logger.debug("Handoff: create_handoff_thread raised on %s: %s", platform_name, exc, exc_info=True)
            new_thread_id = None
        effective_thread_id = new_thread_id or (str(home.thread_id) if home.thread_id else None)
        # Telegram private-chat DM topics use the DM-topic source shape (user_id == chat_id) so the
        # synthetic turn binds the same key later inbound turns arrive on (`dm`, not `thread`).
        is_telegram_private_chat = (
            platform == Platform.TELEGRAM and looks_like_telegram_private_chat_id(home_chat_id)
        )
        is_thread = bool(new_thread_id) and not is_telegram_private_chat
        chat_type = "thread" if is_thread else "dm"
        scope_id = None
        if platform == Platform.TELEGRAM and not is_telegram_private_chat:
            # The Telegram adapter keys forum-topic replies ``group:<chat>:<topic>`` (never
            # ``thread``); bind the handoff on the same slot.
            chat_type = "group"
        if platform == Platform.SLACK:
            # Slack keys a thread reply on the parent channel's type ("dm" for a D… channel, else
            # "group") plus the workspace id — never on a "thread" slot. Mirror the adapter's inbound
            # source shape or the first reply after a restart lands on a different key (#111896).
            chat_type = "dm" if home_chat_id.startswith("D") else "group"
            scope_for_chat = getattr(transport.adapter, "scope_id_for_chat", None)
            scope_id = home.scope_id or (scope_for_chat(home_chat_id) if callable(scope_for_chat) else None)
        if platform == Platform.MATRIX or (not is_thread and platform not in (Platform.TELEGRAM, Platform.SLACK)):
            # Matrix keys replies on the room's type (#112918); a turn in no fresh thread keeps the home's
            # real type on every platform: a group home is not a DM (its DM-only statuses, #101003).
            chat_type = await self._handoff_home_chat_type(transport.adapter, home_chat_id, platform)
        # Discord builds in-thread messages with ``chat_id == thread id``: key on the thread's OWN id.
        dest_source = SessionSource(
            platform=platform,
            chat_id=str(effective_thread_id) if (
                is_thread and platform == Platform.DISCORD and effective_thread_id
            ) else home_chat_id,
            chat_name=home.name,
            chat_type=chat_type,
            user_id=home_chat_id if is_telegram_private_chat else "system:handoff",
            user_name="Handoff", thread_id=effective_thread_id, profile=profile_name,
            scope_id=scope_id,
        )
        # The handoff turn answers through the queuing profile's own bot; naming it keeps the
        # turn's authorization home and the saved receiving bot on that profile, not a primary guess.
        self._canonicalize(dest_source, transport_profile=profile_name)
        return self._HandoffDestination(
            platform=platform, platform_name=platform_name, transport=transport, home=home,
            home_chat_id=home_chat_id, effective_thread_id=effective_thread_id, source=dest_source,
            handoff_config=handoff_config,
        )

    @staticmethod
    async def _handoff_home_chat_type(adapter, home_chat_id: str, platform: Platform) -> str:
        """The home chat's type by the adapter's own ``get_chat_info``. Matrix and Discord key a room or
        guild channel ``group`` (unknown/failed → ``group``, the common handoff target); elsewhere the
        reported shared label is kept, and an unclassifiable home keeps ``dm``."""
        try:
            info = await adapter.get_chat_info(home_chat_id)
        except Exception:
            logger.debug("Handoff: get_chat_info failed for %s", home_chat_id, exc_info=True)
            info = None
        kind = str(info.get("type") or "").strip().lower() if isinstance(info, dict) else ""
        if platform in (Platform.MATRIX, Platform.DISCORD):
            return "dm" if kind == "dm" else "group"
        return kind if kind in _HANDOFF_SHARED_CHAT_TYPES else "dm"

    def _handoff_session_key(self, dest, profile_name: Optional[str]) -> str:
        """Destination session_key by the store's group and thread policy.
        Namespaced to the queuing profile (else a multiplexed gateway builds
        ``agent:main:...`` while the profile's adapter routes on ``agent:<profile>:...``); the store
        resolver is only the root fallback. The isinstance check is load-bearing: a Mock store returns
        a truthy MagicMock."""
        platform_cfg = dest.handoff_config.platforms.get(dest.platform)
        extra = platform_cfg.extra if platform_cfg else {}
        handoff_profile = profile_name if (profile_name and profile_name != "default") else None
        if handoff_profile is None:
            try:
                store = getattr(self.async_session_store, "_store", self.async_session_store)
                resolver = getattr(store, "_resolve_profile_for_key", None)
                # Resolve the bound text channel's channel_prompt so voice input gets the same per-channel
                # context as typed messages (#50149).
                if callable(resolver):
                    resolved = resolver(dest.source)
                    if isinstance(resolved, str) and resolved.strip():
                        handoff_profile = resolved
            except Exception:
                logger.debug("Handoff: could not resolve profile namespace", exc_info=True)
        from gateway.session_dm_threads import dm_thread_key_source, session_db_for_source
        store = getattr(self.async_session_store, "_store", self.async_session_store)
        return build_session_key(
            dm_thread_key_source(dest.source, extra, lambda: session_db_for_source(store, dest.source)),
            # Match SessionStore's gateway policy, not a secondary's freshly loaded platform extras.
            group_sessions_per_user=self.config.group_sessions_per_user,
            thread_sessions_per_user=self.config.thread_sessions_per_user, profile=handoff_profile,
        )

    async def _handoff_repoint(self, dest, session_key: str, cli_session_id: str):
        """Point the destination route at the handed-off conversation; ``switch_session`` ends the
        route's prior session and reopens this one. A handoff carries the conversation the user is
        looking at: a local chat's latest ``/new`` segment, then that segment's compression tip
        (``handoff_head``), so its whole chain moves onto the lane together with the local receipt
        that guards it, and a viewer still holding it open (the Desktop that ran /handoff) follows
        it (#143286)."""
        from gateway.session_route_recovery import conversation_head, follow_hand_off, settled_handoff_db
        authority, local_owner, target = await conversation_head(self, cli_session_id)
        await settled_handoff_db(self, authority, cli_session_id)  # unresolved work keeps the route
        await self.async_session_store.get_or_create_session(dest.source)
        switched = await self.async_session_store.switch_session(session_key, target, preserve_prompt_pin=False)
        if switched is None:
            raise RuntimeError(f"could not switch session key {session_key} → {target}")
        if authority is not None:
            follow_hand_off(authority, dest.source, session_key, authority.logical_owner(target), local_owner)
        return switched

    async def _process_handoff(self, row: dict[str, Any], profile_name: Optional[str] = None) -> None:
        """Execute one handoff row; raises on failure (caller marks failed). ``profile_name`` (None =
        root) is the profile whose store queued it — load-bearing under multiplex: secondaries live in
        ``_profile_adapters`` and the key must be namespaced ``agent:<profile>:...`` or nobody reads it."""
        cli_session_id = await self._handoff_source_session_id(row, profile_name)  # before any topic opens
        dest = await self._handoff_resolve_destination(row, profile_name)
        session_key = self._handoff_session_key(dest, profile_name)
        await self._handoff_repoint_with_topic_binding(dest, session_key, cli_session_id)
        # Evict the cached AIAgent (rebuild against the CLI session_id, like /resume) and clear stale
        # running-agent state so the synthetic turn isn't queued behind it.
        self._evict_cached_agent(session_key)
        self._release_running_agent_state(session_key)
        cli_title = row.get("title") or cli_session_id[:8]
        synthetic_event = MessageEvent(
            text=(
                f"[Session was just handed off from CLI (\"{cli_title}\") to this "
                f"channel. The full prior conversation history is loaded above. "
                f"Briefly confirm you're working here and summarize what we were "
                f"working on, so the user can continue from this device.]"
            ),
            source=dest.source,
            internal=True,
            wake_kind="handoff",
        )
        logger.info(
            "Handoff: dispatching synthetic turn for CLI session %s → %s "
            "(home=%s, thread=%s, session_key=%s)",
            cli_session_id, dest.platform_name, dest.home.chat_id, dest.effective_thread_id, session_key,
        )
        # Inline _handle_message keeps success/failure observable (handle_message would detach it).
        response_text = await self._handle_message(synthetic_event)
        if not response_text:
            # Streaming may have delivered inline; the agent ran without raising — success.
            return
        # Reply into the new thread (else the home channel) via the resolved transport, so a relay-fronted
        # logical platform is stamped on the outbound frame.
        send_metadata = {"thread_id": dest.effective_thread_id} if dest.effective_thread_id else None
        try:
            result = await dest.transport.send(
                dest.platform, str(dest.home.chat_id), response_text, send_metadata,
            )
        except Exception as exc:
            raise RuntimeError(f"adapter.send failed: {exc}") from exc
        if not getattr(result, "success", True):
            raise RuntimeError(f"adapter.send failed: {_send_error(result)}")
