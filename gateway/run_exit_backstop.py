"""Bounded exit once the gateway lifecycle has finished (#165416, #108729).

The entry points hard-exit after ``asyncio.run(start_gateway(...))`` returns, but ``asyncio.run``
itself can keep the loop alive after teardown: it cancels leftover tasks and joins the default
executor, where a platform SDK read blocked on a dead socket never finishes. The process then keeps
the host lock and the PID file, every supervised start is refused, and a SIGTERM only reaches the
gateway's stop handler, which has nothing left to stop. ``exit_after_teardown`` wraps the lifecycle
coroutine: once it ends, the exit is forced after a short grace, or at once on SIGTERM/SIGINT.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import os
import signal
import threading
import time
from concurrent.futures import Future, wait
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# asyncio.run's own cleanup (task cancellation, executor join) normally takes milliseconds.
POST_TEARDOWN_EXIT_GRACE_S = 10.0
# Bound on best-effort warning log + graceful cleanup before invoking os._exit directly (#165416).
POST_TEARDOWN_CLEANUP_TIMEOUT_S = 2.0


# ``time.monotonic()`` at which a supervisor-timed stop wants the process gone (its watchdog's deadline).
_exit_deadline: Optional[float] = None
# ... and the moment just before the supervisor's SIGKILL, up to which the exit's durable writes may still run.
_kill_deadline: Optional[float] = None


def exit_no_later_than(deadline: float, kill_deadline: Optional[float] = None) -> None:
    """Shorten the post-teardown grace so it ends by ``deadline``. A stop that finished at 48 s and then
    waited 10 s for a tool-kill thread it had left behind ran into launchd's SIGKILL at 60 s (t_f5560468).
    The time from there to ``kill_deadline`` goes to the exit's own cleanup, which fences queued message writes."""
    global _exit_deadline, _kill_deadline
    _exit_deadline, _kill_deadline = deadline, kill_deadline


def _default_grace() -> float:
    if _exit_deadline is None:
        return POST_TEARDOWN_EXIT_GRACE_S
    return min(POST_TEARDOWN_EXIT_GRACE_S, max(0.0, _exit_deadline - time.monotonic()))


def _default_cleanup_timeout() -> float:
    if _kill_deadline is not None:
        return max(0.0, _kill_deadline - time.monotonic())
    if all(write.done() for write in _shutdown_writes()):
        return POST_TEARDOWN_CLEANUP_TIMEOUT_S
    # No supervisor's clock: a write still running has what the stop's own watchdog had left.
    return max(POST_TEARDOWN_CLEANUP_TIMEOUT_S, _writes_deadline + _AFTER_TURN_RECORDS_S - time.monotonic())


# The stop's write of the rows of turns still in flight, and what names the turns it has not written yet.
_turn_records: Optional[tuple[Future, Callable[[], list[str]]]] = None
# The stop's transcript writes (or their recovery snapshots).
_transcript_writes: list[Future] = []
# Until when an exit with no kill deadline waits for either kind of write.
_writes_deadline: float = 0.0
# Kept back from the exit's cleanup bound for the log drain that follows the wait.
_AFTER_TURN_RECORDS_S = 1.0


def exit_after_turn_records(future: Future, missing: Callable[[], list[str]]) -> None:
    """Make the exit wait for ``future``: ``os._exit`` ends its thread mid-write, and nothing else joins it
    once the stop has given up on it (t_f5560468)."""
    global _turn_records
    _turn_records = (future, missing)


def exit_after_transcripts(writes: list[Future]) -> None:
    """Make the exit wait for ``writes`` too: one the stop went on without can be the only copy of a transcript."""
    _transcript_writes.extend(writes)


def shutdown_writes_may_run_until(deadline: float) -> None:
    """``deadline``: when the stop's watchdog would have ended the process, not the earlier one of a stop phase."""
    global _writes_deadline
    _writes_deadline = deadline


def _shutdown_writes() -> list[Future]:
    return [*_transcript_writes, *([] if _turn_records is None else [_turn_records[0]])]


