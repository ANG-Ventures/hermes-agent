"""Out-of-loop shutdown and event-loop liveness backstops.

A frozen asyncio loop takes every asyncio-based recovery path down with it, and launchd/systemd
KeepAlive only restarts a *dead* process. Hence: (1) an OS-thread shutdown watchdog that dumps
stacks and ``os._exit``s past ``restart_drain_timeout + grace``; (2) a heartbeat file at
``<HERMES_HOME>/state/gateway.heartbeat`` so supervisors can tell "process alive" from "loop
frozen"; (3) a lifetime thread watchdog that hard-exits when the loop is too frozen to run its
own callbacks; (4) a self-rescheduling floor timer that keeps the selector timeout finite."""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import itertools
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

# Top-level, not lazy: at fire time the host may be thrashing, and a first import reads disk.
from gateway.lifecycle_ledger import sample_memory, sample_oom_kills, sample_pressure_stall
from gateway.memory_status import PRESSURE_CRITICAL, _mb, classify_pressure
from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE
from hermes_cli._startup_fast import project_root_str
from hermes_constants import get_hermes_home, get_process_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# Extra leash beyond ``agent.restart_drain_timeout`` so a slow-but-progressing drain survives.
# Matches the issue #66892 suggested hardening.
DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S = 60.0
DEFAULT_HEARTBEAT_INTERVAL_S = 30.0
DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S = 5.0
DEFAULT_LOOP_WATCHDOG_INTERVAL_S = 30.0
DEFAULT_LOOP_WATCHDOG_TIMEOUT_S = 10.0
# 3 sustained misses (~90-120s of loop block) escalate; stays tight because the heartbeat write is
# off-loop. Slow loops tune gateway.loop_watchdog_* in config.yaml.
# The false-positive class that motivated raising this (the watchdog's own on-loop heartbeat fsync stalling
# the loop it monitors) is fixed at the root by the off-loop heartbeat write + two-witness probe (#90502),
# so the default stays tight for genuine wedges.
DEFAULT_LOOP_WATCHDOG_MAX_STRIKES = 3
# Host-starvation classification for a missed-probe escalation.
#
# Exit 75 is the right answer for a WEDGED loop (deadlock / synchronous block):
# the process cannot recover itself and a supervised restart does. It is the
# wrong answer for a loop that is merely STARVED of CPU, because the replacement
# process contends for the same starved host — measured 2026-09-20, when runaway
# CPU burners drove load to 538 on 32 cores, the watchdog exited 75 twice, and
# launchd relaunched into a 12-minute boot with all four adapters timing out
# simultaneously. The self-kill converted a slow-but-alive gateway into a dead
# one. Both failures present identically at the probe, so the classification has
# to be explicit.
#
# ``load1 > max(factor * ncpu, floor)`` is the starvation predicate. The
# absolute floor keeps a small host (2-4 cores) from being declared starved at a
# load that is merely busy, and the factor is tunable via
# ``gateway.liveness_starvation_load_factor``.
DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR = 2.0
LIVENESS_STARVATION_LOAD_FLOOR = 8.0
# A starved hold is bounded: after this much CONTINUOUS starvation with no
# successful probe, exit 75 anyway. Past this point the distinction stops
# mattering — whatever it is, it is not resolving on its own.
DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S = 900.0
# Liveness-kill forensics (log lines, memory sample, dump, stamp, log drain) run in a worker the kill
# waits on for at most _FIRE_FORENSICS_BUDGET_S; inside it the memory sample gets at most
# _FIRE_SAMPLE_BUDGET_S so a stalled procfs read still leaves time for the dump and stamp (#148527).
_FIRE_FORENSICS_BUDGET_S = 5.0
_FIRE_SAMPLE_BUDGET_S = 2.0
_DECISION_LOCK_S = 0.1  # commit-vs-stand-down lock: held only for a flag check
# Bound on the pre-``os._exit`` drain of the async file-log queue (both watchdogs).
_LOG_DRAIN_S = 1.0
# Thread and frame counts for the stderr copy's Python-rendered stacks, the same counts faulthandler
# stops at: that copy then grows with these caps, not with how many threads the gateway runs. The
# file copy's Python-rendered section has the frame cap only.
_STDERR_STACK_THREADS = 100
_STDERR_STACK_FRAMES = 100
_HEARTBEAT_RELATIVE = ("state", "gateway.heartbeat")
_WATCHDOG_DUMP_RELATIVE = ("logs", "gateway-shutdown-watchdog.log")


def _coerce_float(value: Any, default: float, floor: float = 0.0) -> float:
    """``max(float(value), floor)``, or ``default`` when not coercible."""
    try:
        return max(float(value), floor)
    except (TypeError, ValueError):
        return default


class _LoopFloorTimerHandle:
    """Cancelable owner for the currently scheduled selector floor timer."""
    def __init__(self, loop: asyncio.AbstractEventLoop, interval: float):
        self._loop, self._interval, self._cancelled = loop, interval, False
        self._timer: Optional[asyncio.TimerHandle] = None
        self._tick()

    def _tick(self) -> None:
        if not self._cancelled:
            self._timer = self._loop.call_later(self._interval, self._tick)

    def cancel(self) -> None:
        self._cancelled = True
        if self._timer is not None:
            self._timer.cancel()


_REPO_ROOT = project_root_str()


