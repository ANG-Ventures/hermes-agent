"""Goal/heartbeat continuation, post-turn hooks and loop-wakeup watcher methods for GatewayRunner.

Split out of ``gateway/run.py``; bound onto ``GatewayRunner`` via the MRO.
``gateway.run`` internals are imported lazily inside method bodies (import cycle),
so ``patch("gateway.run.X")`` keeps intercepting them at call time.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import time
import uuid
from contextlib import AsyncExitStack, suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional, cast

from gateway.config import Platform
from gateway.delivery import prime_revived_egress
from gateway.run_loop_acceptance import LOOP_TICK_METADATA, claim_of_identity, loop_tick_id
from gateway.platforms.event import MessageEvent, MessageType
from gateway.profile_scope_prefetch import prefetched_profile_scopes
from gateway.run_busy import chat_queue_in_process
from gateway.session_identity import replace_source, warn_missing_scope
from session_rules.automation import DEFAULT_MAX_TURNS, goal_round_key

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner

# Log-record parity with the origin module.
# A queued tick's admission commits right after its claim is saved; never release a claim younger than this.
_QUEUED_TICK_GRACE_SECONDS = 30.0

logger = logging.getLogger("gateway.run")

# True while the post-turn hooks run as the adapter's post-delivery callback: that slot has already
# been popped, so a /goal status notice is sent directly (registering would fire on the NEXT turn).
_AFTER_DELIVERY: contextvars.ContextVar[bool] = contextvars.ContextVar("post_turn_after_delivery", default=False)
# goal_pin sentinel: the turn-end goal row could not be read, so the deferred judge is skipped (the idle
# check-in re-evaluates later); judging unpinned could score a goal set during the send on this reply.
GOAL_PIN_FAILED = ("<goal pin failed>",)
# A list while /loop completion runs inline before the send: a tick with --until settles there without
# its judge (an aux-LLM call, t_d81971a0) and parks (mgr, pending, reply, source) here for the
# post-delivery callback, which judges after the reply is sent.
_LOOP_JUDGE_DEFER: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("loop_judge_defer", default=None)


def _goal_idle_wake_sub(prompt: str, mgr: Any, max_checkins: int) -> str:
    """Header sub-kind of a goal idle wake: ``check-in N/M`` for a counted check-in (N from the goal
    state this wake just saved), ``status due`` for a goal-status wake, else ``park expired`` (a timed park's deadline passed)."""
    from hermes_cli.goals import GOAL_CHECKIN_PREFIX, GOAL_REPORT_PREFIX
    if str(prompt or "").startswith(GOAL_REPORT_PREFIX):
        return "status due"
    if str(prompt or "").startswith(GOAL_CHECKIN_PREFIX):
        n = getattr(getattr(mgr, "state", None), "idle_wakes", None)
        return f"check-in {n}/{max_checkins}" if isinstance(n, int) else "check-in"
    return "park expired"


def _goal_reply(event: Any, is_internal: bool) -> str | tuple[tuple[int, str], ...]:
    """The human portion of this turn, never a gateway wake, hidden prompt or prior transcript row."""
    from gateway.response_filters import display_kind_for_event
    if (event is None or is_internal or getattr(event, "inherit_channel_pin", False)
            or display_kind_for_event(event) or (getattr(event, "metadata", None) or {}).get("turn_author")):
        return ""
    reply = getattr(event, "_goal_reply", None)
    if reply is not None:
        return reply
    reply = getattr(event, "text", None)
    return reply if isinstance(reply, str) else ""


class GatewayGoalsMixin:
    """Goal/heartbeat continuation, post-turn hooks and loop-wakeup watcher methods for GatewayRunner."""

    # ── /goal — persistent cross-turn goals (Ralph-style loop) ──────────
    def _goals_config(self) -> dict:
        """The top-level ``goals`` config block. GatewayRunner.config is a GatewayConfig dataclass, so
        the block is only reachable via hermes_cli.config.load_config()."""
        try:
            goals_cfg = (
                (self.config or {}).get("goals", {})
                if isinstance(self.config, dict)
                else getattr(self.config, "goals", {}) or {}
            )
            if not goals_cfg:
                from hermes_cli.config import load_config

                goals_cfg = (load_config() or {}).get("goals") or {}
            return goals_cfg if isinstance(goals_cfg, dict) else {}
        except Exception:
            return {}

    def _goal_max_turns_from_config(self) -> int:
        """Configured /goal turn budget."""
        try:
            return int(self._goals_config().get("max_turns", DEFAULT_MAX_TURNS) or DEFAULT_MAX_TURNS)
        except Exception:
            return DEFAULT_MAX_TURNS

    def _goal_int_setting(self, key: str, default: int) -> int:
        """``goals.<key>`` as a non-negative int; ``default`` when unset or malformed (0 is honored)."""
        try:
            value = self._goals_config().get(key, default)
            return max(0, int(default if value is None else value))
        except Exception:
            return default

    def _goal_probe(self, session_id: str, source: Any) -> Any:
        """``goals.pre_turn_probe`` for this session, read from the config at each use; None when it is off, or when
        nothing would start the turn a probe's park promises (a Desktop or TUI chat)."""
        from hermes_cli.goals.pre_turn_probe import PreTurnProbe
        probe = PreTurnProbe.from_config(self._goals_config().get("pre_turn_probe"), session_id)
        return probe if probe is not None and self._goal_wake_adapter(source) is not None else None

    def _goal_wake_adapter(self, source: Any) -> Any:
        """The adapter the idle scan starts this chat's goal turns through; None when it can start none there."""
        adapter = self._delivery_adapter_for(source)  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        return adapter if getattr(adapter, "_message_handler", None) else None

    # Probes running at once: a boot finds every waiting goal due for one.
    _GOAL_PROBE_CONCURRENCY = 3

    def _ask_goal_probe(self, session_id: str, wanted: Any, then: Any = None) -> None:
        """Run the probe a goal decision asked for (``GoalManager.probe_wanted``) in a task of its own, so neither
        the idle scan nor the goal lock waits for it. ``then(answer)`` acts on it; without one it is only logged. Nothing wanted: a no-op."""
        from hermes_cli.goals.pre_turn_probe import RECHECK
        if wanted is None:
            return
        place, probe = wanted
        tasks = self.__dict__.setdefault("_goal_probe_tasks", {})
        asked = self.__dict__.setdefault("_goal_probe_asked", {})
        now = time.monotonic()
        if (session_id, place) in tasks or (place == RECHECK and now - asked.get(session_id, float("-inf")) < probe.recheck_s):
            return
        asked[session_id] = now
        slots = self.__dict__.setdefault("_goal_probe_slots", asyncio.Semaphore(self._GOAL_PROBE_CONCURRENCY))

        async def _ask() -> None:
            try:
                async with slots:
                    answer = await self._run_in_executor_with_context(probe.ask, session_id, place)  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
                if then is not None:
                    await then(answer)
            except Exception as exc:  # health: allow BLE001 -- best-effort like the scan: the next poll asks again
                logger.warning("goal probe for %s failed: %s", session_id, exc)
            finally:
                tasks.pop((session_id, place), None)
        tasks[session_id, place] = asyncio.create_task(_ask())

    async def _warm_goals_session_db(self, label: str) -> None:
        """Warm the goals SessionDB cache off-loop (best-effort): a cold cache runs the state.db
        init on the loop thread and freezes the loop. The executor hop keeps the profile home
        override alive under multiplex; a failed warm-up is a bounded stall, never a crash."""
        try:
            from hermes_cli.goals.manager import _get_session_db as _warm_goals_db

            await self._run_in_executor_with_context(_warm_goals_db)
        except Exception as exc:
            logger.warning("%s: session DB warm-up failed: %s", label, exc)

    async def _claim_off_loop(self, claim, give_back):
        """Run a state.db CLAIM (``claim()``: a heartbeat fire, a /loop tick) in the executor and return
        its result. A worker thread cannot be stopped: if the caller is cancelled while the claim waits on
        the SessionDB lock, the thread still persists it, and nobody would dispatch or abandon it (Prism
        fd214c8b7386). So the hop is shielded, and on cancel ``give_back(result)`` runs off the loop once
        the claim lands, under the caller's contextvars (profile home)."""
        hop = asyncio.ensure_future(self._run_in_executor_with_context(claim))
        try:
            return await asyncio.shield(hop)
        except asyncio.CancelledError:
            ctx = contextvars.copy_context()

            def _orphaned(done):
                if done.cancelled() or done.exception() is not None:
                    return
                result = done.result()

                def _run():
                    try:
                        give_back(result)
                    except Exception:
                        logger.warning("giving back an orphaned claim failed", exc_info=True)

                with suppress(RuntimeError):  # loop already closed: nothing left to run it on
                    done.get_loop().run_in_executor(None, ctx.run, _run)

            hop.add_done_callback(_orphaned)
            raise

    async def _session_entry_for_manager(self, event: MessageEvent, label: str):
        """Session entry for a /goal or /heartbeat manager, or None when lookup fails. Warms the
        SessionDB cache first (a cold cache drops the first write while the reply claims it was
        set). Internal events never touch activity (idle/daily reset clock)."""
        await self._warm_goals_session_db(label)
        try:
            session_entry = await self.async_session_store.get_or_create_session(
                event.source, touch_activity=not bool(getattr(event, "internal", False)),
            )
        except Exception as exc:
            logger.debug("%s: session lookup failed: %s", label, exc)
            return None
        return session_entry if getattr(session_entry, "session_id", None) else None

    async def _manager_for_event(self, event: MessageEvent, kind: str, load):
        """``(manager, session_entry)`` for *kind* ("goal"/"heartbeat"), or ``(None, None)``.
        ``load()`` imports the manager class and returns a ``session_id -> manager`` factory."""
        try:
            factory = load()
        except Exception as exc:
            logger.debug("%s manager unavailable: %s", kind, exc)
            return None, None
        session_entry = await self._session_entry_for_manager(event, f"{kind} manager")
        if session_entry is None:
            return None, None
        # Construction reads state.db (SessionDB.get_meta on the db lock): off the loop thread.
        return await self._run_in_executor_with_context(factory, session_entry.session_id), session_entry

    async def _get_goal_manager_for_event(self, event: MessageEvent):
        """Return ``(GoalManager, session_entry)`` for this event, or ``(None, None)``."""
        def _load():
            from hermes_cli.goals import GoalManager
            max_turns = self._goal_max_turns_from_config()
            return lambda sid: GoalManager(session_id=sid, default_max_turns=max_turns)
        return await self._manager_for_event(event, "goal", _load)

    async def _get_heartbeat_manager_for_event(self, event: MessageEvent):
        """Return ``(HeartbeatManager, session_entry)`` for this event, or ``(None, None)``."""
        def _load():
            from hermes_cli.heartbeat import HeartbeatManager
            return lambda sid: HeartbeatManager(session_id=sid)
        return await self._manager_for_event(event, "heartbeat", _load)

    @staticmethod
    def _synthetic_prompt_event(source: Any, text: str, *, internal: bool = False,
                                wake_kind: Optional[str] = None, wake_sub: Optional[str] = None) -> MessageEvent:
        """Build the TEXT event used to inject a goal/heartbeat/loop prompt into a session.

        The stored source's ``message_id`` is the message that registered the watch; a synthetic
        prompt is not a reply to it, so it is dropped or every progress bubble and final reply
        would quote that stale message (Telegram DM topics route anchorless via the topic id).
        ``replace_source`` keeps the receiving-adapter provenance native admission reads.
        ``wake_kind`` / ``wake_sub`` name the wake for its progress header (``gateway.wake_kind``).
        """
        from gateway.session_identity import replace_source
        from gateway.wake_kind import wake_meta
        source = replace_source(source, message_id=None) if getattr(source, "message_id", None) else source
        return MessageEvent(
            text=text, message_type=MessageType.TEXT, source=source, internal=internal,
            inherit_channel_pin=True, wake_kind=wake_kind, metadata=wake_meta(sub=wake_sub),
        )

    def _register_heartbeat_watch(self, quick_key: str, source: Any, session_id: str) -> None:
        """Track the canonical route and start the restart-recoverable poller."""
        watch = getattr(self, "_heartbeat_watch", None)
        if watch is None:
            watch = self._heartbeat_watch = {}
        watch[quick_key] = (source, session_id)
        self._start_heartbeat_poller()

    def _unregister_heartbeat_watch(self, quick_key: str) -> None:
        (getattr(self, "_heartbeat_watch", None) or {}).pop(quick_key, None)

    async def _heartbeat_poll_once(self, watch: dict) -> None:
        """Wake each idle watched session once; leave busy sessions' ticks unclaimed."""
        for quick_key, (source, session_id) in list(watch.items()):
            try:
                with self._profile_scope_for_source(source):
                    await self._heartbeat_poll_watch(watch, quick_key, source, session_id)
            except Exception as exc:
                logger.debug("heartbeat poll for %s failed: %s", quick_key, exc)

    async def _heartbeat_poll_watch(self, watch, quick_key, source, session_id):
        await self._warm_goals_session_db("heartbeat poll")
        store = getattr(self, "session_store", None)
        if store is not None:
            current = store.peek_session_id(quick_key)
            if not current:
                watch.pop(quick_key, None)
                return
            session_id = current
            watch[quick_key] = (source, session_id)
        adapter = self._delivery_adapter_for(source)
        from gateway.session_local import LocalSessionAdapter
        from gateway.session_viewer_automation import viewer_driven
        local = isinstance(adapter, LocalSessionAdapter)
        # A local chat has no message handler: its owner admits the tick (``admit_heartbeat``).
        if adapter is None or not (adapter._message_handler or local):
            return
        if local and viewer_driven(adapter.authority, source.chat_id, "viewer_heartbeat"):
            return  # the classic CLI's watchdog fires it: that CLI paints only the turns it submits
        from agent.estop import check_paused

        if check_paused("heartbeat", logger):
            return  # `hermes pause`: leave the tick unclaimed so it fires after `hermes resume`
        # Both lanes below answer through this adapter: warm a Relay's egress routing first.
        self._prime_revived_route(adapter, source)
        # Under an authority the tick is admitted to its FIFO. A route that has committed no human
        # input yet (only slash commands) gives that admission no provenance to borrow, and the
        # authority refuses a non-internal synthetic event too: the tick runs as an internal turn
        # there, as a /loop tick does when ``admit_route_wake`` declines.
        internal = False
        if getattr(self, 'session_authority', None) is not None and not chat_queue_in_process(self, source):
            from gateway.run_heartbeat_acceptance import admit_heartbeat
            if await admit_heartbeat(self, adapter, source, session_id, quick_key):
                return
            if not await self._authorize_source_prepared(  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                    source, lambda: self._revived_sender_authorized(source, "heartbeat", session_id)):
                return  # an internal turn skips the inbound allowlist: re-check the saved sender
            internal = True
        if (
            self._is_session_running(quick_key)
            or quick_key in adapter._active_sessions
            or self._queue_depth(quick_key, adapter=adapter) > 0
        ):
            return  # keep missed intervals due until user work has drained
        from hermes_cli.heartbeat import HeartbeatManager

        def _claim():
            # load_heartbeat (get_meta) and the due_prompt write both take the SessionDB lock.
            m = HeartbeatManager(session_id=session_id)
            return m, (m.due_prompt() if m.has_heartbeat() else None)

        def _give_back(claimed):
            m, p = claimed
            if p:
                m.abandon_fire()

        mgr, prompt = await self._claim_off_loop(_claim, _give_back)
        if not mgr.has_heartbeat():
            watch.pop(quick_key, None)
            return
        if not prompt:
            return
        event = self._synthetic_prompt_event(source, prompt, internal=internal, wake_kind="heartbeat")
        event.metadata["gateway_session_key"] = quick_key
        event._heartbeat_execution_started = False
        # Provenance read by display_kind_for_event / the turn's quiet surfaces; without an
        # authority the event stays non-internal so authorization and the emergency stop still apply.
        event._heartbeat_session_id = session_id
        # A pinned route skips topic recovery: no await between the idle
        # check and adapter claim. FIFO alone never wakes an idle session.
        try:
            await adapter.handle_message(event)
        finally:
            task = getattr(adapter, "_session_tasks", {}).get(quick_key)
            if task is not None:
                from gateway.run_heartbeat_acceptance import settle_heartbeat_attempt
                task.add_done_callback(lambda done: settle_heartbeat_attempt(event, mgr))
            elif quick_key not in adapter._active_sessions:
                await self._run_in_executor_with_context(mgr.abandon_fire)

    def _revived_sender_authorized(self, source: Any, kind: str, session_id: str) -> bool:
        """Whether the sender who saved this heartbeat, /loop or /goal may still start turns. Its internal
        turn bypasses the inbound allowlist, so a sender the operator has since removed is re-checked
        here with the same rule an ordinary message meets; a refusal is logged once per session."""
        if self._is_user_authorized_for_source(source):
            return True
        warned = self.__dict__.setdefault("_revived_unauthorized_warned", set())
        if (kind, session_id) not in warned:
            warned.add((kind, session_id))
            logger.warning("%s for session %s not fired: its sender is no longer authorized on %s",
                           kind, session_id, getattr(getattr(source, "platform", None), "value", "?"))
        return False

    def _goal_dm_allowed(self, source: Any, session_id: str) -> bool:
        """Whether a goal may still wake this direct message. A saved source does not record that a role let its
        sender in, so with a role allowlist configured a refusal proves nothing and the goal keeps waking."""
        return self._live_allowed_roles(source, self._adapter_profile_for_source(source)) or (  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
            self._revived_sender_authorized(source, "goal", session_id))

    @staticmethod
    def _prime_revived_route(adapter: Any, source: Any) -> None:
        """Warm *adapter*'s per-chat egress routing (a Relay's) before a prompt revived from saved
        state (heartbeat, /loop wakeup) answers through it. Those caches fill only on live inbound,
        so after a restart the reply would leave without the chat's ``user_id`` and be declined."""
        prime_revived_egress(adapter, MessageEvent(text="", source=source))

    def _start_heartbeat_poller(self) -> None:
        """Start the single gateway-wide heartbeat poll task (idempotent)."""
        existing = getattr(self, "_heartbeat_poll_task", None)
        if existing is not None and not existing.done():
            return

        from hermes_cli.heartbeat import POLL_SECONDS

        async def _poll_loop():
            while True:
                await asyncio.sleep(POLL_SECONDS)
                from gateway.run_heartbeat_restore import restore_heartbeat_watches
                await restore_heartbeat_watches(self)
                watch = getattr(self, "_heartbeat_watch", None)
                if watch:
                    await self._heartbeat_poll_once(watch)

        try:
            task = self._heartbeat_poll_task = asyncio.create_task(_poll_loop())
            # PERMANENT once started (infinite loop) — tag it like a _spawn_supervised watcher so
            # _scale_to_zero_has_live_background_work() doesn't treat the gateway as busy forever.
            task._hermes_supervised_watcher = True  # type: ignore[attr-defined]
            _bg = getattr(self, "_background_tasks", None)
            if _bg is not None:
                _bg.add(task)
                task.add_done_callback(_bg.discard)
        except Exception:
            logger.debug("Failed to start heartbeat poller", exc_info=True)

    def _goal_notice_adapter(self, source: Any):
        adapter = self._delivery_adapter_for(source)
        if not adapter:
            logger.debug("goal continuation: no adapter for %s", getattr(source, "platform", None))
        return adapter

    async def _send_goal_status_notice(self, source: Any, message: str) -> None:
        """Send a /goal judge status line back to the originating chat/thread."""
        if getattr(source, "platform", None) == Platform.LOCAL:
            # The local adapter's send is a no-op (viewers read the event stream): main's TUI
            # painted the verdict from ``status.update {kind: goal}``.
            from gateway.session_authorities import active_authority
            authority = active_authority(self)
            live = authority.sessions.get(source.chat_id) if authority is not None else None
            if live is not None:
                live.event_stream.publish(source.chat_id, {"kind": "goal", "text": message},
                                          event_type="status.update")
            return
        adapter = self._goal_notice_adapter(source)
        if not adapter:
            return
        metadata = None
        with suppress(Exception):
            metadata = self._thread_metadata_for_source(source)
        result = await adapter.send(source.chat_id, message, metadata=metadata)
        if result is not None and not getattr(result, "success", True):
            logger.warning(
                "goal continuation: status send failed: %s", getattr(result, "error", "unknown error"),
            )

    async def _defer_goal_status_notice_after_delivery(
        self, source: Any, message: str, *, run_generation: int | None = None,
    ) -> None:
        """Send a /goal status line after the main response is delivered.

        The adapter sends the agent response after this caller returns, so for reading order use
        its one-shot post-delivery callback when available, else deliver directly (never drop).
        """
        adapter = self._goal_notice_adapter(source)
        if not adapter:
            return

        async def _deliver() -> None:
            try:
                await self._send_goal_status_notice(source, message)
            except Exception as exc:
                logger.warning("goal continuation: status send failed: %s", exc, exc_info=True)

        session_key = None
        with suppress(Exception):
            session_key = self._session_key_for_source(source)
        if session_key and not _AFTER_DELIVERY.get() and hasattr(adapter, "register_post_delivery_callback"):
            try:
                # Authority-run busy follow-ups have no per-turn adapter guard. Their own
                # event's generation must win over the shared guard (or lack of one), or this
                # /goal notice turns a generated bubble-cleanup slot into a generationless one.
                generation = run_generation
                if generation is None:
                    active = getattr(adapter, "_active_sessions", {}).get(session_key)
                    generation = getattr(active, "_hermes_run_generation", None) if active is not None else None
                adapter.register_post_delivery_callback(session_key, _deliver, generation=generation)
                return
            except Exception as exc:
                logger.debug("goal continuation: post-delivery callback registration failed: %s", exc)
        await _deliver()

    async def _post_turn_manager(self, session_entry: Any, label: str, module: str, load):
        """Shared head of the post-turn hooks: ``load()`` imports the manager module and returns a
        ``session_id -> manager`` factory; None when unavailable / no session id. Warms the
        SessionDB cache first — a cold cache at the turn boundary drops the read/write."""
        try:
            factory = load()
        except Exception as exc:
            logger.debug("%s: %s module unavailable: %s", label, module, exc)
            return None
        sid = getattr(session_entry, "session_id", None) or ""
        if not sid:
            return None
        await self._warm_goals_session_db(label)
        # The manager loads its state from state.db on construction: off the loop, in this scope.
        return await self._run_in_executor_with_context(factory, sid)

    async def _status_due_turn(self, mgr: Any, event: Any, reply: str, turn_completed: bool) -> bool:
        """True for a status-due turn, which is not progress on the goal: judging its text could pause the goal on a
        "needs the owner" line or queue a turn per status. Its goal status still moves the floor, as in a judged
        turn. A person or an event drained into it is judged."""
        if (getattr(event, "wake_kind", None) != "goal"
                or (getattr(event, "metadata", None) or {}).get("wake_sub") != "status due"
                or getattr(event, "_absorbed_person_input", False)
                or getattr(event, "_goal_chain_real_event", False)
                or getattr(event, "_goal_chain_not_self", False)):
            return False
        await self._run_in_executor_with_context(mgr.note_status_turn, reply, turn_completed)  # ty: ignore[missing-attribute]  # GatewayRunner mixin
        return True

    async def _post_turn_goal_continuation(
        self, *, session_entry: Any, source: Any, final_response: str, event: Any = None, goal_pin: Any = None,
        turn_completed: bool = True, run_generation: int | None = None, turn_received_at: float | None = None,
        stop_epoch: int | None = None, user_message: str | tuple[tuple[int, str], ...] = "",
    ) -> None:
        """Run the goal judge after a gateway turn (AFTER delivery) and, if still active, enqueue a
        continuation through the adapter FIFO so a simultaneous real user message takes priority.
        A goal set after the turn arrived (a local mid-run /goal) is not judged by it: its client
        submits the kickoff once the turn settles."""
        if goal_pin is GOAL_PIN_FAILED:  # the turn-end pin could not be read: never judge unpinned
            return
        def _load():
            from hermes_cli.goals import GoalManager
            max_turns = self._goal_max_turns_from_config()
            return lambda sid: GoalManager(session_id=sid, default_max_turns=max_turns)

        mgr = await self._post_turn_manager(session_entry, "goal continuation", "goals", _load)
        # A goal paused waiting on the user is judged too: this reply may clear its blocker.
        if mgr is None or not mgr.judges_after_turn():
            return
        if turn_received_at is not None and turn_received_at < mgr.state.created_at:
            return
        # The turn raised (e.g. agent construction failed): the reply is the gateway's error notice,
        # not agent output. Judging it re-queued a continuation that failed the same way every ~10 s
        # (2026-11-07 Agora). Pause durably instead; the error notice was already delivered.
        _failed = getattr(event, "_goal_turn_failed", None) if event is not None else None
        if _failed:
            _sid = getattr(session_entry, "session_id", "?")
            # CAS against the turn-end pin: a /goal pause, clear or replacement that landed since wins.
            try:
                paused = await self._run_in_executor_with_context(lambda: mgr.pause_if_unchanged(
                    f"turn failed ({_failed}); fix the error, then /goal resume",
                    **({"baseline": goal_pin[0]} if goal_pin else {})))
            except Exception as exc:
                logger.warning("goal for %s not paused after failed turn: %s", _sid, exc)
                return
            if not paused:
                logger.info("goal for %s changed since the failed turn; left as is", _sid)
                return
            logger.warning("goal for %s paused: turn failed with %s", _sid, _failed)
            if source is not None:
                await self._defer_goal_status_notice_after_delivery(
                    source, f"⏸ Goal paused — this turn failed ({_failed}) before the agent could answer. "
                    "Fix the error (see `hermes logs`), then /goal resume.")
            return

        if await self._status_due_turn(mgr, event, final_response, turn_completed):
            return

        # A claimed event is constructed at dequeue. Only its original admission order
        # tells us which parts were sent after the question, including across restarts.
        if isinstance(user_message, tuple):
            mark = mgr.state.blocker_seq if mgr.awaiting_user() else 0
            user_message = "\n\n".join(text for seq, text in user_message
                                       if mark is not None and seq > mark and isinstance(text, str))
        elif mgr.awaiting_user() and not mgr.state.accepts_reply_at(turn_received_at):
            user_message = ""

        # judge_goal() is a synchronous aux-LLM HTTP call (10-40 s; would block Discord heartbeats).
        # _run_in_executor_with_context carries the profile secret scope / aux runtime contextvars
        # without which aux credential resolution fails under multiplexing.
        from hermes_cli.goals import (
            DEFAULT_CHECKIN_MINUTES, DEFAULT_MAX_IDLE_CHECKINS, DEFAULT_NO_PROGRESS_TURNS,
            DEFAULT_MAX_INCOMPLETE_TURNS, is_goal_synthetic_event,
        )
        # A turn the goal loop did not start (user message, worker/process result) re-arms idle check-ins.
        _real_event = event is not None and not is_goal_synthetic_event(event)
        # api_calls > 1 means the model called at least one tool (each tool round is another API call).
        _api_calls = getattr(event, "_goal_turn_api_calls", None) if event is not None else None
        _made_tools = None if _api_calls is None else int(_api_calls) > 1
        _no_progress = self._goal_int_setting("no_progress_turns", DEFAULT_NO_PROGRESS_TURNS)
        # Continuation gate (Ace 2026-10-22, option b): only a write turn or a human message re-fires
        # the continuation; wakes/pages/NO_REPLY answered with reads leave it to the idle check-in.
        _effect = getattr(event, "_goal_turn_effect", None) if event is not None else None
        _user_spoke = bool(
            _real_event and not getattr(event, "internal", False)
            and not getattr(getattr(event, "source", None), "is_bot", False)
        )
        _nudge_read_only = bool(self._goals_config().get("nudge_on_read_only_turns", False))
        # The hold targets wakes and pages, not the loop's own heartbeat: a continuation/check-in turn
        # the goal fired itself is exempt (it answered the loop, so the loop keeps going).
        _goal_turn = event is not None and not _real_event
        _checkin = self._goal_int_setting("checkin_minutes", DEFAULT_CHECKIN_MINUTES)
        _max_checkins = self._goal_int_setting("max_idle_checkins", DEFAULT_MAX_IDLE_CHECKINS)
        # t_1e82dd00: a continuation the goal loop queued itself (provenance mark set at the enqueue
        # below, never the text) queues no successor; a person's message merged into it, or a real
        # event drained in-band after it, makes the turn not the loop's own. goals.self_chain: true = off.
        _self_turn = bool(
            event is not None and not self._goals_config().get("self_chain", False)
            and getattr(event, "_goal_self_continuation", False)
            and not getattr(event, "_absorbed_person_input", False)
            and not getattr(event, "_goal_chain_not_self", False)
        )
        # The loop's own continuation with real turns drained in-band after it: the loop's part queues
        # nothing (above), so the chain is judged by what was drained, as if each had run alone: a person
        # speaks, a wake is a wake (its effect decides). Without this the opener's goal text exempted the
        # chain from the effect gate, so a wake answered without tools re-queued the loop.
        if (event is not None and not self._goals_config().get("self_chain", False)
                and getattr(event, "_goal_self_continuation", False)
                and not getattr(event, "_absorbed_person_input", False)
                and getattr(event, "_goal_chain_not_self", False)):
            _goal_turn, _real_event = False, True
            _user_spoke = _user_spoke or bool(getattr(event, "_goal_chain_person", False))
        # A real event drained behind an idle report or check-in or steered into it, or a person's message
        # merged into one, re-arms reports and check-ins like any other; how that wake's own turn is judged
        # stays as above.
        _rearm = _real_event or bool(getattr(event, "_goal_chain_real_event", False)
                                     or getattr(event, "_absorbed_person_input", False))

        _probe = self._goal_probe(mgr.session_id, source)

        def judge():  # a goal replaced while the judge ran keeps its row: no stale save or continuation
            with mgr.unless_replaced():
                result = mgr.evaluate_after_turn(
                    final_response or "", **({"baseline": goal_pin[0]} if goal_pin else {}),
                    user_initiated=bool(user_message), user_message=user_message, real_event=_rearm,
                    made_tool_calls=_made_tools, no_progress_turns=_no_progress,
                    turn_effect=_effect, user_spoke=_user_spoke or _goal_turn,
                    nudge_on_read_only_turns=_nudge_read_only, checkin_minutes=_checkin, max_checkins=_max_checkins,
                    turn_completed=turn_completed, human_message=_user_spoke,
                    max_incomplete_turns=self._goal_int_setting("max_incomplete_turns", DEFAULT_MAX_INCOMPLETE_TURNS),
                    goal_self_turn=_self_turn, turn_started_at=getattr(event, "_goal_event_started_at", 0.0),
                    probe=_probe,
                )
                if mgr.superseded:
                    return mgr.continue_after_edit(result) or result
                return result
        decision = await self._run_in_executor_with_context(
            judge,
        )
        _sid = getattr(session_entry, "session_id", "?")
        if mgr.superseded:
            logger.info("goal continuation for %s dropped: goal changed while the judge ran", _sid)
            return
        self._ask_goal_probe(mgr.session_id, mgr.probe_wanted)  # shadow: the decision stands, the answer is only logged
        if decision.get("held"):
            logger.info(
                "goal continuation held for %s%s: turn effect %s, user_spoke=%s (next nudge: %s)",
                _sid, " (self_chain)" if decision["held"] == "self_chain" else "", _effect, _user_spoke,
                "idle check-in" if decision.get("checkin_left", True) else "a real event or a message",
            )
        elif decision.get("should_continue"):
            logger.info(
                "goal continuation queued for %s: turn effect %s, user_spoke=%s, goal_turn=%s%s",
                _sid, _effect, _user_spoke, _goal_turn,
                f" ({decision['hold_overridden']})" if decision.get("hold_overridden") else "",
            )
        msg = decision.get("message") or ""
        # The plain "↻ Continuing toward goal (n/m)" line is loop bookkeeping (the log line above keeps
        # it); goals.announce_continuations: true posts it again. Pauses, parks, completions still post.
        from gateway.goal_status_delivery import is_routine_continuation_notice
        if msg and is_routine_continuation_notice(decision) and not self._goals_config().get("announce_continuations"):
            msg = ""
        # Deferred until the visible final response is delivered, else "✓ Goal achieved" precedes it.
        if msg and source is not None:
            await self._defer_goal_status_notice_after_delivery(
                source, msg, run_generation=run_generation)
        prompt = decision.get("continuation_prompt") or ""
        if not decision.get("should_continue") or not prompt or source is None:
            return
        # A /goal pause, clear or replacement that landed during the status send wins: enqueue only onto
        # the row this evaluation wrote, or a nonterminal edit of that same active goal (/subgoal during
        # the send: nothing else re-arms the loop). Identity is goal text + created_at, not the revision.
        from hermes_cli.goals.manager import _get_session_db, _load_goal_raw, _meta_key, same_active_goal
        from hermes_cli.goals.rotation import live_session
        try:
            state_now, raw_now = await self._run_in_executor_with_context(
                lambda: _load_goal_raw(live_session(_get_session_db(), mgr.session_id, _meta_key), strict=True))
        except Exception as exc:
            logger.warning("goal continuation for %s dropped: goal re-read failed: %s", _sid, exc)
            return
        if raw_now is None or (raw_now != mgr._stored and not same_active_goal(state_now, mgr.state)):
            logger.info("goal continuation for %s dropped: goal changed during the status send", _sid)
            return
        # Queued first: a gateway that dies in between still has the held one.
        queued = await self._queue_goal_continuation(source, prompt, state_now, stop_epoch)
        await self._drop_held_continuation(mgr.session_id, state_now.held_continuation if queued else None)

    async def _admit_goal_continuation(self, source: Any, prompt: str, round_key: str, stop_epoch: int | None,
                                       nonce: str | None = None) -> bool:
        """Put a continuation on the durable queue, or find one of its round waiting there. False: no such queue.
        ``nonce`` names the continuation: one already admitted under it is not admitted again."""
        from gateway.session_automation import admit_route_wake, goal_wake_round
        runner = cast("GatewayRunner", self)
        principal = "automation:" + runner._session_key_for_source(source)

        def waiting(row) -> bool:  # runs inside the ordered admission write
            is_goal, row_round = goal_wake_round(row.request_id)
            # A pre-round (legacy) wake stands for any round: it is the one waiting.
            return (is_goal and row.principal_id == principal
                    and (row_round == round_key or (row_round is None and row.payload.get("text") == prompt)))
        return await admit_route_wake(self, runner._delivery_adapter_for(source), source, prompt, "goal-continuation",
                                      request_id=f"{round_key}:{nonce or uuid.uuid4().hex}", coalesce=waiting, stop_epoch=stop_epoch)

    async def _queue_goal_continuation(self, source: Any, prompt: str, state: Any, stop_epoch: int | None) -> bool:
        """Leave at most ONE continuation waiting per session and goal round: a trigger finding one
        already queued is coalesced into it. A started continuation is no longer waiting, so it never
        blocks the successor its own post-turn judgment asks for. False: it could not be queued."""
        runner = cast("GatewayRunner", self)
        round_key = goal_round_key(state)
        _quick_key = runner._session_key_for_source(source)
        from gateway.session_ingress import executing_admission
        if stop_epoch is not None and runner._route_stop_epoch(_quick_key) != stop_epoch:
            return True  # /stop ended the chain: nothing is owed
        # A recovered turn or delegation report has no adapter task to drain a follow-up.
        # A chat on the fork's in-process queue always drains one: its continuation stays off the durable FIFO.
        if source.platform == Platform.LOCAL or (
                executing_admission.get() and source.platform != Platform.API_SERVER
                and not chat_queue_in_process(self, source)):
            try:
                if await self._admit_goal_continuation(source, prompt, round_key, stop_epoch):
                    return True
            except Exception:  # health: allow BLE001 -- best-effort like the FIFO enqueue below; traceback logged
                logger.warning("goal continuation: admission failed", exc_info=True)
                return False
            # Only a direct adapter handler without committed provenance needs the fallback.
            if source.platform == Platform.LOCAL or not runner._adapter_drains_after_turn(_quick_key):
                return False
        # Enqueue via the adapter's FIFO so a user message already in flight preempts naturally.
        try:
            adapter = runner._delivery_adapter_for(source)
            if not adapter or not _quick_key:
                return False
            pending = getattr(adapter, "_pending_messages", {}).get(_quick_key)
            # Check and enqueue in one loop step: nothing can admit a second one in between.
            if any(runner._is_goal_continuation_event(e) and getattr(e, "_goal_round", None) in (None, round_key)
                   for e in (pending, *(runner._overflow_queue(_quick_key) or ()))):
                return True
            # Synthetic continuation from the goal judge, not authored by the human. Without ``internal``
            # the shared-multi-user sender prefix would stamp "[<user>] " onto it (impersonation; same
            # class as the boot-resume ghost message, 2026-07-10).
            followup = self._synthetic_prompt_event(source, prompt, internal=True, wake_kind="goal", wake_sub="continue")
            followup._goal_self_continuation = True  # provenance for the self-chain hold (t_1e82dd00)
            followup._goal_round = round_key
            if getattr(self, "_draining", False) is True:
                # No turn starts here any more. This turn finished, so no resume continues the goal: the
                # continuation waits for the next boot (its replay re-checks the goal round).
                return await runner._preserve_followup_across_restart(_quick_key, followup, None)
            runner._enqueue_fifo(_quick_key, followup, adapter)
            return True
        except Exception as exc:  # health: allow BLE001 -- best-effort follow-up after reply delivery
            logger.debug("goal continuation: enqueue failed: %s", exc)
            return False

    async def _post_turn_hooks_after_delivery(
        self, session_key: str, generation: int, *, agent_result: Any, source: Any, is_internal: bool,
        event: Any = None, stop_epoch: int | None = None,
    ) -> None:
        """Run the post-turn hooks (the /goal judge) AFTER the reply is sent (t_3acac80f): as the
        adapter's post-delivery callback, which fires in the session task's finally after the send and
        before the session guard is released. The session stays busy while the judge runs, so a new
        message queues behind it and /stop cancels it with the turn. Inline when this turn is not the
        adapter's session task (a /retry or handoff turn) or the adapter has no callback slot."""
        kwargs = dict(agent_result=agent_result, source=source, is_internal=is_internal, event=event, stop_epoch=stop_epoch)
        adapter = self._delivery_adapter_for(source) if session_key else None
        owned = adapter is not None and getattr(adapter, "_session_tasks", {}).get(session_key) is asyncio.current_task()
        if not (owned and hasattr(adapter, "register_post_delivery_callback")):
            try:
                await self._run_post_turn_hooks(**kwargs)
            except Exception as exc:
                logger.debug("post-turn hook failed: %s", exc)
            return
        # /loop completion stays inline, before the send, while this turn still owns the session: deferred,
        # it would complete a wakeup tick fired during the send. It settles the tick (marker, caps, next
        # schedule) without the --until judge; the judge runs after the send, like the /goal judge, and its
        # verdict applies only to the tick it judged (LoopManager.apply_until_verdict).
        _t0 = time.monotonic()
        loop_judges: list = []
        _defer_token = _LOOP_JUDGE_DEFER.set(loop_judges)
        try:  # the class method: an instance override of _run_post_turn_hooks stands for the deferred judge
            # touch=False: no routing touch before the send. That upsert is a state.db WRITE that waits out
            # any foreign writer's hold (t_04b5d027: 4.05 s); the deferred judge's own lookup touches after it.
            await GatewayGoalsMixin._run_post_turn_hooks(
                self, **kwargs, touch=False, parts=("loop completion",))
        except Exception as exc:
            logger.debug("post-turn hook failed: %s", exc)
        finally:
            _LOOP_JUDGE_DEFER.reset(_defer_token)
        _t1 = time.monotonic()
        # Pin the goal row as of turn end: a /goal set during the send is not judged on this reply.
        try:
            from hermes_cli.goals.manager import _load_goal_raw
            sid = self.session_store.peek_session_id(session_key)
            if isinstance(sid, str) and sid:
                kwargs["goal_pin"] = ((await self._run_in_executor_with_context(
                    lambda: _load_goal_raw(sid, strict=True)))[1],)
        except Exception as exc:  # unpinned would judge a goal set during the send on this reply: skip
            logger.warning("goal pin for %s failed, deferred judge skipped: %s", session_key, exc)
            kwargs["goal_pin"] = GOAL_PIN_FAILED
        if event is not None:  # pre-send share of this method: PHASE=post_handler_stages reads it
            event._pre_send_post_turn_s = (_t1 - _t0, time.monotonic() - _t1)

        # The routed profile scope (home/secret/terminal contextvars) is left before the adapter fires the
        # callback; run the hooks in the context captured here so they read the routed profile's state.db.
        ctx = contextvars.copy_context()

        async def _run() -> None:
            _AFTER_DELIVERY.set(True)  # inside the task's copy of ctx only
            for args in loop_judges:
                try:
                    await self._post_turn_loop_judge(*args)
                except Exception as exc:
                    logger.debug("loop --until judge failed: %s", exc)
            await self._run_post_turn_hooks(**kwargs, parts=("goal continuation",))

        async def _hooks() -> None:
            task = asyncio.current_task()
            if not self._is_session_run_current(session_key, generation) or (task is not None and task.cancelling()):
                logger.info("post-turn hooks for %s skipped: turn was stopped before they ran", session_key)
                return
            started = time.monotonic()
            try:
                await asyncio.create_task(_run(), context=ctx)  # cancelling this await cancels the task
            finally:
                if (took := time.monotonic() - started) > 2.0:
                    logger.info("PHASE=post_turn_hooks session=%s s=%.2f (after delivery)", session_key, took)

        # Unbounded, as the inline await was: the judge and the gates (300 s each) carry their own timeouts.
        _hooks.post_delivery_timeout = None
        adapter.register_post_delivery_callback(session_key, _hooks, generation=generation)

    async def _goal_continuation_is_current(self, event: Any, session_entry: Any) -> bool:
        """At execution: False drops a queued /goal continuation wake whose goal is no longer active, is
        parked on a wait barrier, moved to another round, or whose session still has a live delegation
        (its completion wakes the parent, whose judgment queues the next one). Its still-queued
        siblings on the same route (duplicates an older build stacked) are cancelled first, so a
        backlog collapses to the one now running; user input and other producers are untouched."""
        from gateway.session_automation import goal_wake_round
        if getattr(event, "_absorbed_person_input", False):
            # Carries a person's message: never dropped, nor its text rebuilt over it.
            if getattr(event, "_goal_prompt", None) and not await cast("GatewayRunner", self)._run_in_executor_with_context(
                    self._goal_still_active_for_session, session_entry.session_id, event._goal_round):  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
                from gateway.goal_chain import shed_goal_prompt
                shed_goal_prompt(event)
            return True
        row_round = getattr(event, "_goal_round", None)
        if not row_round:
            if not getattr(event, "internal", False):
                return True
            is_goal, row_round = goal_wake_round(getattr(event, "message_id", None))
            if not is_goal:
                return True
            # Durable route admissions restore the producer and round in the request id.
            event.wake_kind = "goal"
            event._goal_round = row_round
        if row_round is None:  # Only old builds could stack duplicates; never cancel a newer round.
            await self._cancel_waiting_goal_wakes(session_entry.session_key)
        sid = session_entry.session_id

        def current() -> str:
            from hermes_cli.goals import GoalManager, count_active_delegations
            mgr = GoalManager(session_id=sid)
            if mgr.state is None or not mgr.is_active():
                return "goal no longer active"
            if row_round is None and not event.text.partition("\n")[2].startswith(f"Goal: {mgr.state.goal}\n\n"):
                return "legacy reminder for a replaced goal"
            if row_round is not None and goal_round_key(mgr.state) != row_round:
                return "goal replaced or a new round began"
            with mgr.unless_replaced():  # is_waiting may clear an expired barrier
                if mgr.is_waiting():
                    return "goal parked on a wait barrier"
            if count_active_delegations(sid):
                return "a delegation of this session is still running"
            if row_round and mgr.state.edited_round_key:
                # The queued text predates the edit. Rebuild only this automatic wake, never user input.
                event.text = mgr.next_continuation_prompt(queued=event.text)
            return ""
        try:
            reason = await cast("GatewayRunner", self)._run_in_executor_with_context(current)
        except Exception:  # health: allow BLE001 -- unreadable goal state never runs an automatic turn
            logger.debug("goal continuation: execution recheck failed", exc_info=True)
            reason = "goal state unreadable"
        if reason:
            logger.info("Dropping a queued goal continuation for session %s: %s", sid, reason)
        return not reason

    async def _pause_gate(self, event: Any, source: Any, is_internal: bool) -> Optional[str]:
        """The emergency stop at the inbound handler: None lets the turn start, "" refuses it silently, else the
        notice for its sender. Internal events pass ``_hm_estop_gate``, so the goal's own are held here."""
        held = await self._hold_goal_turn(event, source)
        if held and getattr(event, "_absorbed_person_input", False):
            from gateway.goal_chain import shed_goal_prompt
            shed_goal_prompt(event)  # what is left is the person's message, gated as one
            held = is_internal = False
        if held:  # a typed /goal resume gets the notice, also where a person's reply passes; "": resumed since
            return "" if is_internal else self._hm_estop_gate(event, source, False, held=True) or ""  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        return self._hm_estop_gate(event, source, is_internal)  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin

    async def _goal_followup_dropped(self, event: Any, source: Any, session_id: str) -> bool:
        """True when the goal turn queued behind a running one must not run: its goal is gone, or the pause holds it."""
        runner = cast("GatewayRunner", self)
        return runner._is_goal_continuation_event(event) and (
            await self._hold_goal_turn(event, source, session_id)
            or not runner._goal_still_active_for_session(session_id, getattr(event, "_goal_round", None)))

    async def _hold_goal_turn(self, event: Any, source: Any, session_id: str | None = None) -> bool:
        """True when *event* is a turn the goal loop started and ``hermes pause`` is on: it must not start. Its
        prompt is kept on the goal for the idle scan to start after the resume, unless the goal no longer wants it."""
        from agent.estop import check_paused
        from gateway.session_automation import goal_wake_round
        from gateway.wake import GATEWAY_WAKE_META
        runner = cast("GatewayRunner", self)
        if (getattr(event, "metadata", None) or {}).get(GATEWAY_WAKE_META):
            return False  # a job result its sender labelled "goal" (``deliver_wake``): no turn of the loop's
        # An id names a goal wake only on an automation's own event: a person's may be the sender's (an email's Message-ID).
        if not (runner._is_goal_continuation_event(event)
                or getattr(event, "internal", False) and goal_wake_round(getattr(event, "message_id", None))[0]):
            return False
        if not check_paused("goal", logger):
            return False
        if getattr(event, "_goal_idle_wake", False):
            return True  # the scan gives a wake that started no turn back, so it is still due
        key = runner._session_key_for_source(source)
        sid = (session_id or await asyncio.to_thread(runner.session_store.peek_session_id, key)
               or (getattr(event, "metadata", None) or {}).get("gateway_session_id"))
        if not sid or not await self._goal_continuation_is_current(event, SimpleNamespace(session_id=sid, session_key=key)):
            return True
        prompt = event._goal_prompt if getattr(event, "_absorbed_person_input", False) else event.text
        if not prompt:
            return True

        def _keep() -> bool:
            from hermes_cli.goals import GoalManager, held_wakes
            return held_wakes.hold(GoalManager(session_id=sid), prompt, round_key=getattr(event, "_goal_round", None),
                                   from_loop=bool(getattr(event, "_goal_self_continuation", False)))

        async with runner._goal_session_lock(sid):
            kept = await runner._run_in_executor_with_context(_keep)
        if kept:
            logger.info("goal continuation for %s held by the emergency stop until `hermes resume`", sid)
        else:
            logger.warning("goal continuation for %s not kept for the resume: the goal changed or could not be saved", sid)
        return True

    async def _cancel_waiting_goal_wakes(self, session_key: str) -> None:
        from gateway.session_authorities import active_authority
        from gateway.session_automation import _route_owner, authority_persistence, queued_goal_wakes, withdraw_queued
        from gateway.session_detached import route_entry
        authority = active_authority(self)
        entry = route_entry(authority, session_key) if authority is not None else None
        if entry is None or (store := authority_persistence(authority)) is None:
            return
        rows = await asyncio.to_thread(store.admissions.list, session_id=_route_owner(authority, entry))
        for row in queued_goal_wakes(rows, session_key):
            await withdraw_queued(authority, row)

    async def _run_post_turn_hooks(
        self, *, agent_result: Any, source: Any, is_internal: bool, event: Any = None, goal_pin: Any = None,
        parts: tuple = ("goal continuation", "loop completion"), stop_epoch: int | None = None, touch: bool = True,
    ) -> None:
        """Run goal and loop bookkeeping after an agent turn returns."""
        from gateway.session_authorities import active_authority
        from gateway.session_viewer_automation import viewer_driven
        from gateway.platforms.base_post_delivery import turn_run_generation
        if viewer_driven(active_authority(self), getattr(source, "chat_id", None)):
            return  # the classic CLI viewer judges and continues through ``session.automation``
        final_text = self._final_text_for_post_turn_hooks(agent_result, event)
        setup_ended = getattr(event, "_setup_ended", False) is True
        if setup_ended:
            session_entry = event._ended_setup_entry
            if session_entry is None:
                # Adapter ticks have no durable queue watcher to release their claim.
                from types import SimpleNamespace
                sid = getattr(event, "_loop_session_id", None)
                if not (is_internal and sid and loop_tick_id(event)):
                    return
                session_entry = SimpleNamespace(session_id=sid)
        else:
            try:
                session_entry = await self.async_session_store.get_or_create_session(
                    source, touch_activity=touch and not is_internal,
                )
            except Exception as exc:
                logger.debug("post-turn session resolution failed: %s", exc)
                return
        # Blank failed turns still need goal failure accounting; blank successful turns can
        # reset that streak without judging. An in-flight /loop tick must always be settled. A failed
        # turn with text (a refusal: its folder is gone) is no evidence either (the TUI's hook skips it
        # the same way): the tick is released with no text, so a --until judge never grades it, and the
        # goal at most counts it as incomplete.
        failed = setup_ended or self._turn_failed()
        # A turn the user stopped is no evidence either: its text is the interruption notice, so
        # judging it re-admitted the continuation the user had just cancelled. The TUI's hook
        # skips interrupted turns the same way; nor is a stop a failure the goal should count.
        interrupted = self._turn_interrupted()
        no_evidence = failed or interrupted
        # The turn's tick claim; an unnamed internal wake (no message id) is None and may complete the
        # tick, any other turn ("") never does while a claim is held. A slash tick's turn carries an empty
        # claim: it was completed at dispatch.
        meta = getattr(event, "metadata", None) or {}
        unnamed = not getattr(event, "message_id", None) and LOOP_TICK_METADATA not in meta
        tick = loop_tick_id(event) or (None if is_internal and unnamed else "")
        hooks = [("loop completion", functools.partial(
            self._post_turn_loop_completion, turn_id=tick, no_evidence=no_evidence))]
        explicit_completed = (agent_result.get("completed") if isinstance(agent_result, dict)
                              else getattr(event, "_goal_turn_completed", None))
        from agent.turn_failure_copy import is_max_iteration_handoff

        completed = (explicit_completed is not False and not failed) or is_max_iteration_handoff(agent_result)
        unexecuted_wake = (getattr(event, "_goal_idle_wake", False) is True
                           and getattr(event, "_goal_execution_started", False) is not True)
        # The next boot resumes a turn the drain cut: judging it here would queue a continuation the
        # draining gateway refuses, and count the cut against the goal.
        cut_by_drain = (getattr(self, "_draining", False) is True
                        and getattr(event, "_goal_turn_interrupted", False) is True)
        if (not unexecuted_wake and not setup_ended and not interrupted and not cut_by_drain
                and ((final_text.strip() and not failed) or explicit_completed is not None)):
            hooks.insert(0, ("goal continuation", functools.partial(
                self._post_turn_goal_continuation, event=event, goal_pin=goal_pin, turn_completed=completed,
                stop_epoch=stop_epoch, user_message=_goal_reply(event, is_internal),
                turn_received_at=getattr(event, "_received_at", None))))
        for label, hook in hooks:
            if label not in parts:
                continue
            try:
                # Both hooks may defer a notice into this turn's post-delivery slot: each needs
                # the turn's generation or the chained bubble cleanup loses it.
                await hook(session_entry=session_entry, source=source,
                           final_response="" if no_evidence else final_text,
                           run_generation=turn_run_generation(event))
            except Exception as exc:
                logger.debug("%s hook failed: %s", label, exc)
        await self._publish_local_control(source, only_if_present=True)

    async def _publish_local_control(self, source: Any, *, only_if_present: bool = False) -> None:
        """A local (Desktop/Ink) session's goal or loop state just moved here: repaint its viewers' cards,
        whose loop countdown runs off the snapshot's ``next_due_at``."""
        if getattr(source, "platform", None) != Platform.LOCAL:
            return
        from gateway.session_authorities import active_authority
        from gateway.session_control_actions import publish_async
        await publish_async(active_authority(self), source.chat_id, only_if_present=only_if_present)

    @staticmethod
    def _turn_failed() -> bool:
        """Whether the owner recorded this turn's result as failed (``session_ingress`` captures it
        around ``_handle_message``; turns outside an owner capture nothing)."""
        return GatewayGoalsMixin._turn_result_flag("failed")

    @staticmethod
    def _turn_interrupted() -> bool:
        """Whether this turn was stopped (a person's Stop, ``/stop``, a restart) rather than answered:
        every stop path finishes with ``{interrupted: True, completed: False}``."""
        return GatewayGoalsMixin._turn_result_flag("interrupted")

    @staticmethod
    def _turn_result_flag(flag: str) -> bool:
        from gateway.session_results import execution_result
        captured = execution_result.get() or {}
        result = captured.get("terminal_result", captured.get("result"))
        return isinstance(result, dict) and bool(result.get(flag))

    @staticmethod
    def _final_text_for_post_turn_hooks(agent_result, event=None) -> str:
        """Text for /goal and /loop after a gateway turn. Streamed turns return None from
        _handle_message_with_agent (already_sent); the delivered reply is stashed on the event."""
        text = ""
        if isinstance(agent_result, dict):
            text = str(agent_result.get("final_response") or "")
        elif isinstance(agent_result, str):
            text = agent_result
        if text.strip():
            return text
        streamed = getattr(event, "_streamed_final_response", None)
        return streamed if isinstance(streamed, str) and streamed.strip() else text

    async def _post_turn_loop_completion(
        self, *, session_entry: Any, source: Any, final_response: str,
        run_generation: int | None = None, turn_id: str | None = None, no_evidence: bool = False,
    ) -> None:
        """Complete a /loop wakeup tick after a gateway turn. No-op unless a tick is in flight
        (``awaiting_response``, set when the wakeup was injected) and *turn_id* is its claim (None: an
        unnamed internal wake, which may complete it); applies the LOOP_COMPLETE marker
        / --until judge / caps and schedules the next tick for the idle wakeup watcher."""
        def _load():
            from hermes_cli.loops import LoopManager
            return lambda sid: LoopManager(session_id=sid)

        mgr = await self._post_turn_manager(session_entry, "loop completion", "loops", _load)
        state = mgr.state if mgr is not None else None
        if state is None or not state.awaiting_response:
            return
        if getattr(state, "queued_turn", "") and turn_id is not None and turn_id != state.queued_turn:
            return  # another turn (the reply the tick queued behind): only the tick's own turn completes it
        # The --until judge is a sync aux-LLM call — keep it off the event loop, but carry the
        # contextvars: a bare executor hop drops the profile HERMES_HOME override and secret scope,
        # so a served secondary's tick would be written into the DEFAULT profile's state.db.
        deferred = _LOOP_JUDGE_DEFER.get()
        decision = await self._run_in_executor_with_context(
            lambda: mgr.complete_tick(final_response or "", defer_judge=deferred is not None,
                                      no_evidence=no_evidence))
        if deferred is not None and decision.get("judge_pending"):
            deferred.append((mgr, decision["judge_pending"], final_response or "", source))
        msg = decision.get("message") or ""
        if msg and source is not None:
            await self._defer_goal_status_notice_after_delivery(source, msg, run_generation=run_generation)

    async def _post_turn_loop_judge(self, mgr: Any, pending: tuple, final_response: str, source: Any) -> None:
        """The --until judge for a tick settled before the send, run after it (t_d81971a0)."""
        from hermes_cli.loops import judge_until

        verdict, reason = await self._run_in_executor_with_context(judge_until, pending[0], final_response)
        decision = await self._run_in_executor_with_context(mgr.apply_until_verdict, pending, verdict, reason)
        msg = decision.get("message") or ""
        if msg and source is not None:
            await self._defer_goal_status_notice_after_delivery(source, msg)

    async def _release_dropped_queued_tick(self, sid: str, state: Any, now: float) -> None:
        """A tick queued behind a busy reply whose admission left the queue without running (cancelled
        with ``prompt.cancel``, refused) never reaches the post-turn hook: release its claim so the loop
        fires again. Only that claim: a loop set since then keeps its own."""
        turn_id = getattr(state, "queued_turn", "")
        if not turn_id or now - state.last_fired_at <= _QUEUED_TICK_GRACE_SECONDS:
            return
        from gateway.session_authorities import active_authority, admission_owner
        from gateway.session_persistence import authority_persistence
        from hermes_cli.loops import LoopManager
        authority = active_authority(self)
        if authority is None or (store := authority_persistence(authority)) is None:
            return

        def release():
            # The conversation's admissions, across compression and a local /new reset.
            if any(claim_of_identity(row.request_id) == turn_id
                   for row in store.admissions.list(session_id=admission_owner(authority, sid))):
                return  # still queued or running
            mgr = LoopManager(session_id=sid)
            if mgr.owns_tick(turn_id):
                mgr.abandon_tick()  # compare-and-set: a loop stopped or replaced since keeps its row

        await self._run_in_executor_with_context(release)

    def _loop_queues_behind_busy(self, state: Any) -> bool:
        """An interval loop (not a slash-command loop) queues behind a busy reply under a session authority."""
        return (state.mode == "interval" and not state.prompt.lstrip().startswith("/")
                and getattr(self, "session_authority", None) is not None)

    def _loop_route_source(self, route: dict, profile: Optional[str]) -> tuple[Any, Optional[str]]:
        """``(source, session_key)`` a gateway-owned loop's route resolves to (source None: unroutable)."""
        fields = {"platform": route.get("platform", ""), "chat_id": route.get("chat_id", ""),
                  **{k: route.get(k, "") for k in ("chat_type", "thread_id", "user_id", "user_name", "scope_id")},
                  "caller_reports_scope": True}  # only the source returned below is worth a warning
        source = self._build_process_event_source({"session_key": "", **fields})
        if source is None:
            return None, None
        if profile and not getattr(source, "profile", None):
            source.profile = profile  # session key + runtime scope of the injected turn
        session_key = None
        with suppress(Exception):
            session_key = self._session_key_for_source(source)
        if session_key:
            # The chat's persisted origin when the route has one, re-pinned by ``_restored_source``
            # like every other revival path, rather than the route snapshot alone.
            source = self._build_process_event_source({"session_key": session_key, **fields}) or source
            if fields["scope_id"] and not source.scope_id:
                # An origin saved without its scope is never replaced by later messages; the route has it.
                source = replace_source(source, scope_id=fields["scope_id"])
        # One line per chat: the watcher resolves a due loop every 5 s.
        warn_missing_scope(source, self.__dict__.setdefault("_loop_scope_warned", set()))
        return source, session_key

    def _orphaned_loop_source(self, sid: str, profile: Optional[str]) -> tuple[Any, Optional[str]]:
        """``(source, session_key)`` of the open chat that owns ``sid``'s route-less loop, ``(None, None)`` while
        it is not the gateway's. The routing entry's own restored origin and key are returned as they are, never
        rebuilt from route fields: a key carries more than a route does (Slack's ``scope_id``, a Discord
        auto-thread's prospective thread, a profile namespace), and a rebuilt one names a different chat.

        The classic CLI saves its ``/loop`` without a route (``GatewayLoopManager.set``) and fires it from its own
        idle hook. Once that CLI is gone (a closed terminal, a reboot) nothing fired it again: every other viewer
        showed it "due — waiting for idle" for good. The chat the routing index maps ``sid`` to owns it then, as
        ``run_heartbeat_restore`` does for heartbeats; a viewer still driving it keeps it, and a session that has
        ended (the CLI quit) keeps its loop dormant rather than waking a closed conversation.
        """
        from gateway.session_authorities import active_authority
        from gateway.session_viewer_automation import viewer_driven
        from hermes_cli.goals.manager import _get_session_db
        from persistence.core.identity import SessionId

        store = getattr(self, "session_store", None)
        entry = store.lookup_by_session_id(sid) if store is not None else None
        if entry is None or entry.suspended:
            return None, None
        if (source := self._restored_source(entry)) is None:  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            return None, None
        row = (db := _get_session_db()) and db.sessions.get(SessionId(sid))
        if row is None or row.ended_at is not None or viewer_driven(active_authority(self), source.chat_id):
            return None, None
        if profile and not getattr(source, "profile", None):
            source.profile = profile  # the injected turn's runtime scope, as ``_loop_route_source`` pins it
        return source, entry.session_key

    def _loop_tick_event(self, source: Any, wakeup: str, claim: Optional[str], sid: str, quiet: bool) -> Any:
        """The adapter-path tick turn: internal, carrying its claim token, and heartbeat-quiet when asked.
        A slash tick (completed at dispatch) carries ``""``: no claim to guard, and never another tick's."""
        event = self._synthetic_prompt_event(source, wakeup, internal=True, wake_kind="loop")
        if claim is not None:
            event.metadata = {**(event.metadata or {}), LOOP_TICK_METADATA: claim}
        if claim:
            event._loop_session_id = sid
        if quiet:
            event._heartbeat_session_id = sid  # heartbeat's quiet delivery (no typing, chrome or notices)
        return event

    async def _loop_wakeup_fire_one(
        self, sid: str, state: Any, now: float, warned_no_route: set, profile: Optional[str] = None,
    ) -> None:
        """Inject one due /loop wakeup into its session, applying every deferral rule. ``profile`` is
        the store being scanned (None = default); a ``profile`` persisted in the route wins."""
        from hermes_cli.loops import LoopManager, goal_blocks_loop_tick

        if not state.awaiting_response and now < state.next_due_at:
            return
        route = state.route or {}
        if route.get("platform") and route.get("chat_id"):
            # Off the loop (Aegis, 2026-09-23): the source resolver reads the session store, which
            # under 6+ live turns convoyed behind the writer lock and blocked the loop for 10-50 s.
            source, session_key = await self._run_in_executor_with_context(
                self._loop_route_source, route, route.get("profile") or profile)
        else:  # route-less: the classic CLI's, ours only once no viewer drives it and its chat is open
            source, session_key = await self._run_in_executor_with_context(  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                self._orphaned_loop_source, sid, profile)
        if source is None:
            return
        platform_name = getattr(source.platform, "value", source.platform)
        if state.awaiting_response:
            # A claimed tick: its turn is queued or running. Once the chat is idle, a claim whose turn
            # left the queue without running is released (a turn running now completes it itself).
            if not (session_key and session_key in self._running_agents):
                await self._release_dropped_queued_tick(sid, state, now)
            return
        # The restored source's receiving bot (a shared bot routing into a profile with its own keeps
        # answering through the bot it arrived on), else the loop's own profile's adapter, fail closed,
        # else the Relay fronting the platform: ``_delivery_adapter_for``, as heartbeats resolve it.
        # ``self.adapters`` is the default profile's: a secondary's wakeup must never borrow it.
        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            if sid not in warned_no_route:
                warned_no_route.add(sid)
                logger.debug(
                    "loop wakeup: no adapter for platform %r (session %s, profile %s)", platform_name, sid, profile,
                )
            return
        if session_key and self._stop_latched(session_key):
            return  # /stop latched: hold the tick (stays due) instead of firing it into the held queue

        def _load():
            # Both read state.db under the store's lock; a writer holding it would freeze the loop.
            return None if goal_blocks_loop_tick(sid) else LoopManager(session_id=sid)

        mgr = await self._run_in_executor_with_context(_load)
        if mgr is None or not mgr.is_due(now):
            return
        # An interval loop that comes due during a reply waits its turn behind it, as a heartbeat did:
        # under a session authority its tick is admitted into the durable FIFO now. A self-paced or
        # slash-command loop (and any loop without an authority, or on the in-process chat queue) waits for
        # the chat to go idle: it stays due and the next scan retries.
        busy = bool(session_key and session_key in self._running_agents)
        if busy and (chat_queue_in_process(self, source) or not self._loop_queues_behind_busy(mgr.state)):
            return
        from agent.estop import check_paused

        # Loop wakeups are injected as internal events, which bypass the inbound estop gate; without
        # this a `hermes pause` would still start agent turns. Not claiming the tick keeps it due.
        if check_paused("loop", logger):
            return
        # fire_tick()/complete_tick() are writes (BEGIN IMMEDIATE) taking the SessionDB writer lock; a slow
        # writer elsewhere holding it while the loop thread blocked froze the gateway until the watchdog
        # fired. The context-preserving executor keeps the profile HERMES_HOME override under multiplex.
        wakeup = await self._claim_off_loop(mgr.fire_tick, lambda w: w and mgr.abandon_tick())
        if not wakeup:
            return
        # The claim token fire_tick wrote (one compare-and-set write with the claim) names the tick's turn:
        # no other turn completes the tick, and a /loop stop or replace drops the claim and with it the turn.
        claim = getattr(mgr.state, "queued_turn", "") or None
        quiet = bool(getattr(mgr.state, "quiet", False))
        slash = wakeup.lstrip().startswith("/")
        # #85957: after the parent turn's event.complete the CLIENT owns the next turn on this stateless
        # surface. Persist the completion as a durable delivery row — never self-post it as a new role=user
        # prompt.
        # #85957: same client-owns-the-turn rule as the raw-key branch above — persist the completion as a
        # delivery row, never self-post it as a new role=user prompt.
        # After a restart nothing warmed this chat's Relay egress yet: the reply would be declined.
        self._prime_revived_route(adapter, source)
        try:
            logger.info(
                "loop wakeup #%s — injecting for %s chat=%s thread=%s",
                mgr.state.ticks_fired if mgr.state else "?",
                platform_name, source.chat_id, source.thread_id,
            )
            from gateway.session_automation import admit_route_wake
            if session_key and self._stop_latched(session_key):
                # /stop landed during the fire_tick hop: nothing ran, so roll the tick back (stays due).
                await self._run_in_executor_with_context(mgr.abandon_tick)
                return
            # Under a session authority the tick commits to the FIFO (never a classic turn beside an
            # admitted one); a slash-command loop is a command and keeps the command path.
            in_process = chat_queue_in_process(self, source)
            if slash or in_process or not await admit_route_wake(
                    self, adapter, source, wakeup, "loop-tick", request_id=claim,
                    heartbeat_session_id=sid if quiet else None):
                if busy:  # no committed input to queue behind yet: wait for idle (heartbeat's rule)
                    await self._run_in_executor_with_context(mgr.abandon_tick)
                    return
                if not await self._authorize_source_prepared(source, lambda: self._revived_sender_authorized(source, "loop", sid)):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                    await self._run_in_executor_with_context(mgr.abandon_tick)  # nothing ran; re-checked at the next interval
                    return
                # A slash tick is completed below while its command's turn is only spawned: its claim is
                # released by then, so the turn carries the empty one (the guard passes it, and its own
                # post-turn hook never completes a later tick's claim).
                event = self._loop_tick_event(source, wakeup, "" if slash else claim, sid, quiet)
                refused = []

                def _admit(key: str) -> bool:
                    # The /stop check above precedes the adapter's own awaits: re-check at the claim
                    # (same class as Prism eb13daf988ed).
                    if self._stop_latched(key):
                        refused.append(key)
                        return False
                    return True

                event._admission_check = _admit
                await adapter.handle_message(event)
                if refused:  # nothing ran: roll the tick back (stays due)
                    await self._run_in_executor_with_context(mgr.abandon_tick)
                    return
                if getattr(event, "_dead_home_diverted", False) is True:
                    # t_9aadce69: diverted, no turn will complete this tick: settle it here (else it stays
                    # awaiting_response and every later scan skips the loop).
                    await self._run_in_executor_with_context(functools.partial(mgr.complete_tick, "", no_evidence=True))
                    return
            # A slash tick is completed here, at dispatch (caps + scheduling): a pure command never reaches
            # the post-turn completion hook, and a skill's spawned turn reaches it with the empty claim.
            if slash:
                await self._run_in_executor_with_context(mgr.complete_tick, "")
        except Exception as exc:
            logger.warning("loop wakeup injection failed for %s: %s", sid, exc)
            with suppress(Exception):
                await self._run_in_executor_with_context(mgr.abandon_tick)
        # Viewers swap the countdown for "running now" (or re-anchor it after a slash tick settled).
        await self._publish_local_control(source)

    async def _loop_wakeup_watcher(self, interval: float = 5.0) -> None:
        """Fire due /loop wakeups for idle gateway sessions: a coarse ticker scans persisted loops
        (SessionDB ``loop:*`` rows) and injects each due prompt via the synthetic-message path.
        Deferrals: session running a turn (FIFO would race the live turn); active non-parked /goal
        (goal owns the idle boundary); no routing metadata (one-time warning).

        Multiplex: one gateway-wide task, so ``list_active_loops`` alone reads only the launch home's
        store — a ``/loop`` set from a secondary profile's chat would never fire. Every served
        profile's store is scanned under its own runtime scope (same shape as ``_handoff_watcher``),
        and each hit is fired against that profile's adapters."""
        from gateway.run import _async_profile_runtime_scope, _resolve_handoff_watch_scopes
        from gateway.run_idle_gates import profile_has_active_loop
        await asyncio.sleep(5)  # let platforms finish connecting
        warned_no_route: set = set()

        def _scope(profile_home):
            # profile_home None = the launch profile's own store; once the process multiplexes it
            # binds its own scope instead of running on ambient env (see _scope_or_null).
            if profile_home is not None:
                return _async_profile_runtime_scope(profile_home)
            from tui_gateway.launch_profile_policy import async_launch_profile_scope_if_multiplexed
            return async_launch_profile_scope_if_multiplexed()

        async def _scan_one_store(profile_name: Optional[str]) -> None:
            from hermes_cli.loops import list_active_loops

            # Warm once per scan: the scan reads every persisted loop and a cold cache would
            # run the state.db init on the loop thread before the first read.
            await self._warm_goals_session_db("loop wakeup")
            # Off-loop too: the read is lock-free under WAL but convoys on the writer lock without it.
            active_loops = await self._run_in_executor_with_context(list_active_loops)
            now = time.time()
            for sid, state in active_loops:
                await self._loop_wakeup_fire_one(sid, state, now, warned_no_route, profile_name)

        while self._running:
            try:
                # Multiplex resolution walks the filesystem off-loop; a stalled walk on the loop
                # trips the loop-liveness watchdog (exit 75).
                for profile_name, profile_home in await _resolve_handoff_watch_scopes(self):
                    # Idle gate (run_idle_gates): skip the scope entry when the profile's store holds
                    # no active loop. The root scan (None) is unscoped and stays cheap.
                    if profile_home is not None and not await self._run_in_executor_with_context(
                            profile_has_active_loop, profile_home):
                        continue
                    async with _scope(profile_home):
                        await _scan_one_store(profile_name)
            except Exception as exc:
                logger.debug("loop wakeup watcher error: %s", exc)
            await asyncio.sleep(interval)

    # ── /goal idle wakes (gateway safety net) ───────────────────────────

    async def _goal_idle_wake_watcher(self, interval: float = 15.0) -> None:
        """Start a turn for an IDLE session whose active /goal would otherwise sit until an unrelated
        message: a timed park whose deadline passed, a process park past its 30-min cap, or a quiet
        unparked goal (Claude-Code-style check-ins: ``goals.checkin_minutes`` (30), doubling to 4x,
        at most ``goals.max_idle_checkins`` (3) between real events; ``checkin_minutes: 0`` = off).
        The CLI has its own idle hook (``_maybe_resume_parked_goal``); this is the gateway's."""
        from gateway.run import _async_profile_runtime_scope, _resolve_handoff_watch_scopes
        await asyncio.sleep(5)  # let platforms finish connecting

        def _scope(profile_home):
            if profile_home is not None:
                return _async_profile_runtime_scope(profile_home)
            from tui_gateway.launch_profile_policy import async_launch_profile_scope_if_multiplexed
            return async_launch_profile_scope_if_multiplexed()

        while self._running:
            try:
                scopes = await _resolve_handoff_watch_scopes(self)
                for _profile_name, profile_home in scopes:
                    async with _scope(profile_home):
                        await self._goal_idle_wake_scan()
                if self._goal_orphan_gc_due():
                    await self._goal_orphan_gc(scopes, _scope)
            except Exception as exc:
                logger.debug("goal idle-wake watcher error: %s", exc)
            await asyncio.sleep(interval)

    # Hourly orphan GC (t_92fc3ff0) rides this watcher: no thread, no launchd job.
    _GOAL_ORPHAN_GC_INTERVAL_S = 3600.0

    def _goal_orphan_gc_due(self) -> bool:
        """At most once per ``_GOAL_ORPHAN_GC_INTERVAL_S`` (monotonic); the first tick runs."""
        now = time.monotonic()
        last = getattr(self, "_goal_orphan_gc_last", None)
        if last is not None and now - last < self._GOAL_ORPHAN_GC_INTERVAL_S:
            return False
        self._goal_orphan_gc_last = now
        return True

    async def _goal_orphan_gc(self, scopes, scope_cm) -> dict:
        """Retire (``orphaned``) active goals/loops whose session id no routed key holds and that
        were idle >= ``goals.orphan_gc_days`` (default 7; 0 = off; read under each profile's scope). Routing is the gateway-wide
        store, so a goal routed under ANY served profile is kept; each profile's own store is
        reaped under its scope. One INFO line per run, never a page."""
        from hermes_cli.goals import DEFAULT_ORPHAN_GC_DAYS, reap_orphaned_goals_and_loops

        totals = {"scanned": 0, "orphaned": 0, "loops": 0}
        store = getattr(self, "session_store", None)
        if store is None:
            return totals
        entries = await self._run_in_executor_with_context(store.list_sessions)
        routed = {e.session_id for e in entries if getattr(e, "session_id", None)}
        lookup = getattr(store, "lookup_by_session_id", None)

        def _is_routed_now(sid: str) -> bool:
            # Re-read inside each retiring write: a /resume or topic rebind that routes the session
            # after the snapshot above keeps its goal/loop. No lookup -> trust the snapshot.
            return sid in routed if lookup is None else lookup(sid) is not None

        ran = False
        for _profile_name, profile_home in scopes:
            async with scope_cm(profile_home):
                # Read per scope: each profile's own goals.orphan_gc_days governs its own store.
                gc_days = self._goal_int_setting("orphan_gc_days", DEFAULT_ORPHAN_GC_DAYS)
                if gc_days <= 0:
                    continue
                await self._warm_goals_session_db("goal orphan gc")
                counts = await self._run_in_executor_with_context(
                    functools.partial(reap_orphaned_goals_and_loops, routed, gc_days=gc_days,
                                      is_routed=_is_routed_now))
            ran = True
            for k in totals:
                totals[k] += counts.get(k, 0)
        if ran:
            logger.info("goal-gc: scanned=%d orphaned=%d loops=%d", totals["scanned"], totals["orphaned"], totals["loops"])
        return totals

    async def _goal_idle_wake_scan(self) -> None:
        from hermes_cli.goals import (
            DEFAULT_CHECKIN_MINUTES, DEFAULT_MAX_IDLE_CHECKINS, list_active_goal_session_ids,
        )

        checkin_minutes = self._goal_int_setting("checkin_minutes", DEFAULT_CHECKIN_MINUTES)
        max_checkins = self._goal_int_setting("max_idle_checkins", DEFAULT_MAX_IDLE_CHECKINS)
        await self._warm_goals_session_db("goal idle wake")
        sids = set(await self._run_in_executor_with_context(list_active_goal_session_ids))
        if not sids:
            return
        store = getattr(self, "session_store", None)
        if store is None:
            return
        entries = await self._run_in_executor_with_context(store.list_sessions)
        for entry in entries:
            if entry.session_id not in sids or entry.origin is None or getattr(entry, "suspended", False):
                continue
            try:
                await self._goal_idle_wake_one(entry, checkin_minutes, max_checkins)
            except Exception as exc:
                logger.debug("goal idle wake for %s failed: %s", entry.session_key, exc)

    def _stop_latched(self, session_key: str) -> bool:
        """True while the user's /stop holds automatic turns for this session (in-memory latch)."""
        try:
            return self._session_state(session_key).conversation.automatic_turns_paused is True
        except Exception:
            return False

    async def _drop_held_continuation(self, session_id: str, held: dict[str, Any] | None) -> None:
        if not held:
            return
        from hermes_cli.goals import GoalManager, held_wakes
        await self._run_in_executor_with_context(lambda: held_wakes.drop(GoalManager(session_id=session_id), held))  # ty: ignore[missing-attribute]  # GatewayRunner mixin

    async def _requeue_held_continuation(self, entry: Any, source: Any) -> None:
        """After a pause, put a local chat's held continuation back on its durable queue: the scan can start no
        turn there itself (no message handler). It leaves the goal only once it is on the queue, under its own id,
        so a gateway that dies in between neither loses it nor runs it twice."""
        from agent.estop import is_engaged
        from gateway.session_authorities import active_authority
        from gateway.session_viewer_automation import viewer_driven
        from hermes_cli.goals import GoalManager, held_wakes
        key, session_id = entry.session_key, entry.session_id
        if (getattr(self, "_draining", False) or key in getattr(self, "_running_agents", {}) or is_engaged()
                or getattr(entry, "user_stopped_at", None) is not None or self._stop_latched(key)
                or viewer_driven(active_authority(self), source.chat_id)):
            return
        async with self._goal_session_lock(session_id):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            held = await self._run_in_executor_with_context(lambda: held_wakes.owed(GoalManager(session_id=session_id)))  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            # The text as held: an edit since is put in when the turn starts (``_goal_continuation_is_current``).
            if held and await self._admit_goal_continuation(source, held["prompt"], held["round"], None, held["id"]):
                await self._drop_held_continuation(session_id, held)

    async def _goal_idle_wake_one(self, entry: Any, checkin_minutes: int, max_checkins: int, answer: Any = None) -> None:
        """Wake one idle session's goal when it is due. ``answer``: what the pre-turn probe said for it."""
        quick_key, session_id = entry.session_key, entry.session_id
        source = self._restored_source(entry)
        if source is None:
            return
        adapter = self._goal_wake_adapter(source)
        if adapter is None:
            if source.platform == Platform.LOCAL:
                await self._requeue_held_continuation(entry, source)
            return
        if getattr(self, "_draining", False):
            return  # no turn starts here any more, and a spooled wake leaves the chat idle: the next boot's tick sends it
        if (
            quick_key in getattr(self, "_running_agents", {})
            or quick_key in adapter._active_sessions
            or self._queue_depth(quick_key, adapter=adapter) > 0
        ):
            return  # busy: the running turn's own post-turn judge owns the next step
        if getattr(entry, "user_stopped_at", None) is not None or self._stop_latched(quick_key):
            return  # /stop latched: only a human turn resumes automatic work
        from agent.estop import check_paused, is_engaged
        max_turns = self._goal_max_turns_from_config()
        probe = self._goal_probe(session_id, source)

        def _wake():
            from hermes_cli.goals import GoalManager

            # Load inside the hop (SessionDB.get_meta waits on the db lock; never on the loop) and
            # under the session's goal lock: a /goal pause|clear that committed before this point is
            # what we read, so the save below cannot undo it.
            mgr = GoalManager(session_id=session_id, default_max_turns=max_turns)
            before = mgr.idle_wake_snapshot()
            prompt = mgr.idle_wake_prompt(checkin_minutes=checkin_minutes, max_checkins=max_checkins,
                                          probe=probe, answer=answer)
            after = mgr.idle_wake_snapshot()  # includes the exact row the wake saved
            return mgr, prompt, before, after

        from hermes_cli.goals import undo_idle_wake

        def _ineligible(key: str) -> bool:
            # A real message, a /goal command (it claims the active-session guard before waiting on the
            # goal lock) or /stop owns the next step; a drain that began meanwhile leaves it to the next boot.
            return (
                getattr(self, "_draining", False)
                or key in getattr(self, "_running_agents", {})
                or key in adapter._active_sessions
                or self._queue_depth(key, adapter=adapter) > 0
                or getattr(entry, "user_stopped_at", None) is not None
                or self._stop_latched(key)
                or is_engaged()
            )

        def _still_active() -> bool:
            # Strict (Prism 99ea851df13d): a failed read is not proof another writer ended the goal.
            try:
                return (mgr.reload(strict=True) is not None and mgr.is_active()
                        and mgr.state.idle_wake_attempt == after.get("idle_wake_attempt"))
            except Exception as exc:
                logger.debug("goal idle wake for %s: post-save reload failed: %s", quick_key, exc)
                return False

        def _refund() -> bool:
            # Compare-guarded: a no-op when another surface paused, cleared or replaced the goal.
            return undo_idle_wake(session_id, before, after)

        async with AsyncExitStack() as scopes:
            # The scope's files are read in a worker first: this runs on the event loop.
            await scopes.enter_async_context(prefetched_profile_scopes(
                [self._profile_scope_key_for_source(source)]))  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            scopes.enter_context(self._profile_scope_for_source(source))
            # The wake is an internal event: it skips the inbound emergency stop and allowlist, so both are checked
            # here, before the probe runs or the wake is claimed. Nothing claimed = still due later.
            if check_paused("goal", logger):
                def _hold():
                    from hermes_cli.goals import GoalManager, held_wakes
                    held_wakes.note_hold(GoalManager(session_id=session_id, default_max_turns=max_turns))

                async with self._goal_session_lock(session_id):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                    await self._run_in_executor_with_context(_hold)  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                return
            if source.chat_type == "dm" and not await self._authorize_source_prepared(  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
                    source, lambda: self._goal_dm_allowed(source, session_id)):
                return
            # The goal lock is held through admission, so a gateway /goal pause|clear cannot complete
            # while the adapter prepares the event (Discord awaits get_chat_info before claiming).
            async with self._goal_session_lock(session_id):
                def _give_back(result):
                    _mgr, _prompt, _before, _after = result
                    if _prompt:
                        undo_idle_wake(session_id, _before, _after)

                mgr, prompt, before, after = await self._claim_off_loop(_wake, _give_back)
                self._ask_goal_probe(session_id, mgr.probe_wanted, then=None if prompt else functools.partial(
                    self._goal_idle_wake_one, entry, checkin_minutes, max_checkins))
                if not prompt:
                    return
                event = None
                try:
                    # Writers outside this lock (CLI/TUI on the same session) may have ended the goal since
                    # the wake's save, or the re-read failed: give the wake back either way.
                    if not await self._run_in_executor_with_context(_still_active):
                        return
                    if _ineligible(quick_key):
                        return
                    logger.info(
                        "goal idle wake #%s for %s (session %s): %s", mgr.state.idle_wakes if mgr.state else "?",
                        quick_key, session_id, prompt.splitlines()[0][:80],
                    )
                    event = self._synthetic_prompt_event(
                        source, prompt, internal=True, wake_kind="goal",
                        wake_sub=_goal_idle_wake_sub(prompt, mgr, max_checkins))
                    event._goal_idle_wake = True
                    held = before.get("held_continuation")
                    if held and not after.get("held_continuation"):  # as the queued one was marked
                        event._goal_self_continuation = held["from_loop"]  # ty: ignore[missing-attribute]
                        event.metadata["wake_sub"] = "continue"
                    event.metadata["gateway_session_key"] = quick_key
                    def _admit(key: str) -> bool:
                        # Final eligibility check, run by the adapter at the claim itself (Prism
                        # eb13daf988ed): no await separates it from the session claim or queue.
                        return not _ineligible(key)

                    event._admission_check = _admit
                    await adapter.handle_message(event)
                finally:
                    # Adapter admission only spawns work: cap/route/lease refusal or cancellation
                    # can settle it without execution. Register even when handle_message itself
                    # was cancelled after spawning, and never await the turn under the goal lock.
                    processing = (
                        adapter._session_tasks.get(quick_key)
                        if getattr(event, "_gateway_accepted", False) else None
                    )
                    if processing is None:
                        # A dead-home diversion spends the check-in (t_9aadce69): refunded, it stays
                        # due and re-fires on every scan.
                        if not (getattr(event, "_goal_execution_started", False)
                                or getattr(event, "_dead_home_diverted", False)):
                            await asyncio.shield(self._run_in_executor_with_context(_refund))
                    else:
                        def _settled(_task):
                            if getattr(event, "_goal_execution_started", False):
                                return
                            refund = asyncio.create_task(self._run_in_executor_with_context(_refund))
                            adapter._background_tasks.add(refund)
                            refund.add_done_callback(adapter._background_tasks.discard)

                        processing.add_done_callback(_settled)
