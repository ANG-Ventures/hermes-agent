"""The shutdown's kill sweep (tool subprocesses, terminal environments, browsers) for GatewayRunner.

Split out of ``gateway/run_shutdown.py``; bound onto ``GatewayRunner`` via ``GatewayShutdownMixin``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sys
import threading
from typing import Any, Callable, Optional

from gateway.shutdown_watchdog import describe_blocked_loop_thread

logger = logging.getLogger("gateway.run")


class GatewayToolSweepMixin:
    """The blocking sweep, its off-loop wrapper with a bounded wait, and the record of how far it got."""

    @staticmethod
    def _quiet_step(label: str, fn: Callable[[], Any]) -> Any:
        """Run one best-effort teardown step; a failure is debug-logged as ``"<label>: <exc>"``."""
        try:
            return fn()
        except Exception as _e:
            logger.debug("%s: %s", label, _e)
            return None

    @dataclasses.dataclass
    class _ToolSweep:
        """How far one ``_stop_kill_tool_subprocesses`` run got, for a caller that stops waiting for it."""

        left: list = dataclasses.field(default_factory=list)  # step labels; the first is the running one
        cron_jobs: list = dataclasses.field(default_factory=list)
        thread_id: Optional[int] = None

    @staticmethod
    def _stop_kill_tool_subprocesses(
        phase: str, *, keep_restart_durable: bool = False, sweep: Optional[GatewayToolSweepMixin._ToolSweep] = None,
    ) -> list:
        """Kill tool subprocesses + terminal envs + browsers; returns cron job IDs marked interrupted.

        Called twice: after a drain timeout (reclaim children before systemd SIGKILLs) and as a final
        catch-all. Best-effort; one failing subsystem cannot block the rest.

        ``keep_restart_durable`` (fork, t_1191e078): on the graceful path of a restart (in-band restart,
        or an unplanned supervisor SIGTERM such as ``launchctl kickstart -k`` that KeepAlive revives),
        durable ``notify_on_complete`` children survive and stay in the checkpoint; the next boot
        re-adopts them and delivers their result. A planned stop and the post-interrupt (drain-timeout)
        phase still kill all (#8202).
        """
        from gateway.run import _SHUTDOWN_CRON_MARK_LOCK_TIMEOUT_S

        sweep = sweep if sweep is not None else GatewayToolSweepMixin._ToolSweep()
        sweep.thread_id = threading.get_ident()

        def _count_step(fmt: str, fn: Callable[[], int]) -> None:
            n = fn()
            if n:
                logger.info(fmt, phase, n)

        def _kill_processes() -> None:
            from terminal_backends.process_registry import process_registry
            _keep = frozenset()
            if keep_restart_durable and phase == "final-cleanup":
                try:
                    _keep = process_registry.restart_durable_ids()
                    if _keep:
                        process_registry.hand_off_to_next_boot(_keep)
                except Exception as _e:
                    _keep = frozenset()  # never let the exemption skip the kill below
                    logger.debug("restart_durable_ids (%s) error: %s", phase, _e)
                if _keep:
                    logger.info(
                        "Shutdown (%s): keeping %d restart-durable background process(es) alive: %s",
                        phase, len(_keep), ", ".join(sorted(_keep)),
                    )
            # Host shutdown: kill even persist_on_release jobs or they become
            # PPID=1 orphans (#41225/#46778); an explicit source reaches them.
            _count_step(
                "Shutdown (%s): killed %d tool subprocess(es)",
                lambda: process_registry.kill_all(exclude_ids=_keep, source="gateway_shutdown"))

        def _mark_cron_interrupted() -> None:
            # kill_all() is global (no per-job-ID targeting): a cron job mid-dispatch loses its tool subprocess
            # and its agent thread may still emit a plausible response from truncated output — mark it
            # interrupted, never success. No-op when no cron job is in flight. See #60432.
            # Before the kill (t_b54c69c5): the job IDs are what the stop sends its interrupt notices from, and
            # a hung kill left behind by the stop never got here. The next boot sends no such notice: it replays
            # a marked one-shot, pages #alerts for an unmarked agent run, and says nothing of a recurring run
            # marked late.
            from cron.scheduler import mark_running_jobs_interrupted
            # Bounded fence wait (fork, t_8d085477): the job's own thread holds its fire fence across
            # delivery, and that delivery waits on THIS event loop — an unbounded wait here was a
            # cross-thread deadlock broken only by the delivery future's 60s timeout.
            _interrupted = mark_running_jobs_interrupted(
                f"Gateway shutdown ({phase}) killed the job's tool subprocess before the run finished.",
                lock_timeout=_SHUTDOWN_CRON_MARK_LOCK_TIMEOUT_S,
                replay_marker=True,
            )
            if _interrupted:
                logger.warning(
                    "Shutdown (%s): marked %d in-flight cron job(s) interrupted: %s",
                    phase, len(_interrupted), ", ".join(_interrupted),
                )
            sweep.cron_jobs = list(_interrupted or [])

        def _interrupt_delegations() -> None:
            from agent.subagents.background import interrupt_all as _interrupt_async
            _count_step(
                "Shutdown (%s): interrupted %d background delegation(s)",
                # recoverable=True (fork): records marked for boot-scan re-dispatch, not dropped.
                lambda: _interrupt_async(
                    reason=f"gateway shutdown ({phase})", recoverable=True, lock_timeout=0.1,
                ),
            )

        def _cleanup_environments() -> None:
            from terminal_backends.lifecycle import cleanup_all_environments
            cleanup_all_environments()

        def _cleanup_browsers() -> None:
            from browser.session_lifecycle import cleanup_all_browsers
            cleanup_all_browsers()

        def _cleanup_fork_browsers() -> None:
            # The fork keeps its own browser tools beside upstream's (parity slice 2, ruling R1).
            from tools.browser_tool_lifecycle import cleanup_all_browsers
            cleanup_all_browsers()

        steps = (
            ("mark_running_jobs_interrupted", _mark_cron_interrupted),
            ("process_registry.kill_all", _kill_processes),
            ("async interrupt_all", _interrupt_delegations),
            ("cleanup_all_environments", _cleanup_environments),
            ("cleanup_all_browsers", _cleanup_browsers),
            ("cleanup_all_browsers (fork tools)", _cleanup_fork_browsers),
        )
        sweep.left = [label for label, _fn in steps]
        for label, fn in steps:
            GatewayToolSweepMixin._quiet_step(f"{label} ({phase}) error", fn)
            sweep.left.pop(0)
        return sweep.cron_jobs

    @staticmethod
    async def _stop_kill_tool_subprocesses_off_loop(
        phase: str, *, keep_restart_durable: bool = False, timeout: Optional[float] = None,
    ) -> list:
        """Run _stop_kill_tool_subprocesses in a worker thread; returns cron job IDs marked interrupted.

        ``kill_all`` fans out into per-target ``kill_process`` calls that do blocking work
        (registry checkpoint disk I/O, ``subprocess.run`` for systemd scopes, sandbox exec),
        so running the sweep inline would monopolize the gateway event loop (#116327).
        Offloaded with ``asyncio.to_thread`` — the loop's default executor, deliberately NOT
        the gateway-owned ``self._executor``, which ``_stop_quiesce_and_close_session_dbs``
        drains right after this phase. Phase order is preserved: callers await this before
        cron notices / adapter teardown. If the surrounding stop task is cancelled while the
        worker runs, the thread is left to finish on its own; the thread-based shutdown
        watchdog remains the hard backstop.

        ``timeout`` (``_tool_sweep_timeout``): past it the stop goes on without the sweep, which keeps
        running in its thread, and one warning names what it had not finished. Without it one hung step
        holds the stop until the watchdog ends the process (t_b3762cd4).
        """
        sweep = GatewayToolSweepMixin._ToolSweep()
        worker = asyncio.ensure_future(asyncio.to_thread(
            GatewayToolSweepMixin._stop_kill_tool_subprocesses, phase, keep_restart_durable=keep_restart_durable,
            sweep=sweep,
        ))
        done, _pending = await asyncio.wait({worker}, timeout=timeout)
        if done:
            return worker.result()
        terminal_tool = sys.modules.get("tools.terminal_tool")
        logger.warning(
            "Shutdown (%s): tool kill still running after %.1fs, going on without it: in %s at %s; not started: %s; "
            "%d terminal environment(s) left",
            phase, timeout, sweep.left[0] if sweep.left else "startup",
            describe_blocked_loop_thread(sweep.thread_id)[0], ", ".join(sweep.left[1:]) or "none",
            len(getattr(terminal_tool, "_active_environments", ())),
        )
        return list(sweep.cron_jobs)