def wait_for_shutdown_writes() -> None:
    """Wait for the transcripts and the turn rows as long as the exit's cleanup may run. Then say how many
    transcripts are still being written, and how many turns' rows nothing has acknowledged: the write is still
    running, it failed, or it finished without an answer for them. A late retry may still have written such a row."""
    started = time.monotonic()
    bound = max(0.0, _default_cleanup_timeout() - _AFTER_TURN_RECORDS_S)
    not_done = wait(_shutdown_writes(), timeout=bound).not_done
    if unwritten := len(not_done.intersection(_transcript_writes)):
        logger.warning("Exiting with %d transcript write(s) still running after a last %.1fs wait",
                       unwritten, time.monotonic() - started)
    if _turn_records is None:
        return
    future, missing = _turn_records
    pending = future in not_done
    error = None if pending or future.cancelled() else future.exception()
    unacknowledged = missing()
    if unacknowledged or error is not None:
        logger.warning("Exiting with %d in-flight turn(s) still unacknowledged after a last %.1fs wait (write %s): %s",
                       len(unacknowledged), time.monotonic() - started,
                       "still running" if pending else "failed" if error is not None else "over",
                       " ".join(unacknowledged) or "none", exc_info=error)


def _graceful_exit(code: int) -> None:
    from gateway.run import _exit_after_graceful_shutdown
    _exit_after_graceful_shutdown(code)


def _warn_lingering(grace: float, code: int) -> None:
    with suppress(Exception):
        lingering = sorted(t.name for t in threading.enumerate()
                           if not t.daemon and t is not threading.main_thread())
        logger.warning("Gateway teardown finished %.0fs ago but the process has not exited "
                       "(non-daemon threads: %s) — forcing exit %s", grace, lingering or "none", code)


def arm_post_teardown_exit(code: int, *, grace_s: Optional[float] = None,
                           hard_exit: Optional[Callable[[int], None]] = None,
                           cleanup_timeout_s: Optional[float] = None,
                           force_exit: Optional[Callable[[int], None]] = None) -> threading.Event:
    """Exit with ``code`` after ``grace_s`` unless ``asyncio.run`` has returned by then (it closes the
    loop, and the entry point exits on its own); set the returned event, or send SIGTERM/SIGINT while
    the loop still runs, to exit now."""
    now = threading.Event()
    grace = _default_grace() if grace_s is None else grace_s
    fallback_exit = os._exit if force_exit is None else force_exit
    try:
        loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def _fire() -> None:
        signalled = now.wait(grace)
        if loop is not None and loop.is_closed():
            return
        if hard_exit is not None:
            if not signalled:
                _warn_lingering(grace, code)
            hard_exit(code)
            return

        def _cleanup_and_exit() -> None:
            if not signalled:
                _warn_lingering(grace, code)
            _graceful_exit(code)

        try:
            # health: allow HX012 -- bounded cleanup helper before direct os._exit backstop; no profile I/O
            helper = threading.Thread(target=_cleanup_and_exit, daemon=True, name="gateway-post-teardown-cleanup")
            helper.start()
        except (RuntimeError, OSError):
            fallback_exit(code)
            return
        helper.join(timeout=_default_cleanup_timeout() if cleanup_timeout_s is None else cleanup_timeout_s)
        if helper.is_alive():
            fallback_exit(code)

    # health: allow HX012 -- process-wide hard-exit backstop intentionally independent of caller profile context
    threading.Thread(target=_fire, daemon=True, name="gateway-post-teardown-exit").start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        if loop is None:
            break
        try:
            loop.add_signal_handler(sig, now.set)  # windows-footgun: ok — NotImplementedError caught below
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # Windows, or off the main thread: the timer still bounds the exit there
    return now


async def exit_after_teardown(start: Callable[..., Awaitable[bool]], *args: Any, grace_s: Optional[float] = None,
                              hard_exit: Optional[Callable[[int], None]] = None, **kwargs: Any) -> bool:
    """Await ``start(*args, **kwargs)`` (``start_gateway``); when it ends, arm the bounded exit with
    the code it chose. Called lazily so a wrapper that never runs leaves no unawaited coroutine."""
    code = 1
    try:
        result = await start(*args, **kwargs)
        code = 0 if result else 1
        return result
    except SystemExit as exc:
        code = 0 if exc.code is None else exc.code if isinstance(exc.code, int) else 1
        raise
    except KeyboardInterrupt:
        code = 0
        raise
    finally:
        arm_post_teardown_exit(code, grace_s=grace_s, hard_exit=hard_exit)