def describe_blocked_loop_thread(thread_ident: Optional[int]) -> tuple[str, str]:
    """Return ``(site, stack)`` for the thread running the event loop.

    ``site`` is ``path:line func`` of the innermost frame under the repo root
    (``unknown`` if none); ``stack`` is the formatted stack (last 30 frames).
    Pure in-process frame walk (``sys._current_frames``) — no signals, no
    external profiler. Never raises.
    """
    try:
        frame = sys._current_frames().get(thread_ident) if thread_ident else None
        if frame is None:
            return "unknown", "(loop thread frame unavailable)"
        # Walk the frames directly. traceback.extract_stack/format_list go
        # through linecache (a stat and a source read per file), and this runs
        # in the HARD-EXIT watchdog, where a stuck disk must not block the exit
        # (C5 #34, PR #969). Names and line numbers need no I/O.
        frames = []
        while frame is not None:
            frames.append((frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
            frame = frame.f_back
        frames.reverse()
        site = "unknown"
        for fn, lineno, name in frames:
            fn = fn or ""
            if fn.startswith(_REPO_ROOT) and "/site-packages/" not in fn and "/.venv/" not in fn:
                rel = os.path.relpath(fn, _REPO_ROOT)
                site = f"{rel}:{lineno} {name}"
        stack = "".join(f'  File "{fn}", line {lineno}, in {name}\n'
                        for fn, lineno, name in frames[-30:])
        return site, stack
    except Exception:
        return "unknown", "(loop thread stack capture failed)"


def _log_blocked_loop_site(thread_ident: Optional[int], blocked_s: float) -> Optional[str]:
    """Log the blocked loop and return its site for the terminal stamp."""
    try:
        site, stack = describe_blocked_loop_thread(thread_ident)
        logger.error(
            "PHASE=event_loop_blocked source=liveness_watchdog seconds=%d site=%s",
            int(blocked_s),
            site,
        )
        logger.error(
            "PHASE=event_loop_blocked source=liveness_watchdog loop-thread stack:\n%s",
            stack,
        )
        return site
    except Exception:
        return None


# Bound on draining the async log queue after the pre-exit hook, before os._exit.
_PRE_EXIT_LOG_DRAIN_S = 0.5


def _log_unfinished_pre_exit(
    worker: threading.Thread, waited_s: float, report: Optional[Callable[[], str]]
) -> None:
    """The pre-exit hook outlived its bound: say how far it got and where it is stuck. Never raises."""
    try:
        try:
            progress = report() if report is not None else "no progress report"
        except Exception as exc:
            progress = f"progress report failed: {exc!r}"
        site, stack = describe_blocked_loop_thread(worker.ident)
        logger.critical(
            "PHASE=watchdog_pre_exit_timeout waited=%.1fs, exiting without it: %s; "
            "hook stuck at %s; hook-thread stack:\n%s",
            waited_s,
            progress,
            site,
            stack,
        )
    except Exception:
        pass


class _LoopLivenessWatchdogHandle:
    def __init__(self, stop_event: threading.Event, thread: threading.Thread):
        self._stop_event = stop_event
        self.stop, self.join, self.is_alive = stop_event.set, thread.join, thread.is_alive


def _load_denominator(ncpu: Optional[int] = None) -> str:
    """House load denominator ``24c·32t`` (Ace ruling 2026-10-12). Never raises: this runs on exit paths."""
    try:
        from hermes_platform.host.facts import load_denominator

        return load_denominator(ncpu)
    except Exception:
        return f"{ncpu or os.cpu_count() or '?'}t"


def _host_load_suffix() -> str:
    """Return ``load1=<x> ncpu=<n>`` for the missed-probe CRITICAL.

    A wedged event loop and a starved one produce the SAME watchdog symptom,
    and the log line alone could not tell them apart — the 2026-09-20 incident
    (a kanban worker's runaway busy-loops at load 538 on 32 cores) read as a
    gateway deadlock for 55 minutes. Attaching the host's 1-minute load average
    and CPU count makes the next occurrence self-diagnosing.

    Best-effort by construction: this runs on a path that is about to hard-exit,
    so a platform without ``os.getloadavg`` (Windows) reports ``unknown`` rather
    than raising and costing us the diagnostic dump.
    """
    try:
        load1 = f"{os.getloadavg()[0]:.2f}"  # admission-lint: not-a-decider diagnostic text for the dump
    except (OSError, AttributeError, IndexError):
        load1 = "unknown"
    try:
        ncpu = str(os.cpu_count() or "unknown")
    except Exception:
        ncpu = "unknown"
    return f"load1={load1} ncpu={ncpu} (load {load1} tasks / {_load_denominator()})"


def _sample_host_load() -> tuple[Optional[float], Optional[int]]:
    """Return ``(load1, ncpu)``, either element ``None`` when unavailable.

    Best-effort by construction: this runs on a path that may be about to
    hard-exit, so a platform without ``os.getloadavg`` (Windows) reports
    ``None`` rather than raising and costing us the diagnostic dump. An
    unavailable load average classifies as WEDGED — absence of evidence for
    starvation must not create a hold.
    """
    try:
        load1: Optional[float] = float(os.getloadavg()[0])  # admission-lint: not-a-decider liveness-miss classifier, gates no work
    except (OSError, AttributeError, IndexError, TypeError, ValueError):
        load1 = None
    try:
        ncpu: Optional[int] = os.cpu_count()
    except Exception:
        ncpu = None
    return load1, ncpu


class _LivenessMissDecision:
    """What the watchdog should do about one escalated missed-probe run."""

    __slots__ = ("action", "phase", "starved_since", "strikes")

    def __init__(
        self,
        *,
        action: str,
        strikes: int,
        phase: Optional[str],
        starved_since: Optional[float],
    ):
        self.action = action  # "exit" | "hold"
        self.strikes = strikes
        self.phase = phase
        self.starved_since = starved_since


def evaluate_liveness_miss(
    *,
    strikes: int,
    strikes_limit: int,
    load1: Optional[float],
    ncpu: Optional[int],
    load_factor: float,
    starved_since: Optional[float],
    now: float,
    max_hold_s: float,
) -> _LivenessMissDecision:
    """Classify an escalated missed-probe run as starved (hold) or wedged (exit).

    Pure function so the decision is testable without generating real load —
    generating load on the host is the incident this guards against.
    """
    try:
        factor = float(load_factor)
        if not (factor > 0) or factor != factor or factor == float("inf"):
            factor = DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR
    except (TypeError, ValueError):
        factor = DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR

    starved = False
    if load1 is not None and load1 == load1:  # not NaN
        cores = ncpu if isinstance(ncpu, int) and ncpu > 0 else 1
        threshold = max(factor * cores, LIVENESS_STARVATION_LOAD_FLOOR)
        starved = load1 > threshold  # admission-lint: not-a-decider liveness-miss classifier (hold vs exit), gates no work

    if not starved:
        return _LivenessMissDecision(
            action="exit", strikes=strikes, phase=None, starved_since=None
        )

    began = starved_since if starved_since is not None else now
    try:
        ceiling = float(max_hold_s)
    except (TypeError, ValueError):
        ceiling = DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S
    if now - began >= ceiling:
        return _LivenessMissDecision(
            action="exit",
            strikes=strikes,
            phase="liveness_starved_giveup",
            starved_since=began,
        )

    # Hold: back the counter off to one below the limit so the next HEALTHY
    # probe clears it outright and the next MISSED one re-evaluates rather than
    # the hold silently swallowing every future miss.
    return _LivenessMissDecision(
        action="hold",
        strikes=max(strikes_limit - 1, 0),
        phase="liveness_starved",
        starved_since=began,
    )


def _format_starvation_line(
    phase: str,
    *,
    load1: Optional[float],
    ncpu: Optional[int],
    strikes: int,
    held_s: float,
) -> str:
    load_txt = f"{load1:.2f}" if load1 is not None else "unknown"
    ncpu_txt = str(ncpu) if ncpu else "unknown"
    return (
        f"PHASE={phase} load1={load_txt} ncpu={ncpu_txt} strikes={strikes} "
        f"held_s={held_s:.1f} load=\"{load_txt} tasks / {_load_denominator(ncpu)}\""
    )


def _arm_loop_floor_timer(
    loop: asyncio.AbstractEventLoop, interval: float = DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S
) -> _LoopFloorTimerHandle:
    """Keep at least one timer pending so selector waits remain bounded."""
    iv = _coerce_float(interval, 0.0)
    return _LoopFloorTimerHandle(loop, iv if iv > 0 else DEFAULT_LOOP_FLOOR_TIMER_INTERVAL_S)


def start_loop_liveness_watchdog(
    loop: asyncio.AbstractEventLoop, *, probe_interval: float = DEFAULT_LOOP_WATCHDOG_INTERVAL_S,
    probe_timeout: float = DEFAULT_LOOP_WATCHDOG_TIMEOUT_S,
    max_strikes: int = DEFAULT_LOOP_WATCHDOG_MAX_STRIKES,
    starvation_load_factor: float = DEFAULT_LIVENESS_STARVATION_LOAD_FACTOR,
    starvation_max_hold_s: float = DEFAULT_LIVENESS_STARVATION_MAX_HOLD_S,
    exit_code: int = GATEWAY_SERVICE_RESTART_EXIT_CODE,
    pre_exit: Optional[Callable[[], None]] = None,
    pre_exit_timeout: float = 10.0,
    pre_exit_report: Optional[Callable[[], str]] = None,
) -> Optional[_LoopLivenessWatchdogHandle]:
    """Start an out-of-loop watchdog that hard-exits after missed probes. The caller
    (``GatewayRunner._start_loop_liveness_guards``) enforces the ``gateway.loop_watchdog: false``
    opt-out.

    ``pre_exit`` runs on a daemon thread right before the hard exit, bounded
    by ``pre_exit_timeout`` (the gateway records its in-flight turns there,
    r31 G). It must not need the event loop, which is wedged by definition.
    If it is still running at the bound, one CRITICAL line carries
    ``pre_exit_report()`` and the hook thread's stack (t_7bc6400c).
    """
    stop_event = threading.Event()
    # The thread a post-mortem has to read first is the loop's own. ``BaseEventLoop`` records it
    # while the loop runs, and this starter runs on the loop thread, so its own ident covers the
    # mock and not-yet-running cases.
    loop_thread_id = getattr(loop, "_thread_id", None)
    if not isinstance(loop_thread_id, int):
        loop_thread_id = threading.get_ident()

    def _watchdog() -> None:
        strikes = 0
        starved_since: Optional[float] = None
        while not stop_event.wait(timeout=probe_interval):
            probe_event = threading.Event()
            try:
                loop.call_soon_threadsafe(probe_event.set)
            except RuntimeError:  # normally closed loop: nothing left to backstop
                return
            except Exception:
                logger.debug("Failed to schedule gateway loop liveness probe", exc_info=True)
                return
            deadline = time.monotonic() + probe_timeout
            while not stop_event.is_set():  # poll so a stop() mid-wait is honoured within ~50ms
                remaining = deadline - time.monotonic()
                if remaining <= 0 or probe_event.wait(timeout=min(remaining, 0.05)):
                    break
            else:
                return
            if probe_event.is_set():
                strikes = 0
                starved_since = None
                continue
            if stop_event.is_set():  # re-checked before each irreversible step: a late stop() wins
                return
            strikes += 1
            if strikes < max_strikes:
                continue
            if stop_event.is_set():
                return

            # Classify BEFORE exiting. A starved host is not a wedge, and a
            # supervised restart cannot fix it — see the constants above.
            load1, ncpu = _sample_host_load()
            decision = evaluate_liveness_miss(
                strikes=strikes,
                strikes_limit=max_strikes,
                load1=load1,
                ncpu=ncpu,
                load_factor=starvation_load_factor,
                starved_since=starved_since,
                now=time.monotonic(),
                max_hold_s=starvation_max_hold_s,
            )
            starved_since = decision.starved_since
            if decision.action == "hold":
                # The structured line IS the page: this module has no alert
                # channel of its own, and inventing one on a path that must
                # stay allocation-light and never raise would be worse than
                # the log the fleet's log watchers already read.
                try:
                    logger.critical(
                        "Gateway event loop missed %d consecutive liveness "
                        "probes, but the HOST is starved, not the loop wedged; "
                        "HOLDING instead of exiting %d (a restart would contend "
                        "for the same CPU). %s",
                        strikes,
                        exit_code,
                        _format_starvation_line(
                            "liveness_starved",
                            load1=load1,
                            ncpu=ncpu,
                            strikes=strikes,
                            held_s=max(
                                time.monotonic() - (starved_since or time.monotonic()),
                                0.0,
                            ),
                        ),
                    )
                except Exception:
                    pass
                strikes = decision.strikes
                continue

            starved_line = None
            if decision.phase == "liveness_starved_giveup":
                starved_line = _format_starvation_line(
                    "liveness_starved_giveup",
                    load1=load1,
                    ncpu=ncpu,
                    strikes=strikes,
                    held_s=max(time.monotonic() - (starved_since or time.monotonic()), 0.0),
                )
            if _run_liveness_forensics(stop_event, strikes=strikes, exit_code=exit_code,
                                       probe_interval=probe_interval, probe_timeout=probe_timeout,
                                       loop_thread_id=loop_thread_id, loop=loop, starved_line=starved_line,
                                       pre_exit=pre_exit, pre_exit_timeout=pre_exit_timeout,
                                       pre_exit_report=pre_exit_report):
                _hard_exit(exit_code)
    thread = threading.Thread(target=_watchdog, daemon=True, name="gateway-loop-liveness-watchdog")
    try:
        thread.start()
    except Exception:
        logger.debug("Failed to start gateway loop liveness watchdog", exc_info=True)
        return None
    return _LoopLivenessWatchdogHandle(stop_event, thread)


def _run_liveness_forensics(stop_event: threading.Event, *, strikes: int, exit_code: int,
                            probe_interval: float, probe_timeout: float,
                            loop_thread_id: Optional[int] = None,
                            loop: Optional[asyncio.AbstractEventLoop] = None,
                            starved_line: Optional[str] = None,
                            pre_exit: Optional[Callable[[], None]] = None, pre_exit_timeout: float = 10.0,
                            pre_exit_report: Optional[Callable[[], str]] = None) -> bool:
    """Log, sample, dump, stamp and drain in one daemon worker the kill waits on for at most
    ``_FIRE_FORENSICS_BUDGET_S`` (plus the ``pre_exit`` hook's own budget and its drain), so a
    Python-level stall (wedged log handler, stalled disk) costs the forensics, not the exit (#148527).  Returns False when a ``stop()`` won the race against
    the worker's commit point (the caller stands down); True otherwise, including when the worker
    stalled or could not start and no ``stop()`` arrived.  ``starved_line`` marks a kill that ends
    an expired starvation hold (fork).  Never raises."""
    decided = threading.Lock()  # commit vs stand-down: exactly one wins; no I/O while held
    committed = False

    def work() -> None:
        nonlocal committed
        with contextlib.suppress(Exception):
            if starved_line is not None:
                logger.critical(
                    "Gateway event loop starvation hold exceeded its ceiling with no successful "
                    "probe; exiting with code %d anyway. %s", exit_code, starved_line)
            else:
                logger.critical(
                    "Gateway event loop missed %d consecutive liveness probes; host %s; dumping all thread "
                    "stacks and exiting with code %d so the service supervisor can restart it.",
                    strikes, _host_load_suffix(), exit_code)
        site = _log_blocked_loop_site(loop_thread_id, strikes * (probe_interval + probe_timeout))
        memory = _sample_fire_memory()  # bounded, never raises; {} when sampling failed or stalled
        # File + stderr: a console-less launcher (Windows .vbs login item) discards stderr, so a
        # liveness death used to leave no stack anywhere (#120356, #91097).
        _write_watchdog_dump(
            get_shutdown_watchdog_dump_path(), delay_s=probe_timeout * strikes,
            snapshot={"strikes": strikes, "probe_interval_s": probe_interval, **memory},
            event="loop_liveness_watchdog_fired", loop_thread_id=loop_thread_id, loop=loop)
        if pre_exit is not None:
            if stop_event.is_set():
                return
            # The hook keeps its whole budget, and the drain below runs only once its outcome is
            # final: the hook's own last line, or the timeout line. A drain stops the log listener,
            # so any line logged after it is lost (t_7bc6400c).
            worker = _run_bounded_worker(pre_exit, "loop-watchdog-pre-exit", pre_exit_timeout)
            if worker is not None and worker.is_alive():
                _log_unfinished_pre_exit(worker, pre_exit_timeout, pre_exit_report)
        with decided:
            if stop_event.is_set():  # the last stand-down point
                return
            committed = True  # from here the kill happens
        # A liveness restart is our decision, not a pending deploy's. The
        # shutdown watchdog, by contrast, only finishes an existing stop.
        if exit_code == GATEWAY_SERVICE_RESTART_EXIT_CODE:
            with contextlib.suppress(Exception):
                from gateway.fork_ext.unclean_restart_notice import record_in_band_restart
                record_in_band_restart("loop_liveness_watchdog", detail="event loop blocked")
        # Stamp before the drain: the stamp is what the next boot reads, the drain only flushes logs.
        _mark_exited_quietly(exit_code, "loop_liveness_watchdog",
                             host_memory_pressure=memory.get("host_memory_pressure"), blocked_site=site)
        _drain_log_queue_quietly(drain_s)

    drain_s = _LOG_DRAIN_S if pre_exit is None else _PRE_EXIT_LOG_DRAIN_S
    budget = _FIRE_FORENSICS_BUDGET_S + (0.0 if pre_exit is None else pre_exit_timeout + drain_s)
    # A worker that cannot even be built still leaves the exit to the decision below.
    _run_bounded_worker(work, "gateway-liveness-forensics", budget)
    # Bounded: a worker descheduled inside the critical section must not hold up the kill.  When
    # the decision can't be taken, exit; standing down needs the lock, so the worker can't stamp
    # a process that keeps running.
    if not decided.acquire(timeout=_DECISION_LOCK_S):
        return True
    try:
        return committed or not stop_event.is_set()
    finally:
        decided.release()


def _sample_fire_memory() -> dict[str, Any]:
    """Run :func:`_liveness_memory_snapshot` in a short-lived daemon worker and wait at most
    ``_FIRE_SAMPLE_BUDGET_S``; return whatever snapshot it published by then (``{}`` if none), so
    the kill proceeds even when procfs or a log handler stalls.  Never raises."""
    out: dict[str, Any] = {}
    _run_bounded_worker(lambda: _liveness_memory_snapshot(out), "gateway-liveness-memory-sample",
                        _FIRE_SAMPLE_BUDGET_S)
    return dict(out.get("snapshot") or {})


def _run_bounded_worker(target: Callable[[], None], name: str, timeout: float) -> Optional[threading.Thread]:
    """Run ``target`` in a named daemon thread, wait at most ``timeout`` for it and return it.  Building or
    starting a thread allocates, so on a starved host either can raise: the caller then goes on
    without the worker.  No logging: the kill must not wait on a handler.  Never raises."""
    with contextlib.suppress(MemoryError, RuntimeError):
        worker = threading.Thread(target=target, daemon=True, name=name)
        worker.start()
        worker.join(timeout)
        return worker
    return None


def _liveness_memory_snapshot(out: dict[str, Any]) -> None:
    """Publish fresh host-memory evidence ``{mem, psi, host_memory_pressure}`` as
    ``out["snapshot"]``, then, at critical pressure only, log one ERROR line saying a restart may
    not help.  Sampled in the watchdog's worker from procfs, not read from the heartbeat, which the
    wedged loop has left stale by at least the strike window.  The line prints the gateway's own
    RSS because the gateway itself may be the hog.  Never raises (#148527)."""
    try:
        mem = sample_memory()
        psi = sample_pressure_stall()
        pressure = classify_pressure(mem.get("mem_available_kib"), mem.get("mem_total_kib"))
        out["snapshot"] = {"mem": mem, "psi": psi, "host_memory_pressure": pressure}
        if pressure != PRESSURE_CRITICAL:
            return
        mib = [_mb(mem.get(key)) for key in ("mem_available_kib", "mem_total_kib", "rss_kib")]
        logger.error(  # ERROR, not CRITICAL: the kill itself is the one CRITICAL line
            "Host memory pressure is critical at the liveness-watchdog kill (MemAvailable %s MiB "
            "of %s MiB, gateway RSS %s MiB, PSI memory full avg10=%s): a restart frees only the "
            "gateway's own memory; if other processes hold the rest, the next gateway will be "
            "starved the same way.",
            *("n/a" if value is None else value for value in mib),
            psi.get("memory", {}).get("full_avg10", "n/a"))
    except Exception:
        with contextlib.suppress(Exception):
            logger.debug("Fire-time memory snapshot failed", exc_info=True)


def _drain_log_queue_quietly(timeout: float = _LOG_DRAIN_S) -> None:
    """Bounded flush of the async file-log queue so queued lines land before ``os._exit`` skips
    atexit.  Never raises."""
    with contextlib.suppress(Exception):
        from hermes_logging import drain_log_queue
        drain_log_queue(timeout=timeout)


def _hard_exit(exit_code: int) -> None:
    """``os._exit`` skips every cleanup: SIGKILL in-flight foreground commands first, they run in their
    own process group and would outlive the gateway, reparented to init."""
    # Only if already imported: a first import on a thrashing host could stall the kill, and a
    # process that never imported it has no foreground children to reap.
    base = sys.modules.get("terminal_backends.environment_foreground")
    if base is not None:
        with contextlib.suppress(Exception):
            base.kill_live_foreground_processes(now=True)
    os._exit(exit_code)


def _mark_exited_quietly(exit_code: int, reason: str, *, host_memory_pressure: Optional[str] = None,
                         blocked_site: Optional[str] = None) -> None:
    """Best-effort terminal stamp on BOTH lifecycle records before ``os._exit`` skips teardown:
    the lifecycle ledger (so the next boot names the watchdog, not SIGKILL/OOM) and
    ``gateway_state.json`` (so ``hermes gateway status`` and every other reader of that file stop
    seeing ``running`` for a process the watchdog killed — #113372). The runtime-status write goes
    LAST: it is the record housekeeping refreshes, so nothing may overwrite it after we stamp it."""
    with contextlib.suppress(Exception):
        from gateway.lifecycle_ledger import mark_exited
        mark_exited(exit_code, reason=reason, host_memory_pressure=host_memory_pressure, blocked_site=blocked_site)
    with contextlib.suppress(Exception):  # os._exit skips atexit: stamp the exit-metrics marker now
        from hermes_cli.observability.shared_metrics_process import stamp_exit
        stamp_exit("watchdog")
    with contextlib.suppress(Exception):
        from gateway.status import write_runtime_status
        # Only the supervisor-restart code asserts a restart; other codes leave the recorded
        # operator intent (a restart-drain that wedged is still a requested restart) untouched.
        restart = {"restart_requested": True} if exit_code == GATEWAY_SERVICE_RESTART_EXIT_CODE else {}
        write_runtime_status(
            gateway_state="degraded", exit_reason=reason, wait_timeout=0.25, **restart)


def _process_hermes_home() -> Path:
    """HERMES_HOME for process-level identity files (ignore profile overrides)."""
    return get_process_hermes_home() if os.environ.get("HERMES_HOME", "").strip() else get_hermes_home()


def _home(home: Optional[Path]) -> Path:
    return home if home is not None else _process_hermes_home()


def get_loop_heartbeat_path(home: Optional[Path] = None) -> Path:
    return _home(home).joinpath(*_HEARTBEAT_RELATIVE)


def get_loop_tick_socket_path(home: Optional[Path] = None, pid: Optional[int] = None) -> Path:
    """``<HERMES_HOME>/state/gateway.loop-tick.<pid>.sock`` — PID-suffixed so a stale node from a
    dead process is never mistaken for this gateway's witness. Served by the loop itself
    (``_tick_socket_handler``), so an answer proves the loop dispatches; the heartbeat cannot.

    Served by the gateway loop itself (see ``_tick_socket_handler``): an answer is direct proof that the
    loop is dispatching, which is exactly the property the heartbeat file lost when its write moved off-loop
    (#90502).
    """
    pid = int(pid if pid is not None else os.getpid())
    return _home(home) / "state" / f"gateway.loop-tick.{pid}.sock"


def get_shutdown_watchdog_dump_path(home: Optional[Path] = None) -> Path:
    return _home(home).joinpath(*_WATCHDOG_DUMP_RELATIVE)


def _thread_name(ident: Optional[int]) -> Optional[str]:
    """Name of the live thread with this ident, or None once it has exited."""
    return next((thread.name for thread in threading.enumerate() if thread.ident == ident), None)


def write_loop_heartbeat(
    *, pid: Optional[int] = None, start_time: Optional[float] = None,
    home: Optional[Path] = None, extra: Optional[dict[str, Any]] = None) -> Path:
    """Atomically rewrite the loop-liveness heartbeat file; never raises.
    ``start_time`` (process start, epoch seconds) lets supervisors detect PID reuse."""
    path = get_loop_heartbeat_path(home)
    payload: dict[str, Any] = {"pid": int(pid if pid is not None else os.getpid()),
                               "updated_at": datetime.now(UTC).isoformat(),
                               "monotonic": time.monotonic()}
    if start_time is not None:
        payload["start_time"] = float(start_time)
    with contextlib.suppress(Exception):  # after an unclean death this is the last memory record
        if mem := sample_memory():
            payload["mem"] = mem
    with contextlib.suppress(Exception):  # lets the next boot see kernel OOM-kill activity after this life
        if oom := sample_oom_kills():
            payload["oom"] = oom
    if extra:
        payload.update(extra)
    try:
        atomic_json_write(path, payload, indent=None)
    except Exception:
        logger.debug("Failed to write gateway loop heartbeat", exc_info=True)
    return path


def resolve_shutdown_watchdog_delay(
    drain_timeout: float, *, grace_s: float = DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S) -> float:
    """Return the wall-clock leash for the shutdown watchdog thread."""
    grace = _coerce_float(grace_s, DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S)
    return _coerce_float(drain_timeout, 0.0) + grace


def _format_asyncio_tasks(
    loop: Optional[asyncio.AbstractEventLoop], *, frame_limit: int = 12
) -> str:
    """Coroutine stacks of every task on ``loop``, for the watchdog dump.

    faulthandler shows threads only: when the loop thread is idle in
    ``select()`` the dump cannot say WHICH await the stop path is parked on
    (3 of the 8 force-exits of 2026-09-24/25 looked exactly like that,
    t_8d085477). Called from the watchdog thread while the loop is either
    wedged or idle; reading task frames cross-thread is racy but read-only,
    and a set mutating under iteration is retried, then reported.
    """
    if loop is None:
        return "(no loop registered)\n"
    tasks = None
    for _ in range(5):
        try:
            tasks = list(asyncio.all_tasks(loop))
            break
        except RuntimeError:
            continue
    if tasks is None:
        return "(asyncio.all_tasks kept changing under iteration)\n"
    lines = [f"{len(tasks)} task(s)"]
    for task in tasks:
        try:
            coro = task.get_coro()
            name = getattr(coro, "__qualname__", None) or repr(coro)
            lines.append(f"Task {task.get_name()!r} coro={name} done={task.done()}")
            for frame in task.get_stack(limit=frame_limit):
                code = frame.f_code
                lines.append(
                    f"  File \"{code.co_filename}\", line {frame.f_lineno} "
                    f"in {code.co_name}"
                )
        except Exception as exc:  # pragma: no cover - diagnostics only
            lines.append(f"  (task inspection failed: {exc!r})")
    return "\n".join(lines) + "\n"


def _write_watchdog_dump(dump_path: Path, *, delay_s: float, snapshot: Optional[dict[str, Any]],
                         event: str = "shutdown_watchdog_fired",
                         loop_thread_id: Optional[int] = None,
                         loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
    """Best-effort metadata + all-thread stack dump before hard-exit: the file copy via
    faulthandler plus ``loop``'s task stacks (``_format_asyncio_tasks``) and every thread rendered in Python
    (``_format_thread_stacks``), then the stderr copy, rendered in Python and capped.

    ``loop_thread_id`` names the monitored event loop's thread, whose own stack is written before
    the all-threads dump: that dump does not say which thread runs the loop, which is the first
    thing a post-mortem of a liveness death needs.
    """
    header: dict[str, Any] = {"event": event, "pid": os.getpid(), "delay_s": delay_s,
                              "fired_at": datetime.now(UTC).isoformat(), "snapshot": snapshot or {}}
    loop_section = ""
    if loop_thread_id is not None:
        header["monitored_loop_thread_id"] = loop_thread_id
        header["monitored_loop_thread_name"] = _thread_name(loop_thread_id)
        loop_section = _format_loop_thread_section(loop_thread_id)
    with contextlib.suppress(OSError):  # unwritable dir: skip only the file copy, stderr still runs
        dump_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception), open(dump_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(header, default=str) + "\n" + loop_section)
        fh.flush()
        fh.write("--- faulthandler dump (all threads) ---\n")
        fh.flush()
        try:
            faulthandler.dump_traceback(file=fh, all_threads=True)
        except Exception:
            fh.write("(faulthandler.dump_traceback failed)\n")
        fh.write("--- asyncio tasks ---\n")
        try:
            fh.write(_format_asyncio_tasks(loop))
        except Exception:
            fh.write("(asyncio task dump failed)\n")
        fh.flush()
        # faulthandler stops at 100 threads, newest first: the four shutdown dumps of 2026-12-24 all missed
        # the thread that hung (t_b3762cd4).
        fh.write(_format_thread_stacks(limit=None))
        fh.write("--- end dump ---\n")
        fh.flush()
    with contextlib.suppress(Exception):  # stderr too: journald/launchd get it if disk is wedged
        # The loop section goes to stderr as well: with the disk wedged, journald/launchd keep only
        # this copy.
        sys.stderr.write(f"Gateway {event.replace('_', ' ')} after {delay_s:.0f}s "
                         f"(pid={os.getpid()}); dumping all thread stacks.\n" + loop_section)
        sys.stderr.flush()
        # Not faulthandler: it writes with the GIL held, so a full supervisor pipe would freeze
        # every thread, the deadline that bounds this worker included. Python stream writes
        # release the GIL while they block (#148853).
        sys.stderr.write(_format_thread_stacks(_STDERR_STACK_THREADS))
        sys.stderr.flush()


def _format_frame_stack(frame: Any) -> str:
    """``File "<path>", line N, in <function>`` lines, innermost frame last, for at most
    ``_STDERR_STACK_FRAMES`` innermost frames. File, line and function only: never frame locals
    (no token or message text a frame holds), and no source line, since a linecache read of
    every frame's source is more disk I/O on a host stalled enough to fire the watchdog."""
    lines = []
    while frame is not None and len(lines) < _STDERR_STACK_FRAMES:
        code = frame.f_code
        lines.append(f'  File "{code.co_filename}", line {frame.f_lineno}, in {code.co_name}\n')
        frame = frame.f_back
    return "".join(reversed(lines))


def _format_thread_stacks(limit: Optional[int] = _STDERR_STACK_THREADS) -> str:
    """Every thread's stack (``_format_frame_stack``), at most ``limit`` threads (None: all of them).
    Never raises."""
    try:
        frames = sys._current_frames()
        names = {thread.ident: thread.name for thread in threading.enumerate()}  # one snapshot
        out = ["--- Python thread stacks (innermost frame last) ---\n"]
        for ident, frame in itertools.islice(frames.items(), limit):
            out.append(f"\nThread {ident:#x} ({names.get(ident)}):\n" + _format_frame_stack(frame))
        if limit is not None and len(frames) > limit:
            out.append(f"\n({len(frames) - limit} more threads not shown)\n")
        return "".join(out)
    except Exception as exc:  # health: allow BLE001 -- a hard-exit diagnostic path must never raise
        return f"(thread stacks unavailable: {type(exc).__name__})\n"


def _format_loop_thread_section(loop_thread_id: int) -> str:
    """The monitored loop thread's stack (``_format_frame_stack``), formatted once for both dump
    copies. ``faulthandler`` cannot be asked for one thread, and its all-threads list stops after
    100 threads, newest first: the loop thread, started before every worker, is the one it drops."""
    try:
        frame = sys._current_frames().get(loop_thread_id)
        stack = (_format_frame_stack(frame) if frame is not None
                 else "(monitored loop thread stack unavailable: thread may have exited)\n")
    except Exception as exc:  # health: allow BLE001 -- a hard-exit diagnostic path must never raise
        stack = f"(monitored loop thread stack unavailable: {type(exc).__name__})\n"
    return "--- monitored gateway loop thread stack ---\n" + stack


def arm_shutdown_watchdog(
    delay_s: float,
    *,
    done_event: Optional[threading.Event] = None,
    snapshot_fn: Optional[Callable[[], dict[str, Any]]] = None,
    exit_code: int = 1,
    dump_path: Optional[Path] = None,
    name: str = "gateway-shutdown-watchdog",
    loop: Optional[asyncio.AbstractEventLoop] = None,
    pre_exit: Optional[Callable[[], None]] = None,
    pre_exit_timeout: float = 3.0,
) -> Optional[threading.Event]:
    """Arm a daemon-thread hard-exit backstop for a wedged shutdown path.

    If ``done_event`` is set before ``delay_s`` elapses, the thread exits
    quietly (normal / progressing shutdown completed). Otherwise it dumps
    diagnostics and calls ``os._exit(exit_code)``.

    Never raises. Returns the ``done_event`` (creating one when omitted) so
    the caller can disarm on successful completion.

    🔴 Returns ``None`` when no backstop was armed, i.e. the thread start
    itself failed. ``threading.Thread.start`` raises ``RuntimeError: can't
    start new thread`` under thread/FD exhaustion or memory pressure —
    exactly the wedged-shutdown condition the watchdog exists for — and
    returning the ``done`` event regardless made that indistinguishable from
    success. A caller that REPLACES a live watchdog (see
    ``gateway.run._rearm_shutdown_watchdog``) then retires the running
    backstop in favour of a thread that does not exist, leaving the shutdown
    with no hard-exit at all: no dump, no ``mark_exited`` ledger entry, and
    no ordered PID-file / runtime-lock release before launchd's SIGKILL.
    Returning ``None`` is the only signal a never-raises API can give, so
    every replace-style caller MUST check it. Callers that merely ADD a
    backstop can keep ignoring the return: they already hold the event they
    passed in, and a ``None`` there means only that the optional backstop is
    absent, which is the pre-existing behaviour.

    ``loop``: the event loop whose task stacks the dump should include;
    defaults to the running loop of the arming thread, if any.

    The deliberate ``delay_s <= 0`` disable still returns the event: nothing
    was armed, but nothing was asked for either, so it is not a failure.

    ``pre_exit`` runs on a daemon thread right before the hard exit, bounded by
    ``pre_exit_timeout``: the gateway records the turns it is abandoning there
    (12-04 20:03:01: a wedged teardown fired this watchdog before
    ``_finalize_shutdown_agents``, leaving a cron turn and two subagent turns
    with ``turn_api_calls`` and no ``turns`` row, t_29caf852).
    """
    done = done_event if done_event is not None else threading.Event()
    if loop is None:
        # Armed from a coroutine on the gateway loop (the stop path): capture
        # it so the dump can include that loop's task stacks.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
    delay = _coerce_float(delay_s, DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S)
    if delay <= 0:
        return done

    def _watchdog() -> None:
        deadline = time.monotonic() + delay  # chunked wait so a late disarm is observed within ~1s
        while time.monotonic() < deadline:
            if done.wait(timeout=min(deadline - time.monotonic(), 1.0)):
                return
        if done.is_set():
            return
        try:
            snapshot = snapshot_fn() if snapshot_fn is not None else None
        except Exception as exc:
            snapshot = {"snapshot_error": repr(exc)}
        target = dump_path if dump_path is not None else get_shutdown_watchdog_dump_path()
        _write_watchdog_dump(target, delay_s=delay, snapshot=snapshot, loop=loop)

        pre_exit_wait = _coerce_float(pre_exit_timeout, 3.0)
        try:
            if pre_exit is None:
                logger.critical(
                    "Shutdown watchdog fired after %.0fs — forcing process exit "
                    "(asyncio drain path appears wedged; see %s)",
                    delay,
                    target,
                )
            else:
                logger.critical(
                    "Shutdown watchdog fired after %.0fs — recording abandoned turns (up to %.1fs), "
                    "then forcing process exit (asyncio drain path appears wedged; see %s)",
                    delay,
                    pre_exit_wait,
                    target,
                )
        except Exception:
            pass

        if pre_exit is not None:
            with contextlib.suppress(Exception):
                worker = threading.Thread(target=pre_exit, name=f"{name}-pre-exit", daemon=True)
                worker.start()
                worker.join(timeout=pre_exit_wait)
            if done.is_set():
                with contextlib.suppress(Exception):
                    logger.warning(
                        "Shutdown watchdog: shutdown finished during the abandoned-turn record; "
                        "process exit NOT forced by the watchdog"
                    )
                return

        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        # Mirror _exit_after_graceful_shutdown: release PID file + runtime lock BEFORE the log drain
        # (never strand locks), then drain the log queue so logger.critical lands before os._exit.
        with contextlib.suppress(Exception):
            # Mirror _exit_after_graceful_shutdown: release PID file + runtime lock BEFORE the log drain
            # (locks must never be stranded), then drain the async log queue so the logger.critical above
            # actually reaches the file before os._exit bypasses atexit. (#66892)
            from gateway.status import remove_pid_file, release_gateway_runtime_lock
            remove_pid_file()
            release_gateway_runtime_lock()
        _drain_log_queue_quietly()
        _mark_exited_quietly(exit_code, "shutdown_watchdog")
        _hard_exit(exit_code)
    try:
        threading.Thread(target=_watchdog, daemon=True, name=name).start()
    except Exception:
        # Signal the failure to the caller. `logger.debug` alone left a
        # replace-style caller (the stop-path re-arm) unable to distinguish
        # "armed" from "no thread exists", so it retired the live backstop in
        # favour of nothing. This API never raises, so None IS the signal.
        logger.warning("Failed to arm shutdown watchdog", exc_info=True)
        return None
    return done


@contextlib.contextmanager
def disarm_after_teardown(done_event: threading.Event, shutdown_event: Optional[asyncio.Event] = None,
                          owner: Any = None) -> Iterator[None]:
    """Disarm the shutdown watchdog only once the teardown it guards has run to completion.

    A teardown that raises, or is cancelled, before ``shutdown_event`` is set leaves the stop as
    unfinished as one that hangs: nothing releases ``wait_for_shutdown()``, so the process would stay
    up holding its lock until SIGKILL (#158360). The watchdog stays armed and forces the exit on its
    leash. Once ``shutdown_event`` is set the caller runs the shutdown tail and exits on its own, as
    after a completed teardown, so a later raise disarms too. Either ending is logged here, because
    the watchdog's later stack dump cannot show an exception that has unwound. ``owner`` (the runner)
    gets ``_stop_guard_entered``, so a caller can tell a failure this guard logged from one before it."""
    if owner is not None:
        owner._stop_guard_entered = True
    try:
        yield
    except Exception:
        if shutdown_event is not None and shutdown_event.is_set():
            logger.exception("Gateway stop failed after the shutdown began; the shutdown tail still runs")
            done_event.set()
        else:
            logger.exception("Gateway stop failed; the shutdown watchdog stays armed to force the exit")
        raise
    except BaseException as exc:
        logger.warning("Gateway stop interrupted (%s); the shutdown watchdog stays armed to force the exit",
                       type(exc).__name__)
        raise
    done_event.set()


async def _tick_socket_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer a liveness ping with one byte; never raises. Runs on the gateway loop, so a reply
    witnesses loop schedulability; the write is a socket-buffer copy (no fsync), immune to the
    stalls that age the heartbeat."""
    try:
        writer.write(b"1")
        await writer.drain()
    except Exception:
        pass
    finally:  # close even on CancelledError (BaseException), as on BASE
        with contextlib.suppress(Exception):
            writer.close()


def _sweep_stale_tick_sockets(own_path: Path) -> None:
    """Unlink loop-tick socket nodes left by dead PIDs (POSIX only; never raises).
    create_unix_server removes a leftover node at OUR path (os._exit / SIGKILL skip the
    finally-unlink) but not SIBLING nodes from other dead PIDs. os.kill(pid, 0) is a liveness
    probe only on POSIX (Windows would TerminateProcess)."""
    try:
        for stale in (p for p in own_path.parent.glob("gateway.loop-tick.*.sock") if p != own_path):
            try:
                os.kill(int(stale.name.split(".")[-2]), 0)  # windows-footgun: ok — POSIX-only
            except (ValueError, IndexError, OSError):
                stale.unlink(missing_ok=True)
    except Exception:
        logger.debug("stale loop-tick socket sweep failed", exc_info=True)


async def loop_heartbeat_forever(
    *, interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S, start_time: Optional[float] = None,
    home: Optional[Path] = None, should_continue: Optional[Callable[[], bool]] = None) -> None:
    """Rewrite the loop heartbeat file on a cadence until cancelled / gated off. Runs on the
    gateway loop so a frozen loop lets the file age for monitors. The fsync write goes to a thread
    (inline, a stalled filesystem blocked the loop inside its own heartbeat and the liveness
    watchdog killed it: WSL2 fsync stalls p99 31s / max 112s vs a ~90-120s budget) but is *awaited*,
    never fire-and-forget: an unawaited task would keep the file fresh while the loop was wedged,
    and one in-flight write at a time keeps a long stall from queuing a thread per interval.
    Off-loop, file freshness no longer proves loop schedulability, so this task also arms a
    loop-scheduling witness (``_tick_socket_handler``, flagged as ``loop_tick_socket``); probes must
    require the witness to agree before classifying WEDGED."""
    interval = _coerce_float(interval_s, DEFAULT_HEARTBEAT_INTERVAL_S, floor=1.0)
    # The witness exposes only a scheduling ping, not control/auth operations. Reuse its
    # loopback transport when AF_UNIX is unavailable or the encoded address will not fit;
    # consumers already discover this port in the heartbeat, independent of their TMPDIR.
    from gateway.control_socket import _fits_sun_path
    tick_server = tick_socket_path = tick_tcp_port = None
    try:
        unix_path = get_loop_tick_socket_path(home) if os.name == "posix" else None
        if unix_path is not None and _fits_sun_path(unix_path):
            tick_socket_path = unix_path
            tick_socket_path.parent.mkdir(parents=True, exist_ok=True)
            _sweep_stale_tick_sockets(tick_socket_path)
            tick_server = await asyncio.start_unix_server(_tick_socket_handler,
                                                          path=str(tick_socket_path))
        else:
            tick_server = await asyncio.start_server(_tick_socket_handler, host="127.0.0.1", port=0)
            for _s in tick_server.sockets or []:
                with contextlib.suppress(Exception):
                    if isinstance(_sname := _s.getsockname(), tuple) and len(_sname) >= 2:
                        tick_tcp_port = int(_sname[1])
                        break
    except Exception:
        tick_server = tick_tcp_port = None
        logger.warning("Loop tick socket unavailable — liveness probes will have no "
                       "loop-scheduling witness and will not escalate on a stale heartbeat",
                       exc_info=True)
    extra = {"loop_tick_socket": tick_server is not None, "loop_tick_tcp_port": tick_tcp_port}
    try:
        while True:  # first write is immediate so monitors see a fresh file at once
            try:
                await asyncio.to_thread(write_loop_heartbeat, start_time=start_time, home=home,
                                        extra=extra)
            except Exception:  # write_loop_heartbeat never raises: executor problem, keep the task
                logger.debug("Loop heartbeat write failed off-loop", exc_info=True)
            if should_continue is not None and not should_continue():
                return
            await asyncio.sleep(interval)
            if should_continue is not None and not should_continue():
                return
    finally:
        if tick_server is not None:
            tick_server.close()
            with contextlib.suppress(Exception):
                await tick_server.wait_closed()
            if tick_socket_path is not None:
                with contextlib.suppress(Exception):
                    tick_socket_path.unlink(missing_ok=True)
