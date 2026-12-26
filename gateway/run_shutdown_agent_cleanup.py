"""What a stop does for each interrupted agent (transcript flush, turn row, hooks, memory), within its leash.

Split out of ``gateway/run_shutdown.py``; bound onto ``GatewayRunner`` via ``GatewayShutdownMixin``.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import operator
import time
from concurrent.futures import Future
from contextlib import suppress
from contextvars import copy_context
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger("gateway.run")

# Least time the stop itself waits for the rows of turns still in flight (the exit waits for the rest), and for a
# transcript that changed.
_TURN_RECORD_MIN_S = 1.0


def halfway_to(deadline: Optional[float]) -> Optional[float]:
    """The moment half of what is left before ``deadline`` is gone, so the phases after this one still run."""
    now = time.monotonic()
    return None if deadline is None else now + max(0.0, deadline - now) / 2


class GatewayAgentCleanupMixin:
    """Transcript flush and bounded finalize/cleanup of the agents a stop leaves behind."""

    def _cleanup_agent_resources(self, agent: Any) -> None:
        """Best-effort cleanup for temporary or cached agent instances."""
        if agent is None:
            return
        with suppress(Exception):
            if hasattr(agent, "shutdown_memory_provider"):
                # Drain queued memory writes BEFORE teardown: shutdown_all() gives the single serialized
                # worker only ~5s and cancels the rest, so a /reset or rotation could drop writes and the
                # next session loads stale memory (#73297). Bounded, like the CLI exit path; never blocks.
                # The teardown claim comes first: a /new that stops waiting on this job evicts the agent,
                # and that soft release must leave extraction + provider shutdown to us.
                _mm = getattr(agent, "_memory_manager", None)
                if _mm is not None:
                    with suppress(Exception):
                        _mm.claim_teardown(session_end=True)
                    with suppress(Exception):
                        _mm.flush_pending(timeout=10)
                # Pass the real transcript so ``on_session_end`` hooks don't see the empty default.
                # ``_session_messages`` may be absent on ``object.__new__`` test stubs, hence getattr (#15165).
                session_messages = getattr(agent, "_session_messages", None)
                if isinstance(session_messages, list):
                    agent.shutdown_memory_provider(session_messages)
                else:
                    agent.shutdown_memory_provider()
        # Close tool resources (sandboxes, browser daemons, background processes, httpx clients).
        with suppress(Exception):
            if hasattr(agent, "close"):
                agent.close()
        # Auxiliary async clients live in a process-global cache created from worker threads; drop
        # entries whose event loop is dead so httpx transports don't accumulate across turns.
        with suppress(Exception):
            from agent.auxiliary_client import cleanup_stale_async_clients
            cleanup_stale_async_clients()

    @staticmethod
    def _flush_agent_transcript_at_shutdown(agent: Any) -> bool:
        """Persist an in-flight transcript before teardown.

        A force-interrupted agent may never reach finalize_turn (the only mid-turn flush), so its
        tool rounds would vanish on resume. Idempotent; gracefully finished agents re-flush nothing.
        False when the store did not take it: then a recovery snapshot is kept, and it is worth another try.
        """
        from gateway.run_shutdown import _log_suppressed
        with _log_suppressed(logging.DEBUG, "Shutdown transcript flush failed: %s"):
            # Persist any in-flight transcript to the SQLite session store before teardown (#13121). An
            # agent forcibly interrupted by the drain-timeout escalation may never reach
            # ``turn_finalizer.finalize_turn`` (the only place that flushes the turn to state.db) — e.g. it
            # was blocked in a tool call that did not abort within the post-interrupt grace window. Its
            # in-flight tool rounds live only in the in-memory ``_session_messages`` (refreshed per tool
            # round in ``conversation_loop`` but never written to SQLite mid-turn), so the immediate
            # pre-restart turn is silently dropped from ``load_transcript()`` on resume. Flushing here
            # closes that gap; the resume_pending / fresh-tool-tail branches in
            # ``_handle_message_with_agent`` already expect a transcript whose tail may be a pending tool
            # result.
            _flush = getattr(agent, "_flush_messages_to_session_db", None)
            _session_messages = getattr(agent, "_session_messages", None)
            if not (callable(_flush) and isinstance(_session_messages, list) and _session_messages):
                return True
            # Strip empty-response retry scaffolding from the tail first (as ``_persist_session``
            # does) so a resumed turn doesn't replay synthetic recovery nudges. On a copy: the turn may still
            # be running, and between the check of the tail and its pop it can put a real row there.
            _session_messages = list(_session_messages)
            _strip = getattr(agent, "_drop_trailing_empty_response_scaffolding", None)
            if callable(_strip):
                with suppress(Exception):
                    _strip(_session_messages)
            try:
                if _flush(_session_messages) is not False:
                    return True
                raise RuntimeError("the session store refused the rows")  # it answers False, e.g. when it is locked
            except Exception as _flush_err:
                # Transcript could not be persisted (e.g. FTS/SQLite corruption): dump the live history
                # to a JSON recovery snapshot rather than lose it. Non-fatal.
                logger.warning(
                    "Shutdown transcript flush failed (%s); preserving %d in-memory message(s) to recovery snapshot",
                    _flush_err, len(_session_messages), exc_info=True,
                )
                from gateway.shutdown_flush import flush_agent_history_to_file
                flush_agent_history_to_file(getattr(agent, "session_id", None), _session_messages)
        return False

    def _flush_and_note(self, agent: Any, flushed: dict[int, list[Any]]) -> None:
        """Flush ``agent``'s transcript and, unless that failed, note in ``flushed`` the messages it had."""
        messages = getattr(agent, "_session_messages", None)
        seen = list(messages) if isinstance(messages, list) else []  # before the flush: a later message counts as new
        if self._flush_agent_transcript_at_shutdown(agent) is not False:
            flushed[id(agent)] = seen

    async def _flush_changed_transcripts(self, agents: list[Any], flushed: dict[int, list[Any]],
                                         deadline: Optional[float]) -> bool:
        """Flush what is not in ``flushed`` yet or changed since: an interrupted turn can still record a tool round
        while the stop is busy with another agent. Off the loop, so a write that stalls costs no more than
        ``deadline`` allows, and each on a thread of its own, so it (or its recovery snapshot) holds back no other.
        The exit waits for one still running then (``run_exit_backstop.wait_for_shutdown_writes``).
        False when they could not be handed to threads."""
        from gateway.run_exit_backstop import exit_after_transcripts

        def _changed(agent: Any) -> bool:
            messages = getattr(agent, "_session_messages", None)
            seen = flushed.get(id(agent))
            # By identity, not by count: a real row can take the place of a retry marker.
            return isinstance(messages, list) and (
                seen is None or len(messages) != len(seen) or any(map(operator.is_not, messages, seen)))

        changed = [agent for agent in agents if _changed(agent)]
        if not changed:
            return True

        bound: float = self._FINALIZE_TIMEOUT_S  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        if deadline is not None:
            bound = min(bound, max(_TURN_RECORD_MIN_S, deadline - time.monotonic()))
        try:
            pool = self._get_or_create_pool("_transcript_flush_executor")  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
            writes = [pool.submit(copy_context().run, self._flush_and_note, agent, flushed) for agent in changed]
            exit_after_transcripts(writes, deadline)
            await asyncio.wait([asyncio.wrap_future(write) for write in writes], timeout=bound)
        except Exception:  # e.g. the process can start no more threads
            logger.warning("Shutdown: flushing the transcripts off the loop failed", exc_info=True)
            return False
        if missed := sum(map(_changed, changed)):
            logger.warning("Shutdown: %d of %d transcript(s) may miss their last messages after a flush of at most %.1fs",
                           missed, len(changed), bound)
        return True

    @staticmethod
    async def _clean_up_until(deadline: Optional[float], label: str, steps: list[Callable[[], Awaitable[Any]]]) -> int:
        """Run ``steps`` one after the other until ``deadline`` (``time.monotonic()``, None: no bound). The step
        running then is left to its worker thread and the rest are skipped; one warning says how many.
        Returns how many finished.

        Each step has a bound of its own (10 s, 30 s), but nothing bounded their sum: 15 interrupted agents
        ran the stop into the watchdog before any adapter was closed (t_f5560468). A skipped agent loses
        its session-end hooks and memory flush, as it did when the watchdog ended the process."""
        from gateway.run_adapters import GatewayAdapterLifecycleMixin
        for done, step in enumerate(steps):
            if deadline is None:
                await step()
                continue
            left = deadline - time.monotonic()
            task = asyncio.ensure_future(step()) if left > 0 else None
            if task is None or not await GatewayAdapterLifecycleMixin._wait_or_detach(task, left):
                logger.warning("Shutdown phase: %s out of time, %d of %d done; going on without the rest",
                               label, done, len(steps))
                return done
            await task
        return len(steps)

    def _start_turn_records(self, active_agents: dict[str, Any]) -> Optional[Future]:
        """Start writing the rows of the turns still in flight, on the thread kept for it. The exit waits for
        that thread too (``run_exit_backstop.wait_for_shutdown_writes``), so a slow write outlives the stop."""
        agents = self._abandonable_agents(active_agents)  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        if not agents:
            return None
        from agent.turn_finalizer import emit_abandoned_session_ends, in_flight_turn_ids
        from gateway.run_exit_backstop import exit_after_turn_records

        owners: list[tuple[Any, str]] = []
        recorded: list[str] = []
        in_flight_turn_ids(agents, owners=owners)
        reason = "gateway_restart" if getattr(self, "_restart_requested", False) else "gateway_shutdown"
        # The hook chain can price an unaccepted billed call (a model-metadata fetch): never on the loop.
        pool = self._get_or_create_pool("_turn_record_executor")  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        future = pool.submit(copy_context().run, emit_abandoned_session_ends, agents, reason, recorded)
        # A turn that finishes by itself writes its own row; only an acknowledged one counts.
        exit_after_turn_records(future, lambda: sorted(
            turn_id for agent, turn_id in owners
            if turn_id not in recorded and getattr(agent, "_session_end_row_turn_id", None) != turn_id))
        return future

    async def _await_turn_records(self, future: Future, timeout: Optional[float]) -> None:
        bound: float = self._FINALIZE_TIMEOUT_S  # ty: ignore[unresolved-attribute]  # GatewayRunner mixin
        bound = bound if timeout is None else min(timeout, bound)
        done, _pending = await asyncio.wait([asyncio.wrap_future(future)], timeout=bound)  # never cancels it
        if not done:
            logger.warning("Shutdown: in-flight turns still being recorded after %.1fs; going on, "
                           "the exit waits for the rest", bound)
        elif (exc := future.exception()) is not None:
            logger.warning("Shutdown: recording the in-flight turns failed", exc_info=exc)
        elif emitted := future.result():
            logger.info("Shutdown: recorded %d in-flight turn(s) as interrupted", emitted)

    async def _finalize_shutdown_agents(self, active_agents: dict[str, Any], *, deadline: Optional[float] = None) -> int:
        """``deadline`` (``time.monotonic()``): when adapter teardown must be over. The transcripts are always
        flushed, and again if they changed by the agent's own cleanup, or without one before this returns. The turn
        rows may use all that is left, the per-agent hooks and cleanup half of the rest.
        Returns how many agents got their hooks and cleanup."""
        # Fork: turns still in flight here (drain + interrupt-settle expired while blocked in a
        # provider stream or a tool) never return from run_conversation before the process exits,
        # so on_session_end never fires and Blackbox keeps their turn_api_calls with no turns row.
        # Record them as interrupted now; finished turns are skipped by the per-turn emitted marker.
        # Started before the transcript flushes, which can use up their bound: a stalled one must not cost the rows.
        records = None
        try:
            records = self._start_turn_records(active_agents)
        except Exception:
            logger.warning("Shutdown: could not start recording the in-flight turns", exc_info=True)
        flushed: dict[int, list[Any]] = {}
        if not await self._flush_changed_transcripts(list(active_agents.values()), flushed, deadline):
            for agent in active_agents.values():  # on the loop then: better than not at all
                self._flush_and_note(agent, flushed)
        if records is not None:
            await self._await_turn_records(
                records, None if deadline is None else max(_TURN_RECORD_MIN_S, deadline - time.monotonic()))

        async def _finalize_one(session_key: str, agent: Any) -> None:
            await self._flush_changed_transcripts([agent], flushed, deadline)
            # Off-loop + bounded: plugin on_session_finalize hooks can do arbitrary synchronous work
            # (e.g. a full-session trace export) — same hang class as the memory provider below.
            messages = await self._finalize_session_off_loop(  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                session_id=getattr(agent, "session_id", None), platform="gateway", reason="shutdown",
                session_key=session_key,
            )
            try:  # adapters are still connected here (teardown runs after this loop)
                await self._deliver_session_end_messages(messages, session_key=session_key)  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            except Exception:
                logger.debug("Session-end plugin message delivery failed for %s", session_key, exc_info=True)
            # Off-loop + bounded: a wedged memory provider here used to hang the whole shutdown so
            # SIGTERM never completed.
            await self._cleanup_agent_resources_off_loop(agent, context="shutdown finalize", session_key=session_key)  # ty: ignore[missing-attribute]  # GatewayRunner mixin

        done = await GatewayAgentCleanupMixin._clean_up_until(
            halfway_to(deadline), "agent cleanup",
            [functools.partial(_finalize_one, key, agent) for key, agent in active_agents.items()])
        # The agents without a finished cleanup.
        await self._flush_changed_transcripts(list(active_agents.values())[done:], flushed, halfway_to(deadline))
        return done
